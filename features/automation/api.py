from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import HTMLResponse, Response

from features.auth import (
    AGENT_ROLE,
    AutomationCapabilityError,
    CurrentUser,
    MachineAuthorityError,
    browser_session_page,
    get_authenticated_user,
    is_elevated,
    is_machine_principal,
    principal_owner_id,
    require_authenticated_user,
    require_authenticated_user_when_auth_required,
    require_human_principal,
    require_human_principal_when_auth_required,
    require_role,
)
from features.automation.build_inputs import resolve_build_patchset
from features.automation.repository import AutomationStore
from features.automation.service import (
    AutomationNotFoundError,
    AutomationService,
)
from features.cluster import get_cluster_service
from features.gerrit import GerritSourceError
from features.users import owner_id_from_request
from foundation import cluster_port
from foundation.config import settings
from foundation.config_paths import automation_profiles_path
from foundation.error_model import ApiError
from foundation.redaction import redact_sensitive_data
from foundation.responses import error_response
from foundation.runtime_env import env_get
from foundation.security import secrets_equal

from .orchestrator import cleanup_state
from .plan_api import router as plans_router
from .profiles import mask_profile_secrets
from .run_history import decorate_run_summary, run_configuration


router = APIRouter(prefix='/api/automation')
router.include_router(plans_router)
page_router = APIRouter()


def _default_profiles_path() -> Path:
    return automation_profiles_path(settings.project_root)


automation_service = AutomationService(
    store=AutomationStore(settings.data_root / 'automation/automation.sqlite3'),
    profiles_path=_default_profiles_path(),
    cluster_provider=get_cluster_service,
)


def _request_owner(request: Request) -> tuple[str, bool]:
    """Return the resource owner and administrator authority for mutations.

    Ownership compares against the resource-owner ACCOUNT (ADR 0010): an
    agent token sees runs created by its enrolling account, so token
    rotation never orphans a run.
    """
    user = get_authenticated_user(request)
    if user is None:
        user = require_authenticated_user_when_auth_required(request)
    if user is None:
        return owner_id_from_request(request), False
    if user.role == "admin":
        return "", True
    return user.resource_owner_id, False


def _is_human_run_user(request: Request, user: CurrentUser | None) -> bool:
    return bool(user is not None and user.role not in {AGENT_ROLE, 'agent', 'worker_service'}
                and not is_machine_principal(user)
                and getattr(request.state, 'auth_method', None) not in {'agent_token', 'machine_authority'})


def _run_read_scope(request: Request) -> tuple[str, bool]:
    """Web records are shared with the team; machine readers keep their scope."""
    owner, _admin = _request_owner(request)
    user = get_authenticated_user(request)
    return (user.resource_owner_id, _is_human_run_user(request, user)) if user is not None else (owner, False)


def _public_run(run: dict[str, Any], request: Request) -> dict[str, Any]:
    user = get_authenticated_user(request)
    can_manage = bool(_is_human_run_user(request, user)
                      and (user.role == 'admin' or str(run.get('created_by') or '') == user.resource_owner_id))
    return redact_sensitive_data({**run, 'permissions': {'can_manage': can_manage},
                                  'resource_cleanup_state': cleanup_state(run)})


def _readable_run(run_id: str, request: Request) -> dict[str, Any]:
    owner, see_all = _run_read_scope(request)
    run = automation_service.get_run(run_id)
    if not see_all and str(run.get('created_by') or '') != owner:
        raise AutomationNotFoundError('Automation run not found')
    return run


def _owned_run(run_id: str, request: Request) -> dict[str, Any]:
    run = automation_service.get_run(run_id)
    owner, see_all = _request_owner(request)
    if not see_all and str(run.get("created_by") or "") != owner:
        raise ApiError.forbidden('只有运行创建者或管理员可以操作此运行')
    return run


