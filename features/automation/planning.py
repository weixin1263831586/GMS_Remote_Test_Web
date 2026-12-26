"""Human-authorized plan dispatch and bounded failed-case retries (ADR 0020)."""

from __future__ import annotations

import json
import re
import uuid
from datetime import timedelta
from urllib.parse import urlsplit, urlunsplit

from features.auth import AGENT_ROLE, auth_service, automation_granted_capabilities, is_machine_principal
from foundation.observability.timestamps import utc_now
from foundation.security.redaction import redact_sensitive_text
from foundation.security.secrets import decrypt_secret, encrypt_secret

from .build_inputs import resolve_run_patch_identity_sync
from .models import TERMINAL_STATUSES, AutomationRunCreateRequest
from .plan_models import (
    PlanSchedule,
    PlanSettingsRequest,
    TestPlanRequest,
    partition_expected_hashes,
    utc_text,
    validate_persisted_execution_plan,
)
from .plan_store import PlanConflictError, PlanStore


def json_object(value: str) -> dict:
    try:
        result = json.loads(value or '{}')
    except (ValueError, TypeError):
        return {}
    return result if isinstance(result, dict) else {}


def public_plan(plan: dict) -> dict:
    return {key: value for key, value in plan.items() if key not in ('template_ciphertext', 'username', 'schedule_json', 'labels_json')} | {
        'schedule': json_object(plan['schedule_json']),
        'labels': json.loads(plan.get('labels_json') or '[]'),
    }


