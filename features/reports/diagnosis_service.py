"""Report adapter for the shared evidence-first diagnosis service."""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid

from fastapi import Request

from features.auth import require_authenticated_user
from features.sdk import search_indexed_source
from foundation.config import settings
from foundation.diagnosis import DiagnosisRepository, EvidenceBatch, RequiredEvidenceUnavailableError, run_diagnosis
from foundation.diagnosis.evidence import build_evidence_reference, validate_evidence_reference
from foundation.diagnosis.gate import bind_claims, causal_links_from_claims
from foundation.diagnosis.version import report_version_context
from foundation.security.redaction import redact_sensitive_text
from foundation.task_runtime.tasks import LeaseLostError, TaskLeaseScope, run_owned_thread
from foundation.web.error_model import ApiError
from foundation.web.request_cancel import request_cancellation

from .access import principal_has_reports_read
from .ai_diagnosis import public_provider_error
from .api_helpers import (
    ReportDiagnosisRequest,
    StackTraceUtils,
    _build_patch_draft,
    _extract_class_names_from_text,
    _extract_failure_keywords,
    analyze_with_ai,
    config_manager,
    logger,
)
from .dependencies import dependencies
from .diagnosis_recalls import (
    android_api_level_from_request,
    search_knowledge_base,
    search_mainline_exemptions,
    search_mainline_security_patches,
    search_system_background,
)
from .repository import test_report_db


class ReportDiagnosisPermissionError(PermissionError):
    """Authenticated actor lacks reports.read."""


DIAGNOSIS_POLICY_VERSION = '3'
DIAGNOSIS_REUSE_MAX_AGE_SECONDS = 12 * 3600


def _stable_hash(payload: dict) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return hashlib.sha256(encoded.encode('utf-8')).hexdigest()


def _model_identity() -> dict:
    """Identify configured model routing and generation settings without API credentials."""
    try:
        ai = config_manager.get_ai_config() or {}
    except Exception:
        return {'unavailable': True}
    if not isinstance(ai, dict):
        return {'unavailable': True}
    provider = str(ai.get('primary_provider') or '')
    providers = ai.get('providers') if isinstance(ai.get('providers'), dict) else {}
    return {
        'enabled': bool(ai.get('enabled')),
        'provider': provider,
        'routes': [
            (
                name,
                {key: config.get(key) for key in ('enabled', 'model', 'base_url', 'api_format', 'temperature', 'max_tokens')},
            )
            for name, config in providers.items() if isinstance(config, dict)
        ],
    }


def _diagnosis_fingerprint(request: ReportDiagnosisRequest, report: dict | None) -> str:
    """Identity of the failure input. Evidence versions are a separate key."""
    report = report or {}
    return _stable_hash(
        {
            'report_id': request.report_id or '',
            'failure_index': request.failure_index,
            'test_name': request.test_name,
            'module': request.module,
            'test_type': request.test_type,
            'suite_version': request.suite_version,
            'android_version': request.android_version,
            'source_path': request.source_path,
            'class_names': list(request.class_names or []),
            'error': redact_sensitive_text(request.error_message or ''),
            'stack_trace': redact_sensitive_text(request.stack_trace or ''),
            'build_fingerprint': str(report.get('build_fingerprint') or ''),
        }
    )


def _diagnosis_evidence_revision(request: ReportDiagnosisRequest, report: dict | None) -> str:
    """Hash of the versions that can change a conclusion.

    A stored report without ``updated_at`` has no proof that its bytes are
    unchanged, so the revision is empty and the result is not reusable.
    """
    report = report or {}
    if request.report_id and not str(report.get('updated_at') or ''):
        return ''
    model = _model_identity()
    if model.get('unavailable'):
        return ''
    return _stable_hash(
        {
            'policy': DIAGNOSIS_POLICY_VERSION,
            'model': model,
            'report_updated_at': str(report.get('updated_at') or ''),
            'build_id': str(report.get('build_id') or ''),
            'build_artifact_id': str(report.get('build_artifact_id') or ''),
            'report_artifact_id': str(report.get('report_artifact_id') or ''),
            'attempt_id': str(report.get('attempt_id') or ''),
            'cluster_job_id': str(report.get('cluster_job_id') or ''),
            # This key covers report metadata. The reuse gate re-reads live
            # providers under the current caller's authority.
            'stored_evidence': _stored_evidence_manifest(report),
        }
    )


