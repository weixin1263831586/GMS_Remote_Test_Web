from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import HTMLResponse

from features.auth import (
    AGENT_ROLE,
    AutomationCapabilityError,
    CurrentUser,
    MachineAuthorityError,
    automation_granted_capabilities,
    browser_session_page,
    get_authenticated_user,
    is_elevated,
    is_machine_principal,
    principal_owner_id,
    request_owner_scope,
    require_authenticated_user_when_auth_required,
    require_human_principal,
    require_human_principal_when_auth_required,
    require_role,
)
from features.automation.build_inputs import (
    build_parameters,
    resolve_build_patchset,
    resolve_gerrit_match_links,
    resolve_run_patch_identity,
    run_plan_inputs,
)
from features.automation.preflight import PreflightReceiptError, preflight_coordinator
from features.automation.service import (
    AutomationNotFoundError,
    AutomationService,
)
from features.build import BuildExecutionError, BuildNotFoundError, get_build_service
from features.cluster import get_cluster_service
from features.gerrit import GerritSourceError
from features.users import owner_id_from_request
from foundation.config.runtime_env import env_get
from foundation.ports import cluster as cluster_port
from foundation.security import secrets_equal
from foundation.security.redaction import redact_sensitive_data
from foundation.web.browser_assets import business_asset_response
from foundation.web.error_model import ApiError
from foundation.web.responses import error_response

from .convergence_api import router as convergence_router
from .models import AutomationReservationReleaseRequest
from .orchestrator import cleanup_state
from .plan_api import router as plans_router
from .profiles import mask_profile_secrets
from .run_history import (
    decorate_run_summary,
    run_configuration,
    run_dispatch_overview,
    run_has_build_stage,
)
from .runtime import get_automation_service
from .service import resume_plan_for_run


router = APIRouter(prefix='/api/automation')
router.include_router(plans_router)
router.include_router(convergence_router)
page_router = APIRouter()

automation_service = get_automation_service()


def _request_owner(request: Request) -> tuple[str, bool]:
    """Return the resource owner and administrator authority for mutations (ADR 0010)."""
    return request_owner_scope(request, anonymous_owner_resolver=owner_id_from_request)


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
    resume_origin = None
    try:
        parsed_result = json.loads(run.get('result_json') or '{}')
        if isinstance(parsed_result, dict) and isinstance(parsed_result.get('resume_origin'), dict):
            origin = parsed_result['resume_origin']
            if origin.get('source_run_id'):
                resume_origin = {
                    'source_run_id': str(origin.get('source_run_id') or ''),
                    'build_run_id': str(origin.get('build_run_id') or ''),
                    'target_stage': str(origin.get('target_stage') or ''),
                    'stage_label': str(origin.get('stage_label') or ''),
                    'skipped_stages': list(origin.get('skipped_stages') or []),
                }
    except (TypeError, ValueError):
        resume_origin = None
    return redact_sensitive_data({
        **run,
        'has_build_stage': run_has_build_stage(run),
        'permissions': {'can_manage': can_manage},
        'resource_cleanup_state': cleanup_state(run),
        'resume_info': resume_plan_for_run(run),
        'resume_origin': resume_origin,
    })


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
    return browser_session_page(request, html)