class AutomationPlanner:
    def __init__(self, service, *, owner_resolver=None, clock=None):
        self.service = service
        self.store = PlanStore(service.store)
        self.owner_resolver = owner_resolver or auth_service.get_enabled_user
        self.clock = clock or utc_now

    @staticmethod
    def require_human(principal):
        if (principal is None or principal.role in (AGENT_ROLE, 'agent') or is_machine_principal(principal)
                or principal.actor_id != principal.resource_owner_id):
            raise ValueError('Test plans require an authenticated human owner')

    def owned(self, plan_id: str, principal) -> dict:
        self.require_human(principal)
        plan = self.store.get(plan_id)
        if plan is None or plan['created_by'] != principal.resource_owner_id:
            raise LookupError('Test plan not found')
        return plan

    def save(self, request: TestPlanRequest, principal, *, plan_id: str = '') -> dict:
        self.require_human(principal)
        if not request.name.strip():
            raise ValueError('Test plan name is required')
        if plan_id:
            self.owned(plan_id, principal)
        steps = []
        for body in request.runs:
            run, secrets = self.service.prepare_run(body, created_by=principal.resource_owner_id, principal=principal)
            steps.append({'run': run, 'secrets': secrets})
        now = self.clock()
        return public_plan(self.store.save({
            'id': plan_id or 'plan_' + uuid.uuid4().hex[:12],
            'created_by': principal.resource_owner_id, 'username': principal.username,
            'name': request.name.strip(), 'enabled': int(request.enabled),
            'stop_on_failure': int(request.stop_on_failure),
            'schedule_json': request.schedule.model_dump_json(),
            'labels_json': json.dumps(request.labels, ensure_ascii=False),
            'template_ciphertext': encrypt_secret(json.dumps(steps)), 'step_count': len(steps),
            'next_run_at': request.schedule.next_after(now) if request.enabled else '',
            'created_at': utc_text(now), 'updated_at': utc_text(now),
        }, version=request.version))

    def enabled(self, plan_id: str, principal, *, enabled: bool, version: int) -> dict:
        plan = self.owned(plan_id, principal)
        # Re-enabling requires current authority for all stored templates.
        if enabled:
            for step in self._steps(plan):
                self._authorize(step['run'])
        schedule = PlanSchedule.model_validate_json(plan['schedule_json'])
        return public_plan(self.store.set_enabled(plan_id, enabled,
                           schedule.next_after(self.clock()) if enabled else '', version=version))

    def settings(self, plan_id: str, request, principal) -> dict:
        plan = self.owned(plan_id, principal)
        if not request.name.strip():
            raise ValueError('Test plan name is required')
        if request.enabled:
            for step in self._steps(plan):
                self._authorize(step['run'])
        plan.update(name=request.name.strip(), enabled=int(request.enabled),
                    labels_json=json.dumps(request.labels, ensure_ascii=False),
                    stop_on_failure=int(request.stop_on_failure), schedule_json=request.schedule.model_dump_json(),
                    next_run_at=request.schedule.next_after(self.clock()) if request.enabled else '',
                    updated_at=utc_text(self.clock()))
        return public_plan(self.store.save(plan, version=request.version))

    @staticmethod
    def _steps(holder: dict) -> list[dict]:
        steps = json.loads(decrypt_secret(holder['template_ciphertext']))
        if not isinstance(steps, list) or not steps:
            raise ValueError('Stored test plan is invalid')
        return steps

    def _authorize(self, run: dict):
        principal = self.owner_resolver(run.get('created_by_username', ''))
        self.require_human(principal)
        if principal.resource_owner_id != run['created_by']:
            raise ValueError('Test plan owner is unavailable')
        plan = json.loads(run['test_plan_json'])
        validate_persisted_execution_plan(plan)
        self.service._require_patch_authority(plan.get('build') or {}, principal)
        self.service._require_partition_authority(plan, principal)
        required = set(automation_granted_capabilities(principal, plan))
        granted = set(filter(None, run.get('granted_capabilities', '').split(',')))
        if not required.issubset(granted):
            raise ValueError('Stored authorization does not cover the test plan')
        return principal

    def _materialize(self, template: dict, *, plan_id: str, batch_id: str, index: int) -> dict:
        base = template['run']
        principal = self._authorize(base)
        body = {key: base[key] for key in AutomationRunCreateRequest.model_fields if key in base}
        body.update(test_plan=json.loads(base['test_plan_json']), devices=json.loads(base['devices_json']))
        self.service._prepare_cluster_plan(body, body['test_plan'], owner_id=principal.resource_owner_id)
        build = body['test_plan'].get('build') or {}
        if 'gerrit_patch' in build:
            # A recurring plan is authorization for future runs, not permission
            # to apply a changed patchset or unconfirmed SDK baseline.
            stored = build.pop('patch_resolution', None)
            encrypted = (template.get('secrets') or {}).get('build_server_password')
            password = decrypt_secret(encrypted) if encrypted else ''
            resolution = resolve_run_patch_identity_sync(
                {**body, 'build_server_password': password}, principal.resource_owner_id,
            )
            if stored is not None and stored != resolution:
                raise ValueError('定时计划的 SDK 或 Gerrit 补丁已变化，请重新确认并保存计划')
            build['patch_resolution'] = resolution
        run = AutomationRunCreateRequest(**body).to_run_dict(self.service.new_run_id())
        run.update(created_by=base['created_by'], actor_id=principal.actor_id,
                   created_by_username=base['created_by_username'],
                   granted_capabilities=base['granted_capabilities'], retry_limit=base['retry_limit'],
                   plan_id=plan_id, plan_batch_id=batch_id, source_type='schedule',
                   source_key=f'plan:{batch_id}:{index}')
        return {'run': run, 'secrets': template.get('secrets', {})}

    def start(self, plan_id: str, principal=None, *, due_plan: dict | None = None) -> str:
        plan = due_plan if due_plan is not None else self.owned(plan_id, principal)
        batch_id = 'batch_' + uuid.uuid4().hex[:12]
        first = None if due_plan is not None and plan['active_batch_id'] else self._materialize(
            self._steps(plan)[0], plan_id=plan['id'], batch_id=batch_id, index=0)
        now = self.clock()
        schedule = PlanSchedule.model_validate_json(plan['schedule_json'])
        started = self.store.start_batch(plan, batch_id, first, now=utc_text(now),
                                        next_run_at=schedule.next_after(now), due=due_plan is not None)
        return batch_id if started else ''

    def _retry(self, run: dict) -> tuple[str, dict | None]:
        limit, index = int(run.get('retry_limit') or 0), int(run.get('retry_index') or 0)
        if run['status'] != 'completed' or not limit:
            return 'done', None
        summary = json_object(run['test_summary_json'])
        if summary.get('outcome') != 'failed':
            return 'done', None
        if index >= limit:
            return 'retry_limit_reached', None
        folder = summary.get('retry_dir', '')
        if (not isinstance(folder, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,255}', folder)
                or not run.get('worker_id') or not run.get('report_id')
                or summary.get('retry_worker_id') != run['worker_id']):
            return 'missing_retry_context', None
        plan = json_object(run['test_plan_json'])
        if not plan.get('test_suite'):
            return 'missing_retry_context', None
        policy = validate_persisted_execution_plan(plan)
        # A reused serial does not prove the original firmware is installed.
        evidence = json_object(run.get('result_json') or '{}')
        # Retrying a failed test without re-flashing is safe only when the
        # parent's exact staged bytes and completed flash receipt agree.
        flashed = (plan.get('flash') or {}).get('mode') != 'skip'
        if flashed:
            staging = evidence.get('flash_staging') or {}
            receipt = evidence.get('flash_receipt') or {}
            build = evidence.get('build_receipt') or {}
            digest = str(receipt.get('firmware_sha256') or '').lower()
            staged_digest = str(staging.get('firmware_sha256') or '').lower()
            build_digest = str(build.get('artifact_sha256') or '').lower()
            if (not re.fullmatch(r'[0-9a-f]{64}', digest)
                    or (staged_digest and staged_digest != digest)
                    or (build_digest and build_digest != digest)
                    or not str(receipt.get('command_id') or '')):
                return 'missing_retry_artifact_identity', None
        partition = plan.get('gsi')
        bootloader = plan.get('bootloader', 'keep')
        observed = (evidence.get('bootloader_verified') or evidence.get('gsi_verified')
                    or evidence.get('post_flash') or {})
        if partition:
            receipt = evidence.get('gsi_receipt') or {}
            try:
                expected_hashes = partition_expected_hashes(plan, evidence)
            except ValueError:
                expected_hashes = {}
            if (not expected_hashes or receipt.get('sha256') != expected_hashes
                    or not receipt.get('command_id') or not (evidence.get('gsi_verified') or {}).get('verified')):
                return 'missing_retry_partition_identity', None
        if partition or bootloader != 'keep' or plan.get('retry_environment'):
            keys = ('system_fingerprint', 'vendor_fingerprint', 'bootloader_locked')
            if observed.get('verified') is not True or any(not observed.get(key) for key in keys):
                return 'missing_retry_partition_identity', None
            environment = {key: observed[key] for key in keys}
            if plan.get('retry_environment') and plan['retry_environment'] != environment:
                return 'missing_retry_partition_identity', None
            plan['retry_environment'] = environment
        expected = str(plan.get('retry_fingerprint') or '')
        if (plan.get('flash') or {}).get('mode') != 'skip' or expected or plan.get('retry_environment'):
            if observed.get('verified') is not True or not observed.get('fingerprint'):
                return 'missing_retry_firmware_identity', None
            if expected and observed['fingerprint'] != expected:
                return 'missing_retry_firmware_identity', None
            plan['retry_fingerprint'] = observed['fingerprint']
        plan.update(flash={'mode': 'skip'}, retry_dir=folder, worker_id=run['worker_id'])
        for key in ('build', 'jenkins', 'aoa', 'gsi', 'bootloader', 'test_module', 'test_case', 'modules'):
            plan.pop(key, None)
        principal = self._authorize({**run, 'test_plan_json': json.dumps(plan)})
        retry_capabilities = automation_granted_capabilities(principal, plan)
        origin = evidence.get('retry_origin') or {}
        patch_receipt = (evidence.get('build_receipt') or {}).get('applied_gerrit_patch')
        patch_receipts = (evidence.get('build_receipt') or {}).get('applied_gerrit_patches') or []
        firmware_sha256 = (evidence.get('flash_receipt') or {}).get('firmware_sha256')
        if expected and origin.get('fingerprint') == expected:
            patch_receipt = patch_receipt or origin.get('applied_gerrit_patch')
            patch_receipts = patch_receipts or origin.get('applied_gerrit_patches') or []
            firmware_sha256 = firmware_sha256 or origin.get('firmware_sha256')
        child = AutomationRunCreateRequest(
            profile_id=run['profile_id'], project=run['project'], branch=run['branch'],
            artifact_path=run['artifact_path'], devices=json.loads(run['devices_json']), test_plan=plan,
        ).to_run_dict(self.service.new_run_id())
        root = run.get('retry_root_run_id') or run['id']
        child.update(created_by=run['created_by'], actor_id=principal.actor_id,
                     created_by_username=run['created_by_username'],
                     granted_capabilities=','.join(retry_capabilities), worker_id=run['worker_id'],
                     retry_of_run_id=run['id'], retry_root_run_id=root, retry_index=str(index + 1),
                     retry_limit=str(limit), source_type='auto_retry', source_key=f'retry:{root}:{index + 1}',
                     plan_id=run.get('plan_id', ''), plan_batch_id=run.get('plan_batch_id', ''),
                     not_before=utc_text(self.clock() + timedelta(seconds=policy.delay_seconds)),
                     jenkins_build_number=run.get('jenkins_build_number', ''),
                     build_artifact_id=run.get('build_artifact_id', ''),
                     gerrit_change_id=run.get('gerrit_change_id', ''),
                     gerrit_patchset=run.get('gerrit_patchset', ''),
                     result_json=json.dumps({'retry_origin': {
                         'run_id': run['id'],
                         'cluster_job_id': run.get('cluster_job_id', ''),
                         'attempt_id': run.get('attempt_id', ''),
                         'report_id': run['report_id'],
                         'report_timestamp': run.get('report_timestamp', ''),
                         'worker_id': run['worker_id'],
                         'retry_dir': folder,
                         'build_id': run.get('jenkins_build_number', ''),
                         'build_artifact_id': run.get('build_artifact_id', ''),
                         'fingerprint': plan.get('retry_fingerprint', ''),
                         'applied_gerrit_patch': patch_receipt,
                         'applied_gerrit_patches': patch_receipts or ([patch_receipt] if patch_receipt else []),
                         'firmware_sha256': firmware_sha256,
                         'gsi_receipt': evidence.get('gsi_receipt') or origin.get('gsi_receipt'),
                         'environment': plan.get('retry_environment'),
                     }}, ensure_ascii=False))
        return 'retried', {'run': child, 'secrets': {}}

    def tick(self) -> dict[str, int]:
        counts = {'automatic_retries': 0, 'scheduled_batches': 0, 'advanced_batches': 0}
        from features.automation.orchestrator import cleanup_state

        for run in self.store.terminal_followups():
            if cleanup_state(run) in {'pending', 'reconcile_required'}:
                continue
            try:
                decision, child = self._retry(run)
            except (ValueError, LookupError):
                decision, child = 'retry_authorization_unavailable', None
            counts['automatic_retries'] += self.store.finish_followup(run, decision=decision, prepared=child)
        for batch in self.store.batches(active_only=True):
            run = self.service.store.get_run(batch['last_run_id'])
            if not run or run['status'] not in TERMINAL_STATUSES:
                continue
            if run['followup_state'] in ('', 'retried'):
                continue
            if cleanup_state(run) in {'pending', 'reconcile_required'}:
                continue
            no_test = json_object(run['test_plan_json']).get('test_mode') == 'skip'
            failed = run['status'] != 'completed' or (not no_test and json_object(run['test_summary_json']).get('outcome') != 'passed')
            if batch['status'] == 'stopping' or run['status'] == 'cancelled':
                counts['advanced_batches'] += self.store.advance_batch(batch, None, status='cancelled')
            elif failed and batch['stop_on_failure']:
                counts['advanced_batches'] += self.store.advance_batch(batch, None, status='failed')
            elif batch['next_step'] >= batch['step_count']:
                counts['advanced_batches'] += self.store.advance_batch(batch, None, status='completed', step_failed=failed)
            else:
                try:
                    step = self._steps(batch)[batch['next_step']]
                    prepared = self._materialize(step, plan_id=batch['plan_id'], batch_id=batch['id'], index=batch['next_step'])
                    counts['advanced_batches'] += self.store.advance_batch(batch, prepared, step_failed=failed)
                except (ValueError, LookupError):
                    self.store.advance_batch(batch, None, status='failed')
        now = self.clock()
        for plan in self.store.due(utc_text(now)):
            try:
                counts['scheduled_batches'] += bool(self.start(plan['id'], due_plan=plan))
            except PlanConflictError:
                continue
            except (ValueError, LookupError):
                self.store.defer_error(plan, next_run_at=PlanSchedule.model_validate_json(plan['schedule_json']).next_after(now),
                                       message='Scheduled dispatch failed; check owner permissions and resource preflight')
        return counts