def _stored_evidence_manifest(report: dict) -> dict:
    """Versions already persisted with the report, not a parallel evidence store."""
    sources = report.get('analysis_sources')
    linked = report.get('linked_evidence')
    snapshots = []
    if isinstance(linked, list):
        for entry in linked:
            if not isinstance(entry, dict):
                continue
            digest = str(entry.get('sha256') or '')
            if digest:
                snapshots.append(
                    {
                        'reference': str(entry.get('reference') or ''),
                        'sha256': digest,
                        'kind': str(entry.get('kind') or ''),
                    }
                )
    return {
        'analysis_sources': sources if isinstance(sources, (dict, list)) else None,
        'log_dir': str(report.get('log_dir') or ''),
        'sdk_revision': str(report.get('sdk_revision') or report.get('source_revision') or ''),
        'device_log_errors': _stable_hash(report.get('device_log_errors'))
        if isinstance(report.get('device_log_errors'), (dict, list))
        else '',
        'host_log_errors': _stable_hash(report.get('host_log_errors'))
        if isinstance(report.get('host_log_errors'), (dict, list))
        else '',
        'linked_evidence': snapshots,
        # Build provenance changes invalidate both receipts and checkpoints,
        # even when a legacy importer leaves updated_at unchanged.
        'trusted_build': {
            key: report[key]
            for key in ('trusted_build', 'build_manifest', 'build_artifact', 'source')
            if isinstance(report.get(key), dict)
        },
    }


def _request_class_names(request: ReportDiagnosisRequest) -> list[str]:
    class_names = [c for c in (request.class_names or []) if c]
    return class_names or _extract_class_names_from_text(request.test_name, request.error_message)


def _diagnosis_query_context(request: ReportDiagnosisRequest) -> dict:
    """Collection inputs shared by the live run and the reuse gate.

    Both sides must derive the same queries from the same request so a
    re-read during reuse proves the same evidence the stored run read.
    """
    failure_location = StackTraceUtils.extract_failure_location(request.stack_trace or '', request.test_name)
    class_names = _request_class_names(request)
    keywords = _extract_failure_keywords(
        request.test_name, request.error_message, request.stack_trace, request.module, class_names
    )
    return {'failure_location': failure_location, 'class_names': class_names, 'keywords': keywords}


_PROVENANCE_SOURCE_TYPES = {
    'suite': 'report',
    'source': 'sdk_source',
    'history': 'knowledge_document',
    'background': 'knowledge_document',
    'mainline_exemptions': 'knowledge_document',
    'mainline_patches': 'knowledge_document',
    'device': 'device_artifact',
    'redmine': 'redmine_snapshot',
}


#: Collection states whose bytes may be re-proved for reuse. A degraded or
#: failed read is never evidence: repeating it must recollect, not reuse.
REPROVABLE_BATCH_STATUSES = frozenset({'available', 'empty_or_unavailable'})


def _batch_provenance_record(name: str, batch: EvidenceBatch, *, owner_id: str) -> dict | None:
    """Collection-side identity of one synthesis input, or ``None``.

    Built from the batch the synthesizer actually consumed — not from any
    response projection — so reuse is a decision about evidence bytes: a
    digest over the raw batch value pins exactly what was read under the
    recorded owner and access scope, and the batch status travels beside it.

    ``None`` means the batch carries no re-provable identity: a value that
    does not round-trip through JSON, or a degraded/failed collection. Two
    such runs must never look identical, so nothing is recorded for them and
    reuse is refused.
    """
    if batch.status not in REPROVABLE_BATCH_STATUSES:
        return None
    try:
        digest = _stable_hash(batch.value)
    except (TypeError, ValueError):
        return None
    record = build_evidence_reference(
        source_type=_PROVENANCE_SOURCE_TYPES.get(name, 'unknown'),
        source_locator=f'reports_diagnosis:{name}',
        content_sha256=digest,
        owner=owner_id,
        access_scope='reports.read',
        completeness='partial',
        source_operation='read',
    )
    record['batch_status'] = batch.status
    return record