@page_router.get('/automation/{ui_asset}', include_in_schema=False)
def automation_ui_asset(ui_asset: str):
    """Automation 页面静态资源统一路由（CSP 收紧后禁止 inline <script>/<style>）。

    - page.css: 页面主样式；
    - page.js: 入口 chunk（事件接线、定时刷新与 DOMContentLoaded，最后加载）；
    - state.js: 顶层状态与共享助手（最先加载，worker id fallback 在此）；
    - 其余 chunk 按域拆分，由 page.html 按 script 顺序引用；拼接语义
      等价拆分前单文件（共享助手前移 / 入口初始化后移，无逻辑改写）。
    """
    if ui_asset not in {
        'page.css',
        # tab-boot.js: 头部 boot 脚本，embedded-workspace.js 揭示 frame 前选中首帧面板。
        'tab-boot.js', 'page.js', 'state.js', 'devices.js',
        'grf-config.js', 'build-config.js', 'build-gerrit.js', 'build-firmware.js', 'build-env.js', 'build-jobs.js', 'events.js', 'runs.js',
        'run-launch.js', 'trace.js',
        'patch-utils.js', 'plans.js',
        'ops-panel.js', 'convergence.js',
    }:
        # 与 redmine/gerrit 资产路由同语义（foundation.web.error_model 统一
        # envelope），不用裸 HTTPException。
        raise ApiError.not_found('automation ui asset not found')
    media_type = 'text/css; charset=utf-8' if ui_asset.endswith('.css') else 'application/javascript'
    return business_asset_response(f"/automation/{ui_asset}", media_type)