def _require_human_run_access(run_id: str, request: Request) -> dict[str, Any]:
    """Owner check for run mutations, refusing agent/machine principals.

    Cancelling or retrying a run mutates the orchestration surface itself
    (ADR 0012): only the owning human account (or an admin) may do it.
    """

    user = require_human_principal(request)
    if not _is_human_run_user(request, user):
        raise ApiError.forbidden('运行操作需要人类账号')
    return _owned_run(run_id, request)


def configure_automation_service(service: AutomationService) -> None:
    global automation_service
    automation_service = service


@page_router.get('/automation', response_class=HTMLResponse)
async def automation_page(request: Request):
    ui_dir = Path(__file__).with_name('ui')
    html = (ui_dir / 'page.html').read_text(encoding='utf-8')
    html = html.replace(
        '{{AUTOMATION_CSS}}',
        (ui_dir / 'page.css').read_text(encoding='utf-8'),
    )
    return browser_session_page(request, html)


@page_router.get('/automation/{ui_asset}', include_in_schema=False)
def automation_ui_asset(ui_asset: str):
    """Automation 页面脚本统一路由（CSP 收紧后禁止 inline <script>）。

    - page.js: 入口 chunk（事件接线、定时刷新与 DOMContentLoaded，最后加载）；
    - state.js: 顶层状态与共享助手（最先加载，worker id fallback 在此）；
    - 其余 chunk 按域拆分，由 page.html 按 script 顺序引用；拼接语义
      等价拆分前单文件（共享助手前移 / 入口初始化后移，无逻辑改写）。
    """
    if ui_asset not in {
        # tab-boot.js: 头部 boot 脚本，embedded-workspace.js 揭示 frame 前选中首帧面板。
        'tab-boot.js', 'page.js', 'state.js', 'devices.js',
        'build-config.js', 'build-jobs.js', 'events.js', 'runs.js',
        'run-launch.js', 'trace.js',
        'patch-utils.js', 'view-restore.js', 'plans.js',
        'ops-panel.js',
    }:
        # 与 redmine/gerrit 资产路由同语义（foundation.error_model 统一
        # envelope），不用裸 HTTPException。
        raise ApiError.not_found('automation ui asset not found')
    ui_dir = Path(__file__).with_name('ui')
    js = (ui_dir / ui_asset).read_text(encoding='utf-8')
    return Response(
        js,
        media_type='application/javascript',
        headers={'Cache-Control': 'no-store, no-cache, must-revalidate'},
    )


@router.get('/profiles')
async def list_automation_profiles(
    enabled_only: bool = Query(False),
    _user: CurrentUser | None = Depends(require_authenticated_user_when_auth_required),
):
    return {
        'success': True,
        'data': {
            # 读回表面一律遮蔽凭据；真实值只在服务端存储与执行路径。
            'items': [
                mask_profile_secrets(profile)
                for profile in automation_service.list_profiles(
                    enabled_only=enabled_only
                )
            ]
        },
    }


@router.post('/profiles')
async def save_automation_profile(
    req: dict[str, Any],
    _admin: CurrentUser = Depends(require_role("admin")),
):
    try:
        profile = automation_service.save_profile(req)
    except ValueError as exc:
        return error_response(str(exc), 400)
    return {
        'success': True,
        'data': {
            'profile': mask_profile_secrets(profile),
            'items': [
                mask_profile_secrets(item)
                for item in automation_service.list_profiles()
            ],
        },
    }


@router.put('/profiles/{profile_id}')
async def update_automation_profile(
    profile_id: str,
    req: dict[str, Any],
    _admin: CurrentUser = Depends(require_role("admin")),
):
    body = dict(req or {})
    body['id'] = profile_id
    return await save_automation_profile(body)


@router.post('/profiles/{profile_id}/dry-run')
async def dry_run_automation_profile(
    profile_id: str,
    req: dict[str, Any],
    _user: CurrentUser = Depends(require_authenticated_user),
):
    try:
        data = automation_service.dry_run_profile(profile_id, req)
    except AutomationNotFoundError as exc:
        return error_response(str(exc), 404)
    return {'success': True, 'data': mask_profile_secrets(data)}