def _verifiable_provenance(record) -> bool:
    """Whether a stored record may authorize a re-read of its source.

    Only a canonical reference with a real digest, recorded from an
    admissible collection state, proves what a stored run read.
    """
    if not isinstance(record, dict) or validate_evidence_reference(record):
        return False
    return bool(record.get('content_sha256')) and (
        str(record.get('batch_status') or '') in REPROVABLE_BATCH_STATUSES
    )


def _synthesis_checkpoint_key(provenance, request, class_names, evidence_revision: str) -> str:
    """Bind a completed synthesis to its model policy, exact input and current evidence."""
    if not evidence_revision or not all(_verifiable_provenance(record) for record in provenance.values()):
        return ''
    return _stable_hash({
        'revision': evidence_revision,
        'collection': provenance,
        'test_name': request.test_name,
        'error_message': request.error_message,
        'stack_trace': request.stack_trace,
        'module': request.module,
        'class_names': class_names,
    })


def _report_providers(
    request: ReportDiagnosisRequest,
    http_request: Request,
    report: dict | None,
    *,
    context: dict,
) -> dict:
    """Evidence collectors for one diagnosis, bound to the request's inputs."""
    failure_location = context['failure_location']
    class_names = context['class_names']
    keywords = context['keywords']

    async def _resolve_suite_target():
        try:
            if dependencies.resolve_suite_target is None:
                raise RuntimeError('Suite target resolver is not configured')
            return await run_owned_thread(
                dependencies.resolve_suite_target,
                config_manager.load_config(),
                test_type=request.test_type,
                suite_version=request.suite_version,
                module=request.module,
                test_name=request.test_name,
                class_names=class_names,
                source_path=request.source_path,
            )
        except Exception as target_error:
            logger.warning('Suite target resolution failed: %s', redact_sensitive_text(target_error))
            if dependencies.make_empty_suite_target is None:
                raise RuntimeError('Empty suite target factory is not configured') from target_error
            return EvidenceBatch(
                dependencies.make_empty_suite_target(
                    test_type=request.test_type,
                    suite_version=request.suite_version,
                    test_name=request.test_name,
                    class_names=class_names,
                    match_notes=[f'Resolution failed: {redact_sensitive_text(target_error)}'],
                ),
                'partial',
            )

    # 第五路召回：Android 系统机制背景知识（ADR 0014, background-only）。
    # 报告上下文的 Android 版本统一转换为 API level 透传，version-aware
    # rerank 在这条主入口同样生效（diagnosis_recalls 统一 helper）。
    background_query = ' '.join(keywords[:6]) or request.test_name or (request.error_message or '')[:120]
    background_api_level = android_api_level_from_request(request)

    async def _collect_background():
        from features.knowledge import retrieve_public_cdd_context

        background_hits = await search_system_background(
            background_query,
            android_api_level=background_api_level,
        )
        try:
            context_hits = await run_owned_thread(
                retrieve_public_cdd_context,
                background_query,
                android_api_level=background_api_level,
                existing_hits=background_hits,
            )
        except Exception as exc:
            logger.warning('Public CDD context unavailable: %s', type(exc).__name__)
            return EvidenceBatch([background_hits, []], 'partial' if background_hits else 'failed')
        return EvidenceBatch(
            [background_hits, context_hits], 'available' if background_hits or context_hits else 'empty_or_unavailable'
        )

    async def _collect_source():
        source_search_results = []
        failed_searches = 0
        search_terms = list(class_names[:3])
        if failure_location and failure_location.get('file_name'):
            search_terms.append(failure_location['file_name'])
        search_terms.extend(keywords[:3])

        source_search_coros = [
            run_owned_thread(search_indexed_source, term, failure_location, 5, request.android_version or '')
            for term in dict.fromkeys(search_terms)
            if term
        ]
        if source_search_coros:
            seen_paths = set()
            for hits in await asyncio.gather(*source_search_coros, return_exceptions=True):
                if isinstance(hits, Exception):
                    failed_searches += 1
                    logger.warning('Source search failed: %s', redact_sensitive_text(hits))
                    continue
                for hit in hits or []:
                    dedup_key = (hit.get('project'), hit.get('path'), hit.get('line'))
                    if dedup_key not in seen_paths:
                        seen_paths.add(dedup_key)
                        source_search_results.append(hit)
        return EvidenceBatch(
            source_search_results[:10],
            ('partial' if source_search_results else 'failed')
            if failed_searches
            else ('available' if source_search_results else 'empty_or_unavailable'),
        )

    async def _collect_linked(provider):
        if not report or provider is None:
            return EvidenceBatch([], 'empty_or_unavailable')
        result = await run_owned_thread(provider, http_request, report, keywords)
        entries = result.get('entries') or []
        # A retained snapshot/attempt is only a bounded candidate for this testcase.
        return EvidenceBatch(entries, 'partial' if entries else 'empty_or_unavailable')

    return {
        'suite': _resolve_suite_target,
        'history': lambda: search_knowledge_base(http_request, request, keywords),
        'mainline_exemptions': lambda: search_mainline_exemptions(request),
        'mainline_patches': lambda: search_mainline_security_patches(request),
        'background': _collect_background,
        'source': _collect_source,
        'device': lambda: _collect_linked(getattr(dependencies, 'collect_device_evidence', None)),
        'redmine': lambda: _collect_linked(getattr(dependencies, 'collect_issue_evidence', None)),
    }