@router.get('/profiles')
async def list_automation_profiles(
    enabled_only: bool = Query(False),
    _user: CurrentUser | None = Depends(require_authenticated_user_when_auth_required),
):
    from features.automation.stage_retry import stage_retry_configuration

    return {
        'success': True,
        'data': {
            'stage_retry_configuration': stage_retry_configuration(),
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
    _user: CurrentUser = Depends(require_human_principal),
):
    try:
        if 'change_urls' in req:
            changes = await resolve_gerrit_match_links(_user.resource_owner_id, req['change_urls'])
            results = []
            for change in changes:
                preview = automation_service.dry_run_profile(profile_id, change)
                results.append({
                    'change_id': change['change_id'],
                    'patchset': change['patchset'],
                    'project': change['project'],
                    'branch': change['branch'],
                    'matched': preview['matched'],
                })
            return {'success': True, 'data': {'results': results}}
        data = automation_service.dry_run_profile(profile_id, req)
    except AutomationNotFoundError as exc:
        raise ApiError.not_found(str(exc)) from exc
    except ValueError as exc:
        raise ApiError.invalid_semantics(str(exc)) from exc
    except GerritSourceError as exc:
        raise ApiError.from_status("无法确认 Gerrit 提交，请检查链接及账号的 Gerrit 配置", exc.status_code) from exc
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
        elevated = is_elevated(request)
        patch_resolution = None
        _, build = run_plan_inputs(req.get('test_plan', {}))
        receipt_id = str(req.get('preflight_receipt_id') or '').strip()
        if receipt_id:
            try:
                patch_resolution = await asyncio.to_thread(
                    preflight_coordinator.verify_receipt_patch_resolution,
                    receipt_id,
                    req,
                    owner_id=owner,
                    actor_id=str(getattr(principal, 'id', '') or owner),
                    elevated=elevated,
                )
            except PreflightReceiptError as exc:
                return error_response(str(exc), 409)
            await asyncio.to_thread(
                automation_service.preflight, req, principal=principal, elevated=elevated,
            )
        elif 'gerrit_patch' in build:
            await asyncio.to_thread(
                automation_service.preflight, req, principal=principal, elevated=elevated,
            )
            patch_resolution = await resolve_run_patch_identity(req, owner)
        expected = req.get('expected_patch_resolution')
        if expected is not None and expected != patch_resolution:
            return error_response('SDK 仓库或 Gerrit 补丁身份已变化，请重新预检', 409)
        kwargs = {'patch_resolution': patch_resolution} if patch_resolution is not None else {}
        run = await asyncio.to_thread(
            automation_service.create_run, req, created_by=owner, principal=principal,
            elevated=elevated, **kwargs,
        )
    except GerritSourceError as exc:
        raise ApiError.from_status(str(exc), exc.status_code) from exc
    except (BuildExecutionError, BuildNotFoundError) as exc:
        return error_response(str(exc), 409)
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
        data = await preflight_coordinator.run_sync_preflight(
            automation_service,
            req,
            principal=principal,
            elevated=is_elevated(request),
            refresh=bool(req.get('refresh')),
        )
    except GerritSourceError as exc:
        raise ApiError.from_status(str(exc), exc.status_code) from exc
    except AutomationCapabilityError as exc:
        raise _automation_capability_error(exc) from exc
    except (ValueError, BuildExecutionError, BuildNotFoundError) as exc:
        return error_response(str(exc), 409)
    return {'success': True, 'data': data}


@router.post('/runs/preflight/tasks')
def start_automation_preflight_task(
    req: dict[str, Any],
    request: Request,
    principal: CurrentUser | None = Depends(require_human_principal_when_auth_required),
):
    elevated = is_elevated(request)
    try:
        # Reject missing capabilities before scheduling remote probes or registering
        # a durable task. The worker and create path still revalidate the plan.
        plan, _ = run_plan_inputs(req.get('test_plan', {}))
        automation_granted_capabilities(principal, plan, elevated=elevated)
        task = preflight_coordinator.submit_preflight_task(
            automation_service, req, principal=principal, elevated=elevated,
            refresh=bool(req.get('refresh')),
        )
    except AutomationCapabilityError as exc:
        raise exc.to_api_error() from exc
    except ValueError as exc:
        return error_response(str(exc), 409)
    return {'success': True, 'data': task}


@router.get('/runs/preflight/tasks/{task_id}')
def get_automation_preflight_task(
    task_id: str,
    request: Request,
    principal: CurrentUser | None = Depends(require_human_principal_when_auth_required),
):
    owner = str(getattr(principal, 'resource_owner_id', '') or '')
    task = preflight_coordinator.get_preflight_task(task_id, owner_id=owner)
    if task is None:
        return error_response('预检任务不存在', 404)
    return {'success': True, 'data': task}


@router.post('/runs/preflight/tasks/{task_id}/cancel')
def cancel_automation_preflight_task(
    task_id: str,
    request: Request,
    principal: CurrentUser | None = Depends(require_human_principal_when_auth_required),
):
    owner = str(getattr(principal, 'resource_owner_id', '') or '')
    task = preflight_coordinator.cancel_preflight_task(task_id, owner_id=owner)
    if task is None:
        return error_response('预检任务不存在', 404)
    return {'success': True, 'data': task}


def _automation_capability_error(exc: AutomationCapabilityError) -> ApiError:
    return exc.to_api_error()


def _load_build_server_entry(server_id: str) -> dict[str, Any] | None:
    from foundation.config import settings
    from foundation.config.paths import build_servers_path

    path = build_servers_path(settings.project_root)
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return None
    servers = data.get('servers') if isinstance(data, dict) else None
    if not isinstance(servers, list):
        return None
    for item in servers:
        if isinstance(item, dict) and str(item.get('id') or '').strip() == server_id:
            return item
    return None


def _read_remote_grf_config(
    server_id: str,
    workspace: str,
    provided_password: str = '',
) -> dict[str, Any]:
    import posixpath
    import shlex

    from features.system import ssh_manager

    clean_ws = workspace.strip()
    if (
        not clean_ws
        or not clean_ws.startswith('/')
        or any(ch in clean_ws for ch in ('\n', '\r', '\0'))
        or '..' in clean_ws.split('/')
    ):
        raise ValueError('System SDK 路径必须是合法的绝对路径')
    normalized_ws = posixpath.normpath(clean_ws)
    config_path = f"{normalized_ws.rstrip('/')}/config.json"

    server = _load_build_server_entry(server_id)
    if server is None:
        raise LookupError(f"编译服务器 '{server_id}' 不在 build_servers 配置中")
    host = str(server.get('host') or '').strip()
    username = str(server.get('username') or '').strip()
    port = int(server.get('port') or 22)
    if not host or not username:
        raise ValueError(f"编译服务器 '{server_id}' 缺少 SSH 主机或用户名配置")

    auth = server.get('auth') if isinstance(server.get('auth'), dict) else {}
    auth_env = str(auth.get('env') or '').strip()
    password = provided_password or (env_get(auth_env, '') if auth_env else '')
    key_file = str(auth.get('key_file') or '').strip() or '~/.ssh/id_rsa'

    ssh = ssh_manager.create_connection({
        'host': host,
        'port': port,
        'username': username,
        'use_key_auth': not password,
        'private_key_path': key_file,
        'password': password,
    })
    if ssh is None:
        raise RuntimeError(f'SSH 连接失败：{username}@{host}:{port}')
    try:
        quoted = shlex.quote(config_path)
        command = f'if [ -f {quoted} ]; then head -c 65536 {quoted}; else exit 44; fi'
        result = ssh_manager.execute_command(ssh, command, timeout=15)
    finally:
        try:
            ssh.close()
        except Exception:
            pass

    if getattr(result, 'timed_out', False) or result.code == -1:
        detail = (getattr(result, 'stderr', '') or '超时或连接异常').strip()[:120]
        raise RuntimeError(f'读取 config.json 超时或失败：{detail}')
    if result.code == 44:
        return {'found': False, 'path': config_path, 'config': {}}
    if result.code != 0:
        detail = (getattr(result, 'stderr', '') or f'exit={result.code}').strip()[:120]
        raise RuntimeError(f'读取 config.json 失败：{detail}')

    raw = (getattr(result, 'stdout', '') or '').strip()
    if not raw:
        return {'found': True, 'path': config_path, 'config': {}, 'error': 'config.json 内容为空'}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        return {
            'found': True,
            'path': config_path,
            'config': {},
            'error': f'config.json JSON 解析失败：{exc.msg}',
        }
    if not isinstance(parsed, dict):
        return {
            'found': True,
            'path': config_path,
            'config': {},
            'error': 'config.json 根节点必须是 JSON 对象',
        }
    return {'found': True, 'path': config_path, 'config': parsed}


@router.post('/build/grf-config')
async def read_automation_grf_config(
    req: dict[str, Any],
    request: Request,
):
    require_human_principal_when_auth_required(request)
    server_id = str(req.get('server_id') or '').strip()
    workspace = str(req.get('workspace') or '').strip()
    server_password = str(req.get('server_password') or '')
    if not server_id or not workspace:
        raise ApiError.invalid_semantics('server_id 和 workspace 不能为空')
    try:
        data = await asyncio.to_thread(
            _read_remote_grf_config, server_id, workspace, server_password,
        )
    except LookupError as exc:
        raise ApiError.not_found(str(exc)) from exc
    except ValueError as exc:
        raise ApiError.invalid_semantics(str(exc)) from exc
    except RuntimeError as exc:
        raise ApiError.from_status(str(exc), 502) from exc
    return {'success': True, 'data': data}


@router.post('/gerrit/patchset/resolve')
async def resolve_automation_patchset(
    req: dict[str, Any],
    admin: CurrentUser = Depends(require_role("admin")),
):
    try:
        if 'change_url' in req:
            data = (await resolve_gerrit_match_links(
                admin.resource_owner_id, [req['change_url']],
            ))[0]
        else:
            data = await resolve_build_patchset(admin.resource_owner_id, req)
        if 'build' in req:
            build = req['build']
            if not isinstance(build, dict):
                raise ValueError("build must be an object")
            if req.get('repo_path'):
                from features.automation.build_inputs import patchset_request

                data.update(patchset_request({**data, 'repo_path': req['repo_path']}))
            data['project_identity'] = await asyncio.to_thread(
                get_build_service().resolve_patch_projects,
                str(build.get('server_id') or ''), str(build_parameters(build).get('workspace') or ''),
                sdk_source_id=str(build.get('sdk_source_id') or ''), patches=[data],
                **({'discover': True} if req.get('discover_candidates') is True else {}),
            )
    except (ValueError, BuildExecutionError, BuildNotFoundError) as exc:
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


def _project_run_timeline(items: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """Collapse consecutive identical polling observations without deleting audit rows."""
    projected: list[dict[str, Any]] = []
    fields = ('stage', 'level', 'message', 'operation_id', 'from_status', 'to_status', 'payload')
    for item in items:
        previous = projected[-1] if projected else None
        if (
            previous
            and previous.get('domain') == item.get('domain') == 'automation'
            and previous.get('event_type') == item.get('event_type') == 'stage.poll'
            and all(previous.get(field) == item.get(field) for field in fields)
        ):
            projected[-1] = {
                **item,
                'first_observed_at': previous.get('first_observed_at', previous.get('created_at')),
                'observation_count': previous.get('observation_count', 1) + 1,
            }
        else:
            projected.append(item)
    return projected[-limit:]


@router.get('/runs/{run_id}/system-events')
async def get_automation_run_system_events(
    run_id: str,
    request: Request,
    level: str = Query(default='', max_length=16),
    query: str = Query(default='', max_length=120),
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=1_000_000),
):
    """Return run-scoped structured Controller/Worker system events."""
    try:
        _readable_run(run_id, request)
        clean_level = {
            'error': 'error', 'err': 'error', 'critical': 'error',
            'warning': 'warning', 'warn': 'warning', 'info': 'info',
        }.get(str(level or '').strip().lower(), '')
        if level and not clean_level:
            raise ApiError.malformed_request('日志级别必须是 error、warning 或 info')
        data = automation_service.list_system_events(
            run_id, level=clean_level, query=query, limit=limit, offset=offset,
        )
    except AutomationNotFoundError as exc:
        return error_response(str(exc), 404)
    return {'success': True, 'data': redact_sensitive_data(data)}


def _collect_run_command_ids(
    run: dict[str, Any],
    run_events: list[dict[str, Any]],
    system_rows: list[dict[str, Any]],
) -> list[str]:
    """Collect unique Worker command IDs associated with an automation run."""
    ordered: list[str] = []
    seen: set[str] = set()

    def _add(value: Any) -> None:
        cmd_id = str(value or '').strip()
        if cmd_id and cmd_id not in seen:
            seen.add(cmd_id)
            ordered.append(cmd_id)

    _add(run.get('flash_command_id'))
    _add(run.get('aoa_command_id'))
    try:
        result_obj = json.loads(run.get('result_json') or '{}')
    except (TypeError, ValueError):
        result_obj = {}
    if isinstance(result_obj, dict):
        for key in (
            'flash_receipt', 'flash_staging',
            'gsi_receipt', 'gsi_aoa_receipt', 'gsi_recovery',
            'bootloader_receipt', 'bootloader_recovery',
            'wifi_connection', 'aoa_recovery', 'aoa_result',
        ):
            section = result_obj.get(key)
            if isinstance(section, dict):
                _add(section.get('command_id'))
        for container_key in ('stage_checkpoints', 'stage_state'):
            container = result_obj.get(container_key)
            if isinstance(container, dict):
                for entry in container.values():
                    if isinstance(entry, dict):
                        _add(entry.get('command_id'))
    for event in run_events:
        payload = event.get('payload')
        if isinstance(payload, dict):
            _add(payload.get('command_id'))
    for sys_ev in system_rows:
        payload = sys_ev.get('payload')
        if isinstance(payload, dict):
            _add(payload.get('command_id'))
    return ordered


@router.get('/runs/{run_id}/timeline')
async def get_automation_run_timeline(
    run_id: str,
    request: Request,
    limit: int = Query(default=1000, ge=1, le=2000),
):
    """Return one correlated timeline across ATS, Worker commands and its Cluster Job."""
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
    try:
        system_rows = automation_service.list_system_events(
            run_id, limit=min(200, effective_limit), offset=0,
        ).get('items', [])
    except Exception:
        system_rows = []
    command_ids = _collect_run_command_ids(run, items, system_rows)
    loaded_command_event_keys: set[tuple[str, int]] = set()
    if command_ids:
        try:
            cluster = get_cluster_service()
        except Exception:
            cluster = None
        if cluster is not None:
            per_cmd_limit = min(500, effective_limit)
            for command_id in command_ids:
                try:
                    cmd_events = cluster_port.command_events(
                        cluster, command_id, after=-1, limit=per_cmd_limit,
                    )
                except Exception:
                    cmd_events = []
                if not cmd_events:
                    continue
                try:
                    cmd_record = cluster_port.command_record(cluster, command_id) or {}
                except Exception:
                    cmd_record = {}
                command_type = str(cmd_record.get('command_type') or '').strip()
                command_op_id = str(cmd_record.get('operation_id') or '').strip()
                for ev in cmd_events:
                    try:
                        seq = int(ev.get('sequence', 0))
                    except (TypeError, ValueError):
                        seq = 0
                    loaded_command_event_keys.add((command_id, seq))
                    ev_payload = ev.get('payload') if isinstance(ev.get('payload'), dict) else {}
                    source = str(ev.get('source') or ev.get('event_type') or 'log').strip()
                    items.append({
                        'id': ev.get('id') or seq,
                        'sequence': seq,
                        'created_at': ev.get('created_at') or '',
                        'level': ev.get('level') or 'info',
                        'domain': 'worker',
                        'stage': command_type or source or 'device_action',
                        'event_type': f'worker_log:{source}',
                        'message': ev.get('message') or '',
                        'operation_id': command_op_id,
                        'payload': {
                            **ev_payload,
                            'command_id': command_id,
                            'command_type': command_type or 'device_action',
                            'worker_id': ev.get('worker_id') or '',
                            'source': source,
                            'sequence': seq,
                        },
                    })
    for sys_ev in system_rows:
        # 跳过由 automation_run_events 镜像派生的行（dedup_key='event:*'），
        # 仅将跨组件命令、构建回执、租约异常与阶段重试并入统一运行日志。
        if str(sys_ev.get('dedup_key') or '').startswith('event:'):
            continue
        payload = sys_ev.get('payload') if isinstance(sys_ev.get('payload'), dict) else {}
        source = str(sys_ev.get('source') or 'system')
        if source.startswith('worker_log:') and payload.get('command_id') and 'sequence' in payload:
            try:
                if (str(payload['command_id']), int(payload['sequence'])) in loaded_command_event_keys:
                    continue
            except (TypeError, ValueError):
                pass
        items.append({
            'id': sys_ev.get('id'),
            'created_at': sys_ev.get('created_at') or '',
            'level': sys_ev.get('level') or 'info',
            'domain': sys_ev.get('component') or 'controller',
            'stage': sys_ev.get('stage') or source or '',
            'event_type': source,
            'message': sys_ev.get('message') or '',
            'operation_id': str(payload.get('operation_id') or ''),
            'payload': payload,
        })
    items.sort(key=lambda item: (
        str(item.get('created_at') or ''),
        int(item.get('id') or 0),
        int(item.get('sequence') or 0),
    ))
    observed_stages = list(dict.fromkeys(
        stage for item in items if item.get('domain') == 'automation'
        for stage in (item.get('from_status'), item.get('stage'), item.get('to_status')) if stage
    ))
    return {
        'success': True,
        'data': {
            'trace_id': run.get('trace_id') or run_id,
            'run_id': run_id,
            'cluster_job_id': cluster_job_id,
            'observed_stages': observed_stages,
            'items': redact_sensitive_data(_project_run_timeline(items, effective_limit)),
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
            'has_build_stage': run_has_build_stage(run),
            'dispatch_overview': run_dispatch_overview(
                run, build_job=build_job, cluster_job=cluster_job,
            ),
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
                'applied_patches': (
                    (result_summary.get('build_receipt') or {}).get('applied_gerrit_patches')
                    or (result_summary.get('retry_origin') or {}).get('applied_gerrit_patches') or []
                ),
            },
            'firmware_sha256': (
                (result_summary.get('flash_receipt') or {}).get('firmware_sha256')
                or (result_summary.get('retry_origin') or {}).get('firmware_sha256') or ''
            ),
            'report_timestamp': run.get('report_timestamp') or '',
            'report_generated_at': (
                (result_summary.get('report') or {}).get('created_at')
                or (result_summary.get('report_receipt') or {}).get('created_at')
                or ((cluster_job or {}).get('completed_at') if run.get('report_timestamp') or run.get('report_id') else '')
                or (run.get('completed_at') if run.get('report_timestamp') or run.get('report_id') else '')
                or ''
            ),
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
async def release_automation_run_reservation(
    run_id: str, request: Request,
    body: AutomationReservationReleaseRequest | None = None,
):
    _require_human_run_access(run_id, request)
    reviewed = bool(body and body.acknowledge_unconfirmed)
    reason = (body.reason if body else '').strip()
    if reviewed and not reason:
        raise ApiError.malformed_request('核对释放需要填写核对依据')
    reviewer = require_human_principal(request) if reviewed else None
    try:
        if reviewed:
            run = await asyncio.to_thread(
                automation_service.release_completed_resources, run_id,
                operator_reviewed=True, reviewer_id=principal_owner_id(request), reason=reason,
            )
        else:
            run = await asyncio.to_thread(automation_service.release_completed_resources, run_id)
    except AutomationNotFoundError as exc:
        raise ApiError.not_found('Automation run not found') from exc
    except (ValueError, RuntimeError) as exc:
        raise ApiError.conflict(str(exc)) from exc
    if cleanup_state(run) in {'pending', 'reconcile_required'}:
        try:
            parsed_result = json.loads(run.get('result_json') or '{}')
        except (TypeError, ValueError):
            parsed_result = {}
        cleanup = (parsed_result.get('resource_cleanup') if isinstance(parsed_result, dict) else None) or {}
        if cleanup.get('code') == 'DEPENDENCY_UNAVAILABLE':
            raise ApiError.dependency_unavailable(cleanup.get('error') or '预约服务暂不可用')
        raise ApiError.conflict(cleanup.get('error') or '预约尚未释放，请稍后重试')
    from foundation.security.audit import security_audit_logger

    user = reviewer or require_human_principal(request)
    security_audit_logger.log_event({
        'action_type': 'api', 'source': 'web',
        'operation': 'release_reviewed_run_reservation' if reviewed
        else 'release_completed_run_reservation',
        'client_id': principal_owner_id(request), 'username': user.username, 'run_id': run_id,
        'device_reservation_id': run.get('device_reservation_id') or '',
        'review_reason': reason, 'status_code': 200,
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
    except AutomationCapabilityError as exc:
        raise exc.to_api_error() from exc
    except MachineAuthorityError as exc:
        return error_response(str(exc), 403)
    except ValueError as exc:
        return error_response(str(exc), 409)
    return {'success': True, 'data': run}


@router.post('/runs/{run_id}/resume')
async def resume_automation_run(
    run_id: str, request: Request
):
    try:
        _require_human_run_access(run_id, request)
        run = automation_service.resume_run(
            run_id,
            principal=require_human_principal(request),
            elevated=is_elevated(request),
        )
    except AutomationNotFoundError as exc:
        return error_response(str(exc), 404)
    except AutomationCapabilityError as exc:
        raise exc.to_api_error() from exc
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
        'data': await asyncio.to_thread(
            automation_service.handle_gerrit_webhook, payload, created_by=owner_id,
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