@router.post('/runs')
async def create_automation_run(
    req: dict[str, Any], request: Request
):
    # ADR 0012: runs are a human-operator surface. Agent tokens and machine
    # principals must not create (or chain) runs — the pipeline's authority
    # is snapshotted from the human creator at this single entry point. An
    # elevated human session (admin re-verification) consents to the full
    # plan capability union, mirroring the firmware workbench's gate.
    try:
        principal = require_human_principal(request)
        owner = principal_owner_id(request)
        run = automation_service.create_run(
            req, created_by=owner, principal=principal,
            elevated=is_elevated(request),
        )
    except AutomationCapabilityError as exc:
        raise _automation_capability_error(exc) from exc
    except ValueError as exc:
        return error_response(str(exc), 400)
    return {'success': True, 'data': run}


@router.post('/runs/preflight')
async def preflight_automation_run(
    req: dict[str, Any],
    request: Request,
    principal: CurrentUser | None = Depends(require_human_principal_when_auth_required),
):
    try:
        # ADR 0012: 预检与创建共用同一 capability compiler（审计：Preflight
        # 必须代表“权限层面确实能跑”，不能出现预检✅创建❌）。提权判定与
        # create 一致，避免提权会话预检通过、创建被拒（或反向）。
        data = automation_service.preflight(
            req, principal=principal, elevated=is_elevated(request)
        )
        build = (req.get('test_plan') or {}).get('build') or {}
        if 'gerrit_patch' in build:
            data['gerrit_patch'] = await resolve_build_patchset(principal.resource_owner_id, build['gerrit_patch'])
    except GerritSourceError as exc:
        raise ApiError.from_status(str(exc), exc.status_code) from exc
    except AutomationCapabilityError as exc:
        raise _automation_capability_error(exc) from exc
    except ValueError as exc:
        return error_response(str(exc), 409)
    return {'success': True, 'data': data}


def _automation_capability_error(exc: AutomationCapabilityError) -> ApiError:
    return ApiError.forbidden(
        str(exc),
        details={'elevation_required': True, 'missing_capabilities': exc.missing},
        next_actions=({'action': '使用管理员凭据临时提权，或请管理员授予所需权限'},),
    )


@router.post('/gerrit/patchset/resolve')
async def resolve_automation_patchset(
    req: dict[str, Any],
    admin: CurrentUser = Depends(require_role("admin")),
):
    try:
        data = await resolve_build_patchset(admin.resource_owner_id, req)
    except ValueError as exc:
        raise ApiError.invalid_semantics(str(exc)) from exc
    except GerritSourceError as exc:
        raise ApiError.from_status(str(exc), exc.status_code) from exc
    return {'success': True, 'data': data}


@router.get('/runs')
async def list_automation_runs(
    request: Request,
    status: str = Query(''),
    limit: int = Query(50, ge=1, le=500),
    query: str = '',
    profile_id: str = '',
    worker_id: str = '',
    outcome: str = '',
    reports_only: bool = False,
    cursor: str = '',
):
    owner, see_all = _run_read_scope(request)
    if len(query) > 256 or len(profile_id) > 256 or len(worker_id) > 256:
        raise ApiError.malformed_request('Run filter exceeds 256 characters')
    try:
        page = automation_service.list_run_page(
            status=status, limit=limit, created_by='' if see_all else owner,
            query=query.strip(), profile_id=profile_id, worker_id=worker_id,
            outcome=outcome, reports_only=reports_only, cursor=cursor,
        )
    except ValueError as exc:
        raise ApiError.malformed_request(str(exc)) from exc
    page['items'] = [_public_run(run, request) for run in page.get('items', [])]
    return {
        'success': True,
        'data': page,
    }


