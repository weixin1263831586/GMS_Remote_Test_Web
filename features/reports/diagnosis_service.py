"""Report adapter for the shared evidence-first diagnosis service."""
from __future__ import annotations

import asyncio
import hashlib
import json
import uuid

from fastapi import HTTPException, Request

from features.auth import require_authenticated_user
from features.diagnosis import DiagnosisRepository, EvidenceBatch, run_diagnosis
from features.sdk import search_indexed_source
from foundation.config import settings
from foundation.diagnosis_version import report_version_context
from foundation.redaction import redact_sensitive_text
from foundation.tasks import LeaseLostError, TaskLeaseScope, run_owned_thread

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


async def diagnose_report(request: ReportDiagnosisRequest, http_request: Request) -> dict:
    """Analyze supplied failure data using the actual caller's authority."""
    principal = require_authenticated_user(http_request)
    if not principal_has_reports_read(principal):
        raise ReportDiagnosisPermissionError("reports.read required")
    owner, actor = principal.resource_owner_id, principal.actor_id
    report = None
    if request.report_id:
        if not owner:
            raise HTTPException(404, "Report not found")
        report = await run_owned_thread(
            test_report_db.get_report, request.report_id, owner_id=owner,
        )
        if not report:
            raise HTTPException(404, "Report not found")
    repository = _diagnosis_repository()
    identifier = None
    status = "failed"
    receipt = {}

    fingerprint = _diagnosis_fingerprint(request, report)

    def begin():
        nonlocal identifier
        # Assignment in the owning thread retains the committed receipt ID
        # even if the HTTP waiter is cancelled before it receives the result.
        if report is None:
            identifier = repository.begin(
                owner, actor, uuid.uuid4().hex, subject_type="report_input",
                input_fingerprint=fingerprint,
            )
        else:
            identifier = repository.begin(
                owner, actor, request.report_id, input_fingerprint=fingerprint,
            )

    # Same owner, same input, same package/version: reuse the stored result
    # instead of spending model calls again. Evidence never crosses owners.
    try:
        reusable = await run_owned_thread(
            repository.find_reusable, owner, actor, fingerprint,
            subject_type="report_input" if report is None else "report",
            max_age_seconds=DIAGNOSIS_REUSE_MAX_AGE_SECONDS,
        )
    except Exception:
        reusable = None
        logger.debug("Diagnosis reuse lookup skipped", exc_info=True)
    if reusable is not None:
        cached = dict(reusable["result"])
        cached["diagnosis_id"] = reusable["diagnosis_id"]
        cached["reused"] = True
        return cached

    try:
        await run_owned_thread(begin)
        # Ownership loss must stop the work, not just the stored receipt: the
        # scope raises LeaseLostError before the conclusion is committed.
        async with TaskLeaseScope(
            lambda: repository.renew(identifier, owner, actor), interval=30,
        ) as lease:
            result = await _diagnose(request, http_request, report)
            lease.check()
        conclusion = result["read_model"]["conclusion"]
        receipt = {"conclusion_status": conclusion["status"],
                   "version_status": result["source_version_status"],
                   "evidence_collection": result["evidence_collection"],
                   "failure_index": request.failure_index,
                   "device_fingerprint_conflict": result.get("version_context", {}).get("device_fingerprint_conflict", False)}
        status = "completed"
    except asyncio.CancelledError:
        status = "cancelled"
        raise
    except LeaseLostError:
        # The receipt is already reconciled as failed by another owner; never
        # present the stale work as a completed diagnosis.
        status = "failed"
        raise
    finally:
        if identifier is not None:
            try:
                await run_owned_thread(repository.finish, identifier, owner, actor, status, receipt)
            except Exception:
                if status == "completed":
                    raise
                logger.exception("Failed to finalize diagnosis receipt")
    result["diagnosis_id"] = identifier
    return result


DIAGNOSIS_REUSE_MAX_AGE_SECONDS = 12 * 3600


def _diagnosis_fingerprint(request: ReportDiagnosisRequest, report: dict | None) -> str:
    """Stable identity of the diagnosis input within one owner.

    Package/version and the failure payload are the parts that change the
    conclusion; the requester and the report row are not. A different firmware
    or a different stack trace must not reuse another run's evidence.
    """
    payload = {
        "report_id": request.report_id or "",
        "report_name": request.report_name,
        "failure_index": request.failure_index,
        "test_name": request.test_name,
        "module": request.module,
        "test_type": request.test_type,
        "suite_version": request.suite_version,
        "android_version": request.android_version,
        # The report row's own build identity when one was loaded.
        "build_fingerprint": (report or {}).get("build_fingerprint") or "",
        "error": redact_sensitive_text(request.error_message),
        "stack_trace": redact_sensitive_text(request.stack_trace),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8"),
    ).hexdigest()