async def _receipt_inputs_reprovable(
    cached: dict,
    request: ReportDiagnosisRequest,
    http_request: Request,
    report: dict | None,
    *,
    owner_id: str,
) -> bool:
    """Re-prove every synthesis input of a stored receipt under current authority.

    Reuse requires, for every provider, a stored record that is itself a real
    admissible read and a fresh re-read under the caller's current authority
    that reproduces it exactly. Nothing else is comparable: a missing marker
    (older receipts), an unserializable value on either side, a degraded or
    failed collection, a changed source, or a revoked permission all force
    full recollection. The stored conclusion is never served on the strength
    of its own response fields.
    """
    provenance = cached.get('collection_provenance')
    if not isinstance(provenance, dict):
        return False
    providers = _report_providers(request, http_request, report, context=_diagnosis_query_context(request))
    if set(provenance) != set(providers):
        return False
    for name, provider in providers.items():
        stored = provenance[name]
        if not _verifiable_provenance(stored):
            return False
        try:
            fresh = await provider()
        except Exception:
            return False
        batch = fresh if isinstance(fresh, EvidenceBatch) else EvidenceBatch(
            fresh, 'available' if fresh else 'empty_or_unavailable',
        )
        if _batch_provenance_record(name, batch, owner_id=owner_id) != stored:
            return False
    return True