@router.get('/runs/{run_id}')
async def get_automation_run(run_id: str, request: Request):
    try:
        run = _readable_run(run_id, request)
    except AutomationNotFoundError as exc:
        return error_response(str(exc), 404)
    return {'success': True, 'data': _public_run(run, request)}


@router.get('/dashboard')
async def automation_dashboard(request: Request):
    """Aggregate run/build counts for the GMS ATS dashboard."""
    from collections import Counter

    from features.automation.models import TERMINAL_STATUSES
    from features.build import get_build_service

    owner, see_all = _run_read_scope(request)
    runs = automation_service.list_run_summaries(
        limit=500, created_by='' if see_all else owner
    )
    run_by_status = dict(Counter(run['status'] for run in runs))
    completed_total = sum(
        count for status, count in run_by_status.items() if status in TERMINAL_STATUSES
    )
    run_by_profile: dict[str, dict[str, int]] = {}
    for run in runs:
        bucket = run_by_profile.setdefault(run.get('profile_id') or 'manual', {})
        bucket[run['status']] = bucket.get(run['status'], 0) + 1

    try:
        build_jobs = get_build_service().list_jobs(limit=500)
        if not see_all:
            visible_runs = {run['id'] for run in runs}
            build_jobs = [
                job for job in build_jobs
                if job.get('automation_run_id') in visible_runs
            ]
    except Exception:
        build_jobs = []
    build_by_status = dict(Counter(job['status'] for job in build_jobs))

    return {
        'success': True,
        'data': {
            'run_total': len(runs),
            'run_by_status': run_by_status,
            'run_by_profile': run_by_profile,
            'completed_total': completed_total,
            'build_total': len(build_jobs),
            'build_by_status': build_by_status,
        },
    }


@router.get('/runs/{run_id}/events')
async def get_automation_run_events(
    run_id: str, request: Request
):
    try:
        _readable_run(run_id, request)
        events = automation_service.list_events(run_id)
    except AutomationNotFoundError as exc:
        return error_response(str(exc), 404)
    return {'success': True, 'data': {'items': redact_sensitive_data(events)}}


@router.get('/runs/{run_id}/timeline')
async def get_automation_run_timeline(
    run_id: str,
    request: Request,
    limit: int = Query(default=1000, ge=1, le=2000),
):
    """Return one correlated timeline across ATS and its Cluster Job."""
    try:
        run = _readable_run(run_id, request)
    except AutomationNotFoundError as exc:
        return error_response(str(exc), 404)
    effective_limit = limit if isinstance(limit, int) else 1000
    items = []
    for event in automation_service.list_events(run_id):
        item = dict(event)
        try:
            item['payload'] = json.loads(item.pop('payload_json') or '{}')
        except (TypeError, ValueError):
            item['payload'] = {}
        item['domain'] = 'automation'
        items.append(item)
    cluster_job_id = str(run.get('cluster_job_id') or '')
    if cluster_job_id:
        try:
            cluster_events = cluster_port.job_timeline(
                get_cluster_service(), cluster_job_id, limit=effective_limit
            )
        except Exception:
            cluster_events = []
        for event in cluster_events:
            items.append({**event, 'domain': 'cluster'})
    items.sort(key=lambda item: (str(item.get('created_at') or ''), int(item.get('id') or 0)))
    return {
        'success': True,
        'data': {
            'trace_id': run.get('trace_id') or run_id,
            'run_id': run_id,
            'cluster_job_id': cluster_job_id,
            'items': redact_sensitive_data(items[:effective_limit]),
        },
    }