def _diagnosis_repository() -> DiagnosisRepository:
    return DiagnosisRepository(settings.data_root / "diagnosis" / "runs.sqlite3", initialize=False)


async def get_diagnosis_receipt(identifier: str, http_request: Request) -> dict:
    principal = require_authenticated_user(http_request)
    if not principal_has_reports_read(principal):
        raise ReportDiagnosisPermissionError("reports.read required")
    owner, actor = principal.resource_owner_id, principal.actor_id
    repository = _diagnosis_repository()
    receipt = await run_owned_thread(repository.get, identifier, owner, actor)
    if not receipt or receipt["subject_type"] not in {"report", "report_input"}:
        raise HTTPException(404, "Diagnosis not found")
    if receipt["subject_type"] == "report" and not await run_owned_thread(
        test_report_db.get_report, receipt["subject_id"], owner_id=owner,
    ):
        raise HTTPException(404, "Diagnosis not found")
    return receipt


async def _diagnose(request: ReportDiagnosisRequest, http_request: Request, report: dict | None) -> dict:
    failure_location = StackTraceUtils.extract_failure_location(request.stack_trace or "", request.test_name)
    class_names = [c for c in (request.class_names or []) if c]
    if not class_names:
        class_names = _extract_class_names_from_text(request.test_name, request.error_message)

    keywords = _extract_failure_keywords(request.test_name, request.error_message, request.stack_trace, request.module, class_names)

    async def _resolve_suite_target():
        try:
            if dependencies.resolve_suite_target is None:
                raise RuntimeError("Suite target resolver is not configured")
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
            logger.warning("Suite target resolution failed: %s", redact_sensitive_text(target_error))
            if dependencies.make_empty_suite_target is None:
                raise RuntimeError(
                    "Empty suite target factory is not configured"
                ) from target_error
            return EvidenceBatch(dependencies.make_empty_suite_target(
                test_type=request.test_type,
                suite_version=request.suite_version,
                test_name=request.test_name,
                class_names=class_names,
                match_notes=[f"Resolution failed: {redact_sensitive_text(target_error)}"],
            ), "partial")

    # 第五路召回：Android 系统机制背景知识（ADR 0014, background-only）。
    # 报告上下文的 Android 版本统一转换为 API level 透传，version-aware
    # rerank 在这条主入口同样生效（diagnosis_recalls 统一 helper）。
    background_query = " ".join(keywords[:6]) or request.test_name or (request.error_message or "")[:120]
    background_api_level = android_api_level_from_request(request)

    async def _collect_background():
        from features.knowledge import retrieve_public_cdd_context

        background_hits = await search_system_background(
            background_query, android_api_level=background_api_level,
        )
        try:
            context = await run_owned_thread(
                retrieve_public_cdd_context, background_query, android_api_level=background_api_level,
                existing_hits=background_hits,
            )
        except Exception as exc:
            logger.warning("Public CDD context unavailable: %s", type(exc).__name__)
            return EvidenceBatch((background_hits, []), "partial" if background_hits else "failed")
        return EvidenceBatch((background_hits, context),
                             "available" if background_hits or context else "empty_or_unavailable")

    async def _collect_source():
        source_search_results = []
        failed_searches = 0
        search_terms = list(class_names[:3])
        if failure_location and failure_location.get("file_name"):
            search_terms.append(failure_location["file_name"])
        search_terms.extend(keywords[:3])

        source_search_coros = [
            run_owned_thread(search_indexed_source, term, failure_location, 5, request.android_version or '')
            for term in dict.fromkeys(search_terms) if term
        ]
        if source_search_coros:
            seen_paths = set()
            for hits in await asyncio.gather(*source_search_coros, return_exceptions=True):
                if isinstance(hits, Exception):
                    failed_searches += 1
                    logger.warning("Source search failed: %s", redact_sensitive_text(hits))
                    continue
                for hit in hits or []:
                    dedup_key = (hit.get('project'), hit.get('path'), hit.get('line'))
                    if dedup_key not in seen_paths:
                        seen_paths.add(dedup_key)
                        source_search_results.append(hit)
        return EvidenceBatch(source_search_results[:10],
                             ("partial" if source_search_results else "failed") if failed_searches else
                             ("available" if source_search_results else "empty_or_unavailable"))

    async def _collect_linked(provider):
        if not report or provider is None:
            return EvidenceBatch([], "empty_or_unavailable")
        result = await run_owned_thread(provider, http_request, report, keywords)
        entries = result.get("entries") or []
        # A retained snapshot/attempt is only a bounded candidate for this testcase.
        return EvidenceBatch(entries, "partial" if entries else "empty_or_unavailable")

    async def _synthesize(batches):
        background = batches["background"].value or ([], [])
        candidates = [
            {key: redact_sensitive_text(str(hit.get(key) or ""))[:400]
             for key in ("project", "path", "line")}
            for hit in (batches["source"].value or [])[:5] if isinstance(hit, dict)
        ]
        signal_kinds = sorted({signal["kind"] for entry in (batches["device"].value or [])
                               for signal in entry.get("signals", [])})
        # Private attachments, identifiers and historical cases remain outside model egress.
        try:
            return await run_owned_thread(
                analyze_with_ai, request.test_name, request.error_message or "",
                request.stack_trace or "", request.module or "", class_names,
                retrieval_context=background[1], source_candidates=candidates,
                evidence_signals=signal_kinds,
            )
        except Exception as exc:
            return {
                "root_cause": "", "analysis": "N/A", "ai_enabled": False,
                "ai_attempted": True, "ai_error": public_provider_error(exc),
            }

    ai_result, batches = await run_diagnosis(
        {
            "suite": _resolve_suite_target,
            "history": lambda: search_knowledge_base(http_request, request, keywords),
            "mainline_exemptions": lambda: search_mainline_exemptions(request),
            "mainline_patches": lambda: search_mainline_security_patches(request),
            "background": _collect_background,
            "source": _collect_source,
            "device": lambda: _collect_linked(getattr(dependencies, "collect_device_evidence", None)),
            "redmine": lambda: _collect_linked(getattr(dependencies, "collect_issue_evidence", None)),
        },
        _synthesize,
        required={"suite": {"available", "partial"}},
    )
    suite_target = batches["suite"].value
    kb_results = batches["history"].value or []
    mainline_exemptions = batches["mainline_exemptions"].value or []
    mainline_patches = batches["mainline_patches"].value or []
    system_background_results, retrieval_context = batches["background"].value or ([], [])
    source_search_results = batches["source"].value or []

    version_context = report_version_context(
        report, has_source_candidates=bool(source_search_results),
        linked_evidence=batches["device"].value or [],
    )
    diagnosis = {
        "test_name": request.test_name,
        "error_message": request.error_message,
        "stack_trace": request.stack_trace,
        "module": request.module,
        "report_name": request.report_name,
        "report_id": request.report_id,
        "failure_index": request.failure_index,
        "android_version": request.android_version or "",
        "source_path": request.source_path,
        "source_attached": False,
        "source_input_received": bool(request.source_code),
        "failure_location": failure_location,
        "class_names": class_names,
        "keywords": keywords,
        "ai_result": ai_result,
        "source_search_results": source_search_results[:10],
        "evidence_collection": {name: batch.status for name, batch in batches.items()},
        "linked_evidence": (batches["device"].value or []) + (batches["redmine"].value or []),
        "source_version_status": version_context["status"],
        "version_context": version_context,
        "knowledge_base_results": kb_results[:8],
        # ADR 0014: 外部 Android 系统机制背景知识。命名刻意区别于
        # knowledge_base_results —— 这里是「Android 为什么这样工作」，
        # 不是「我们以前遇到过什么」，且永远是 background，不参与根因判定。
        "system_background_results": system_background_results[:6],
        "retrieval_context": {"scope": "public_cdd_only", "candidate_count": len(retrieval_context),
                              "coverage_complete": False,
                              "references": [item["reference"] for item in retrieval_context]},
        "suite_target": suite_target,
        "mainline_exemptions": mainline_exemptions,
        "mainline_exempt": bool(mainline_exemptions),
        # Mainline release notes 的安全补丁行（CVE → 模块/版本说明），
        # 供安全补丁合入类工单（如 CVE warning→fail）定位官方模块修复。
        "mainline_security_patches": mainline_patches,
        "mainline_security_patch_hit": bool(mainline_patches),
    }
    diagnosis["summary"] = ai_result.get("root_cause") or ai_result.get("analysis") or "Diagnosis orchestration complete"
    diagnosis["patch_draft"] = _build_patch_draft(diagnosis)
    # DiagnosisReadModel：canonical 诊断读模型，
    # CLI/MCP/Assistant 消费该章节，Web 继续用原生字段渲染。
    from .diagnosis_read_model import read_model_from_report_diagnosis

    diagnosis["read_model"] = read_model_from_report_diagnosis(diagnosis)

    return diagnosis