async def diagnose_report(request: ReportDiagnosisRequest, http_request: Request) -> dict:
    """Analyze supplied failure data using the actual caller's authority."""
    principal = require_authenticated_user(http_request)
    if not principal_has_reports_read(principal):
        raise ReportDiagnosisPermissionError('reports.read required')
    owner, actor = principal.resource_owner_id, principal.actor_id
    report = None
    if request.report_id:
        if not owner:
            raise ApiError.not_found('Report not found')
        report = await run_owned_thread(
            test_report_db.get_report,
            request.report_id,
            owner_id=owner,
        )
        if not report:
            raise ApiError.not_found('Report not found')
    repository = _diagnosis_repository()
    identifier = None
    generation = 1
    resumed_stages: dict = {}
    status = 'failed'
    persisted: dict = {}
    fingerprint = _diagnosis_fingerprint(request, report)
    evidence_revision = _diagnosis_evidence_revision(request, report)
    subject_type = 'report_input' if report is None else 'report'
    reusable = await run_owned_thread(
        repository.find_reusable,
        owner,
        actor,
        fingerprint,
        evidence_revision,
        subject_type=subject_type,
        subject_id=request.report_id if report is not None else None,
        max_age_seconds=DIAGNOSIS_REUSE_MAX_AGE_SECONDS,
    )
    if (
        reusable is not None
        and _matches_report_input(reusable['result'], request)
        and await _receipt_inputs_reprovable(reusable['result'], request, http_request, report, owner_id=owner)
    ):
        cached = dict(reusable['result'])
        cached['diagnosis_id'] = reusable['diagnosis_id']
        cached['reused'] = True
        return cached

    def begin():
        nonlocal identifier, generation, resumed_stages
        # Assignment in the owning thread retains the committed receipt ID
        # even if the HTTP waiter is cancelled before it receives the result.
        # An interrupted receipt for this evidence is reclaimed under a new
        # generation; the executor that lost it can no longer write.
        opened = repository.open_or_reclaim(
            owner,
            actor,
            uuid.uuid4().hex if report is None else request.report_id,
            subject_type=subject_type,
            input_fingerprint=fingerprint,
            evidence_revision=evidence_revision,
        )
        identifier = opened['diagnosis_id']
        generation = int(opened['generation'])
        resumed_stages = dict(opened.get('stages') or {})

    try:
        await run_owned_thread(begin)
        # Ownership loss must stop the work, not just the stored receipt: the
        # scope raises LeaseLostError before the conclusion is committed.
        async with TaskLeaseScope(
            lambda: repository.renew(identifier, owner, actor, generation=generation),
            interval=30,
        ) as lease:
            def _record_stage(stage: str, detail: dict) -> None:
                lease.check()
                if identifier is not None:
                    repository.record_stage(
                        identifier, owner, actor, stage, detail, generation=generation,
                    )

            async with request_cancellation(http_request) as request_stop:
                def should_stop() -> bool:
                    return request_stop() or lease.lost

                try:
                    result = await _diagnose(
                        request, http_request, report,
                        owner_id=owner,
                        stage_recorder=_record_stage,
                        stop=should_stop,
                        resume_from=resumed_stages,
                        evidence_revision=evidence_revision,
                    )
                except asyncio.CancelledError:
                    lease.check()
                    raise
                if request_stop():
                    raise asyncio.CancelledError
            lease.check()
        result['diagnosis_id'] = identifier
        result['reused'] = False
        persisted = result
        status = 'completed'
    except asyncio.CancelledError:
        status = 'cancelled'
        raise
    except RequiredEvidenceUnavailableError as exc:
        raise ApiError.dependency_unavailable(
            '诊断所需证据暂不可用',
            next_actions=({'action': '检查套件及证据来源后重试'},),
        ) from exc
    except LeaseLostError:
        # The receipt is already reconciled as failed by another owner; never
        # present the stale work as a completed diagnosis.
        status = 'failed'
        raise
    finally:
        if identifier is not None:
            try:
                # A cancel request is not a confirmed stop. finish(cancelled)
                # would replace the checkpoints with an empty payload, so the
                # request is stored first and the terminal state is written
                # only after this executor has left the diagnosis.
                if status == 'cancelled':
                    await run_owned_thread(
                        repository.request_cancel, identifier, owner, actor, generation=generation,
                    )
                    await run_owned_thread(
                        repository.confirm_cancel, identifier, owner, actor, generation=generation,
                    )
                else:
                    await run_owned_thread(
                        repository.finish, identifier, owner, actor, status, persisted,
                        generation=generation,
                    )
            except Exception:
                if status == 'completed':
                    raise
                logger.exception('Failed to finalize diagnosis receipt')
    return result


def _matches_report_input(cached: dict, request: ReportDiagnosisRequest) -> bool:
    """Check response fields omitted from the lookup key or normalized for grouping."""
    return (
        cached.get('error_message') == request.error_message
        and cached.get('stack_trace') == request.stack_trace
        and cached.get('report_name') == request.report_name
        and cached.get('source_input_received') is bool(request.source_code)
    )


def _trusted_build_for(report: dict | None, suite_target: dict | None) -> dict | None:
    """Resolve an immutable build triad only from persisted report/suite metadata."""
    if isinstance(report, dict) and isinstance(report.get('trusted_build'), dict):
        return report['trusted_build']
    if isinstance(suite_target, dict) and isinstance(suite_target.get('trusted_build'), dict):
        return suite_target['trusted_build']
    if isinstance(report, dict):
        manifest = report.get('build_manifest') if isinstance(report.get('build_manifest'), dict) else None
        artifact = report.get('build_artifact') if isinstance(report.get('build_artifact'), dict) else None
        source = report.get('source') if isinstance(report.get('source'), dict) else None
        if manifest and artifact and source:
            return {'manifest': manifest, 'artifact': artifact, 'source': source}
        suite_artifact = suite_target.get('artifact') if isinstance(suite_target, dict) else None
        rev = str(report.get('sdk_revision') or report.get('source_revision') or '').strip()
        if manifest and isinstance(suite_artifact, dict) and rev:
            return {'manifest': manifest, 'artifact': suite_artifact, 'source': {'commit': rev}}
    return None