@router.get('/runs/{run_id}/trace')
async def get_automation_run_trace(
    run_id: str, request: Request
):
    """Correlate a run with its build job, commit, artifact and report."""
    try:
        run = _readable_run(run_id, request)
    except AutomationNotFoundError as exc:
        return error_response(str(exc), 404)

    import json

    from features.build import get_build_service

    build_job = None
    build_job_id = run.get('jenkins_build_number') or ''
    if build_job_id:
        try:
            build_job = get_build_service().get_job(build_job_id)
        except Exception:
            build_job = None
    try:
        result_summary = json.loads(run.get('result_json') or '{}')
    except json.JSONDecodeError:
        result_summary = {}
    cluster_job = None
    if run.get('cluster_job_id'):
        try:
            cluster_job = cluster_port.job_record(
                get_cluster_service(), run['cluster_job_id']
            )
        except Exception:
            cluster_job = None
    return {
        'success': True,
        'data': redact_sensitive_data({
            'run_id': run['id'],
            'trace_id': run.get('trace_id') or run['id'],
            'state_version': run.get('state_version', 1),
            'recovery_count': run.get('recovery_count', 0),
            'last_recovered_at': run.get('last_recovered_at', ''),
            'profile_id': run['profile_id'],
            'status': run['status'],
            'retry_of_run_id': run.get('retry_of_run_id') or '',
            'requested_by': run.get('requested_by') or '',
            'retry_root_run_id': run.get('retry_root_run_id') or '',
            'retry_index': run.get('retry_index') or 0,
            'retry_limit': run.get('retry_limit') or 0,
            'plan_batch_id': run.get('plan_batch_id') or '',
            'test_summary': decorate_run_summary({
                'test_summary_json': run.get('test_summary_json') or '{}',
            })['test_summary'],
            'test_configuration': run_configuration(run),
            'build_job_id': build_job_id,
            'build_job': build_job,
            'artifact_path': run.get('artifact_path') or '',
            'build_artifact_id': run.get('build_artifact_id') or '',
            'worker_id': run.get('worker_id') or '',
            'device_reservation_id': run.get('device_reservation_id') or '',
            'flash_stage_id': run.get('flash_stage_id') or '',
            'flash_command_id': run.get('flash_command_id') or '',
            'cluster_job_id': run.get('cluster_job_id') or '',
            'attempt_id': run.get('attempt_id') or '',
            'cluster_job': cluster_job,
            'commit': {
                'gerrit_change_id': run.get('gerrit_change_id') or '',
                'branch': run.get('branch') or '',
                'project': run.get('project') or '',
                'gerrit_patchset': run.get('gerrit_patchset') or '',
                'gerrit_subject': run.get('gerrit_subject') or '',
                'applied_patch': (
                    (result_summary.get('build_receipt') or {}).get('applied_gerrit_patch')
                    or (result_summary.get('retry_origin') or {}).get('applied_gerrit_patch')
                ),
            },
            'firmware_sha256': (
                (result_summary.get('flash_receipt') or {}).get('firmware_sha256')
                or (result_summary.get('retry_origin') or {}).get('firmware_sha256') or ''
            ),
            'report_timestamp': run.get('report_timestamp') or '',
            'report_id': run.get('report_id') or '',
            'result_summary': result_summary,
        }),
    }


@router.get('/runs/{run_id}/progress')
def get_automation_run_progress(run_id: str, request: Request):
    from .telemetry import run_progress

    try:
        run = _readable_run(run_id, request)
    except AutomationNotFoundError as exc:
        raise ApiError.not_found('Automation run not found') from exc
    try:
        cluster = get_cluster_service()
    except RuntimeError as exc:
        raise ApiError.dependency_unavailable('Cluster telemetry is unavailable') from exc
    return {'success': True, 'data': redact_sensitive_data(run_progress(run, cluster))}


@router.post('/runs/{run_id}/cancel')
async def cancel_automation_run(
    run_id: str, request: Request
):
    try:
        _require_human_run_access(run_id, request)
        run = automation_service.cancel_run(run_id)
    except AutomationNotFoundError as exc:
        return error_response(str(exc), 404)
    except RuntimeError as exc:
        return error_response(str(exc), 409)
    return {'success': True, 'data': run}