def clean_export(value):
    if isinstance(value, dict):
        return {key: clean_export(item) for key, item in value.items()
                if not any(word in key.lower() for word in ('password', 'token', 'secret', 'credential', 'private_key'))}
    if isinstance(value, list):
        return [clean_export(item) for item in value]
    if isinstance(value, str):
        if value.startswith(('http://', 'https://')):
            parsed = urlsplit(value)
            host = parsed.netloc.rsplit('@', 1)[-1]
            return urlunsplit((parsed.scheme, host, parsed.path, '', ''))
        return redact_sensitive_text(value)
    return value


def export_plan(planner, plan_id, principal):
    plan = planner.owned(plan_id, principal)
    runs = []
    for step in planner._steps(plan):
        run = step['run']
        body = {key: run[key] for key in AutomationRunCreateRequest.model_fields if key in run}
        body.update(test_plan=json_object(run['test_plan_json']), devices=json.loads(run['devices_json']),
                    source_type='manual', source_key='')
        runs.append(clean_export(body))
    return {'schema_version': 1, 'plan': {
        'name': plan['name'], 'schedule': json_object(plan['schedule_json']), 'enabled': False,
        'stop_on_failure': bool(plan['stop_on_failure']), 'labels': json.loads(plan.get('labels_json') or '[]'),
        'runs': runs,
    }}