def _assemble_report_evidence_chain(
    ai_result: dict,
    linked_evidence: list[dict],
    source_search_results: list[dict],
) -> tuple[list[dict], list[dict], list[dict]]:
    """Build deterministic evidence ledger, claim bindings, and reviewed causal links."""
    ledger: list[dict] = []
    index = 1
    for entry in linked_evidence:
        if not isinstance(entry, dict):
            continue
        ref = str(entry.get('reference') or '').strip()
        sha = str(entry.get('sha256') or '').strip()
        if not ref and not sha:
            continue
        ledger.append(
            {
                'evidence_id': str(entry.get('evidence_id') or f'EV-{index:03d}'),
                'kind': str(entry.get('kind') or entry.get('source') or 'linked_evidence'),
                'refs': [ref] if ref else [],
                'sha256': sha,
                'integrity': str(entry.get('integrity') or 'unverified'),
                'evidence_revision': str(entry.get('evidence_revision') or ''),
                'reproducible': bool(entry.get('reproducible')),
                'source_operation': str(entry.get('source_operation') or ''),
            }
        )
        index += 1
    for hit in source_search_results:
        if not isinstance(hit, dict):
            continue
        path = str(hit.get('path') or '').strip()
        if not path:
            continue
        ledger.append(
            {
                'evidence_id': str(hit.get('evidence_id') or f'EV-{index:03d}'),
                'kind': 'source',
                'refs': [path],
                'sha256': str(hit.get('sha256') or ''),
                'integrity': str(hit.get('integrity') or 'unverified'),
                'evidence_revision': str(hit.get('evidence_revision') or ''),
                'reproducible': bool(hit.get('reproducible')),
                'source_operation': str(hit.get('source_operation') or ''),
            }
        )
        index += 1

    cited = [
        item
        for item in (ai_result.get('root_cause_evidence') or ai_result.get('evidence') or [])
        if isinstance(item, dict)
    ]
    claim_bindings = bind_claims({'evidence': cited}, ledger) if cited and ledger else []
    reviewed_claims = ai_result.get('reviewed_claims') or ai_result.get('claims')
    causal_links = causal_links_from_claims(reviewed_claims if isinstance(reviewed_claims, list) else None)
    return ledger, claim_bindings, causal_links


def _diagnosis_repository() -> DiagnosisRepository:
    return DiagnosisRepository(settings.data_root / 'diagnosis' / 'runs.sqlite3', initialize=False)


#: Stage checkpoint keys that describe the run without carrying evidence text.
_STAGE_OBSERVATION_KEYS = ('recorded_at', 'providers', 'statuses', 'keys', 'round')
#: Provenance keys that identify a read without exposing what was read.
_PROVENANCE_OBSERVATION_KEYS = (
    'source_type', 'content_sha256', 'completeness', 'batch_status', 'source_operation',
)
_RUN_FLAG_KEYS = ('cancel_requested', 'cancel_requested_at', 'cancelled_at', 'interrupted', 'reason')