@router.post('/runs/{run_id}/release-reservation')
async def release_automation_run_reservation(run_id: str, request: Request):
    try:
        _require_human_run_access(run_id, request)
        run = await asyncio.to_thread(automation_service.release_completed_resources, run_id)
    except AutomationNotFoundError as exc:
        raise ApiError.not_found('Automation run not found') from exc
    except (ValueError, RuntimeError) as exc:
        raise ApiError.conflict(str(exc)) from exc
    if cleanup_state(run) == 'pending':
        cleanup = json.loads(run.get('result_json') or '{}').get('resource_cleanup') or {}
        if cleanup.get('code') == 'DEPENDENCY_UNAVAILABLE':
            raise ApiError.dependency_unavailable(cleanup.get('error') or '预约服务暂不可用')
        raise ApiError.conflict(cleanup.get('error') or '预约尚未释放，请稍后重试')
    from foundation.security_audit import security_audit_logger

    user = require_human_principal(request)
    security_audit_logger.log_event({
        'action_type': 'api', 'source': 'web', 'operation': 'release_completed_run_reservation',
        'client_id': principal_owner_id(request), 'username': user.username, 'run_id': run_id,
        'device_reservation_id': run.get('device_reservation_id') or '', 'status_code': 200,
    })
    return {'success': True, 'data': _public_run(run, request)}


@router.post('/runs/{run_id}/retry')
async def retry_automation_run(
    run_id: str, request: Request
):
    try:
        _require_human_run_access(run_id, request)
        # ADR 0012: Retry 重新走当前主体的授权计算（含提权状态），旧 Run
        # 的能力快照不再自动生效。
        run = automation_service.retry_run(
            run_id,
            principal=require_human_principal(request),
            elevated=is_elevated(request),
        )
    except AutomationNotFoundError as exc:
        return error_response(str(exc), 404)
    except MachineAuthorityError as exc:
        return error_response(str(exc), 403)
    except ValueError as exc:
        return error_response(str(exc), 409)
    return {'success': True, 'data': run}


@router.post('/worker/tick')
async def automation_worker_tick(
    executor: str = Query('http', pattern='^(http|stub)$'),
    _admin: CurrentUser = Depends(require_role("admin")),
):
    # 自动化状态机包含长耗时阻塞操作，在线程中执行。
    data = await asyncio.to_thread(automation_service.worker_tick, executor)
    return {
        'success': True,
        'data': data,
    }


@router.get('/worker/status')
async def automation_worker_status(
    _user: CurrentUser | None = Depends(require_authenticated_user_when_auth_required),
):
    from features.automation.worker import get_worker_status

    return {'success': True, 'data': get_worker_status()}


@router.post('/gerrit/webhook')
async def handle_gerrit_webhook(
    payload: dict[str, Any],
    automation_token: str = Header(default='', alias='X-GMS-Automation-Token'),
):
    expected = env_get('GMS_AUTOMATION_WEBHOOK_TOKEN', '').strip()
    if not expected:
        raise ApiError.dependency_unavailable('GMS_AUTOMATION_WEBHOOK_TOKEN is required')
    if not secrets_equal(automation_token, expected):
        raise ApiError.unauthenticated(
            'Invalid automation webhook token',
            next_actions=({'action': 'Provide the valid X-GMS-Automation-Token header'},),
        )
    owner_id = env_get('GMS_AUTOMATION_OWNER_ID', '').strip()
    if not owner_id:
        raise ApiError.dependency_unavailable('GMS_AUTOMATION_OWNER_ID is required')
    return {
        'success': True,
        'data': automation_service.handle_gerrit_webhook(
            payload,
            created_by=owner_id,
        ),
    }


@router.post('/gerrit/poll')
async def poll_gerrit_changes(
    limit: int = Query(100, ge=1, le=500),
    admin: CurrentUser = Depends(require_role("admin")),
):
    return {
        'success': True,
        'data': await automation_service.poll_gerrit_changes(
            limit,
            # ADR 0010: store the platform ACCOUNT id (admin is human, so
            # this equals admin.id, but keep the canonical owner accessor).
            created_by=admin.resource_owner_id,
        ),
    }