def import_plan(planner, payload, principal):
    if payload.get('schema_version') != 1 or not isinstance(payload.get('plan'), dict):
        raise ValueError('Unsupported plan export format')
    body = clean_export(payload['plan'])
    body.update(enabled=False, version=0)
    return planner.save(TestPlanRequest.model_validate(body), principal)


def bulk_settings(planner, selections: list, principal, changes: dict):
    if not selections or len(selections) > 100:
        raise ValueError('Select between 1 and 100 plans')
    if len({entry['id'] for entry in selections}) != len(selections):
        raise ValueError('Duplicate plan selection')
    updates = []
    for selection in selections:
        old = planner.owned(selection['id'], principal)
        body = {'name': old['name'], 'enabled': bool(old['enabled']),
                'stop_on_failure': bool(old['stop_on_failure']), 'schedule': json_object(old['schedule_json']),
                'labels': json.loads(old.get('labels_json') or '[]'), 'version': selection['version'], **changes}
        settings = PlanSettingsRequest.model_validate(body)
        if settings.enabled:
            for step in planner._steps(old):
                planner._authorize(step['run'])
        updates.append((old, settings))
    with planner.service.store._connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        for old, settings in updates:
            current = conn.execute('SELECT version,created_by FROM automation_test_plans WHERE id=?', (old['id'],)).fetchone()
            if not current or current['version'] != settings.version or current['created_by'] != principal.resource_owner_id:
                raise PlanConflictError('A selected plan changed; reload before applying bulk changes')
        now_text = utc_text(planner.clock())
        for old, settings in updates:
            conn.execute('''UPDATE automation_test_plans SET enabled=?,stop_on_failure=?,schedule_json=?,labels_json=?,
                next_run_at=?,updated_at=?,version=version+1 WHERE id=?''',
                         (int(settings.enabled), int(settings.stop_on_failure), settings.schedule.model_dump_json(),
                          json.dumps(settings.labels, ensure_ascii=False),
                          settings.schedule.next_after(planner.clock()) if settings.enabled else '', now_text, old['id']))
    return {'updated': len(updates)}