def _receipt_observation(receipt: dict) -> dict:
    """Owner-visible receipt structure with evidence bodies and conclusions removed.

    A stored receipt holds the evidence its collector read and the conclusion
    derived from it. Neither can be re-proved on a read path: the original
    request inputs are deliberately not persisted, so the caller's current
    source permission and the sources' current versions cannot be re-read
    here. What is returned is what the receipt itself still proves — which
    providers were collected at which state, which stages ran, and the run's
    lifecycle flags — with every raw batch, evidence entry and conclusion
    field dropped. Full content is only obtainable by re-running the
    diagnosis, which re-collects under the caller's current authority.
    """
    stored = receipt.get('result') if isinstance(receipt.get('result'), dict) else {}
    stages: dict[str, dict] = {}
    raw_stages = stored.get('stages')
    for name, stage in (raw_stages.items() if isinstance(raw_stages, dict) else ()):
        if isinstance(stage, dict):
            stages[str(name)] = {
                key: stage[key] for key in _STAGE_OBSERVATION_KEYS if key in stage
            }
    provenance: dict[str, dict] = {}
    raw_provenance = stored.get('collection_provenance')
    for name, record in (raw_provenance.items() if isinstance(raw_provenance, dict) else ()):
        if isinstance(record, dict):
            provenance[str(name)] = {
                key: record[key] for key in _PROVENANCE_OBSERVATION_KEYS if key in record
            }
    evidence_collection = stored.get('evidence_collection')
    observation = {
        'observation': 'structural_only',
        'evidence_collection': dict(
            evidence_collection if isinstance(evidence_collection, dict) else {}
        ),
        'collection_provenance': provenance,
        'current_stage': str(stored.get('current_stage') or ''),
        'stages': stages,
    }
    for flag in _RUN_FLAG_KEYS:
        if flag in stored:
            observation[flag] = stored[flag]
    return observation


async def get_diagnosis_receipt(identifier: str, http_request: Request) -> dict:
    principal = require_authenticated_user(http_request)
    if not principal_has_reports_read(principal):
        raise ReportDiagnosisPermissionError('reports.read required')
    owner, actor = principal.resource_owner_id, principal.actor_id
    repository = _diagnosis_repository()
    receipt = await run_owned_thread(repository.get, identifier, owner, actor)
    if not receipt or receipt['subject_type'] not in {'report', 'report_input'}:
        raise ApiError.not_found('Diagnosis not found')
    if receipt['subject_type'] == 'report' and not await run_owned_thread(
        test_report_db.get_report,
        receipt['subject_id'],
        owner_id=owner,
    ):
        raise ApiError.not_found('Diagnosis not found')
    # Owner/actor scoping and status stay visible; the stored evidence and
    # conclusion do not survive a read that cannot re-prove them.
    receipt['result'] = _receipt_observation(receipt)
    receipt['evidence_redacted'] = True
    return receipt


async def _diagnose(
    request: ReportDiagnosisRequest,
    http_request: Request,
    report: dict | None,
    *,
    owner_id: str,
    stage_recorder=None,
    stop=None,
    resume_from=None,
    evidence_revision='',
) -> dict:
    context = _diagnosis_query_context(request)
    failure_location = context['failure_location']
    class_names = context['class_names']
    keywords = context['keywords']
    provenance: dict = {}

    async def _synthesize(batches):
        nonlocal provenance
        if stop is not None and stop():
            raise asyncio.CancelledError
        provenance = {name: _batch_provenance_record(name, batch, owner_id=owner_id) for name, batch in batches.items()}
        checkpoint_key = _synthesis_checkpoint_key(provenance, request, class_names, evidence_revision)
        checkpoint = (resume_from or {}).get('synthesized')
        if (
            checkpoint_key and isinstance(checkpoint, dict) and checkpoint.get('input_key') == checkpoint_key
            and _diagnosis_evidence_revision(request, report) == evidence_revision
        ):
            saved = checkpoint.get('ai_result')
            if isinstance(saved, dict) and saved.get('ai_enabled') is True and not saved.get('ai_error'):
                return saved

        background = batches['background'].value or ([], [])
        candidates = [
            {key: redact_sensitive_text(str(hit.get(key) or ''))[:400] for key in ('project', 'path', 'line')}
            for hit in (batches['source'].value or [])[:5]
            if isinstance(hit, dict)
        ]
        signal_kinds = sorted(
            {signal['kind'] for entry in (batches['device'].value or []) for signal in entry.get('signals', [])}
        )
        # Private attachments, identifiers and historical cases remain outside model egress.
        try:
            result = await run_owned_thread(
                analyze_with_ai,
                request.test_name,
                request.error_message or '',
                request.stack_trace or '',
                request.module or '',
                class_names,
                retrieval_context=background[1],
                source_candidates=candidates,
                evidence_signals=signal_kinds,
                stop=stop,
            )
        except Exception as exc:
            return {
                'root_cause': '',
                'analysis': 'N/A',
                'ai_enabled': False,
                'ai_attempted': True,
                'ai_error': public_provider_error(exc),
            }
        if stop is not None and stop():
            raise asyncio.CancelledError
        if (
            stage_recorder is not None and checkpoint_key
            and result.get('ai_enabled') is True and not result.get('ai_error')
            and _diagnosis_evidence_revision(request, report) == evidence_revision
        ):
            stage_recorder('synthesized', {'input_key': checkpoint_key, 'ai_result': result})
        return result

    ai_result, batches = await run_diagnosis(
        _report_providers(request, http_request, report, context=context),
        _synthesize,
        required={'suite': {'available', 'partial'}},
        stage_recorder=stage_recorder,
        resume_from=resume_from,
    )
    suite_target = batches['suite'].value
    kb_results = batches['history'].value or []
    mainline_exemptions = batches['mainline_exemptions'].value or []
    mainline_patches = batches['mainline_patches'].value or []
    system_background_results, retrieval_context = batches['background'].value or ([], [])
    source_search_results = batches['source'].value or []

    linked_evidence = (batches['device'].value or []) + (batches['redmine'].value or [])
    evidence_ledger, claim_bindings, causal_links = _assemble_report_evidence_chain(
        ai_result,
        linked_evidence,
        source_search_results[:10],
    )
    version_context = report_version_context(
        report,
        has_source_candidates=bool(source_search_results),
        linked_evidence=batches['device'].value or [],
        trusted_build=_trusted_build_for(report, suite_target),
    )
    diagnosis = {
        'test_name': request.test_name,
        'error_message': request.error_message,
        'stack_trace': request.stack_trace,
        'module': request.module,
        'report_name': request.report_name,
        'report_id': request.report_id,
        'failure_index': request.failure_index,
        'android_version': request.android_version or '',
        'source_path': request.source_path,
        'source_attached': False,
        'source_input_received': bool(request.source_code),
        'failure_location': failure_location,
        'class_names': class_names,
        'keywords': keywords,
        'ai_result': ai_result,
        'source_search_results': source_search_results[:10],
        'evidence_collection': {name: batch.status for name, batch in batches.items()},
        # Collection-side identity of every synthesis input. The reuse gate
        # reads this record, never the response sections derived from it.
        'collection_provenance': provenance,
        'linked_evidence': linked_evidence,
        'evidence_ledger': evidence_ledger,
        'claim_bindings': claim_bindings,
        'causal_links': causal_links,
        'source_version_status': version_context['status'],
        'version_context': version_context,
        'knowledge_base_results': kb_results[:8],
        # ADR 0014: 外部 Android 系统机制背景知识。命名刻意区别于
        # knowledge_base_results —— 这里是「Android 为什么这样工作」，
        # 不是「我们以前遇到过什么」，且永远是 background，不参与根因判定。
        'system_background_results': system_background_results[:6],
        'retrieval_context': {
            'scope': 'public_cdd_only',
            'candidate_count': len(retrieval_context),
            'coverage_complete': False,
            'references': [item['reference'] for item in retrieval_context],
        },
        'suite_target': suite_target,
        'mainline_exemptions': mainline_exemptions,
        'mainline_exempt': bool(mainline_exemptions),
        # Mainline release notes 的安全补丁行（CVE → 模块/版本说明），
        # 供安全补丁合入类工单（如 CVE warning→fail）定位官方模块修复。
        'mainline_security_patches': mainline_patches,
        'mainline_security_patch_hit': bool(mainline_patches),
    }
    diagnosis['summary'] = (
        ai_result.get('root_cause') or ai_result.get('analysis') or 'Diagnosis orchestration complete'
    )
    diagnosis['patch_draft'] = _build_patch_draft(diagnosis)
    # DiagnosisReadModel：canonical 诊断读模型，
    # CLI/MCP/Assistant 消费该章节，Web 继续用原生字段渲染。
    from .diagnosis_read_model import read_model_from_report_diagnosis

    diagnosis['read_model'] = read_model_from_report_diagnosis(diagnosis)

    return diagnosis
