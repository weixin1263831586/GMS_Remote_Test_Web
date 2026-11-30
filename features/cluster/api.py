from __future__ import annotations

import asyncio
import base64
import ipaddress
import logging
import re
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response

from features.auth import (
    CurrentUser,
    auth_service,
    authentication_required,
    ensure_agent_worker_allowed,
    get_authenticated_user,
    is_elevated,
    require_authenticated_user,
    require_authenticated_user_when_auth_required,
    require_elevated_admin_when_auth_required,
    require_resource_owner,
    require_role,
)
from foundation.archives import is_complete_archive_file
from foundation.error_model import ApiError

from .config import ClusterConfig
from .models import (
    ClusterSuiteDownload,
    ClusterSuiteExtract,
    CommandCreate,
    WorkerHeartbeat,
    WorkerRegistration,
)
from .repository import ClusterRepository
from .service import ClusterService
from .worker_auth import (
    authenticate_worker as _authenticate,
)
from .worker_auth import (
    revoke_worker_token as _revoke_worker_token,
)


router = APIRouter(prefix="/api/cluster", tags=["cluster"])
page_router = APIRouter()
cluster_service: ClusterService | None = None
logger = logging.getLogger(__name__)


def configure_cluster(data_root: str | Path) -> ClusterService:
    global cluster_service
    if cluster_service is not None:
        cluster_service.stop_watchdog()
    config = ClusterConfig.load()
    repository = ClusterRepository(
        Path(data_root) / "cluster/cluster.sqlite3",
        claim_lease_ttl_seconds=config.lease_ttl_seconds,
    )
    from foundation.device_locks import device_lock_manager

    device_lock_manager.configure_local_worker(config.local_worker_id)
    cluster_service = ClusterService(repository, config=config)
    cluster_service.start_watchdog()
    return cluster_service


def service() -> ClusterService:
    if cluster_service is None:
        raise RuntimeError("cluster service is not configured")
    return cluster_service


@page_router.get("/cluster", response_class=HTMLResponse)
def cluster_page():
    ui_dir = Path(__file__).with_name("ui")
    html = (ui_dir / "page.html").read_text(encoding="utf-8")
    html = html.replace("{{CLUSTER_CSS}}", (ui_dir / "page.css").read_text(encoding="utf-8"))
    html = html.replace("{{DEFAULT_MAX_JOBS}}", str(ClusterConfig.load().default_max_jobs))
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


@page_router.get("/cluster/{ui_asset}", include_in_schema=False)
def cluster_ui_asset(ui_asset: str):
    """Cluster 页面脚本统一路由（CSP 收紧后禁止 inline <script>）。

    - tab-boot.js: CSP 安全的头部脚本，首帧绘制前选择正确 Tab；
    - page.js: 入口 chunk（事件接线与初始化，最后加载）；
    - state.js: 顶层状态与共享助手（最先加载）；开头含 embedded-workspace
      就绪标记与 ECharts 本地 vendor 加载器（原 page-boot.js /
      page-echarts.js 并入，均为数十字节，不再单独成文件）；
    - modal-controller.js: 弹框焦点控制器（初始焦点/Tab 陷阱/关闭恢复）；
    - 其余 chunk 按域拆分（jobs/workers/dash/library/management），由
      page.html 按 script 顺序引用，拼接语义等价拆分前单文件。
    """
    if ui_asset not in {
        "page.js", "tab-boot.js", "modal-controller.js",
        "state.js", "jobs.js", "workers.js", "dash-charts.js",
        "dash-render.js", "library.js", "management.js",
    }:
        # 与 redmine/gerrit 资产路由同语义（foundation.error_model 统一
        # envelope），不用裸 HTTPException。
        raise ApiError.not_found("cluster ui asset not found")
    ui_dir = Path(__file__).with_name("ui")
    js = (ui_dir / ui_asset).read_text(encoding="utf-8")
    return Response(
        js,
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache"},
    )


@router.post("/workers/register")
def register_worker(body: WorkerRegistration, request: Request,
                    authorization: str | None = Header(default=None)):
    _authenticate(body.worker_id, authorization)
    # Hostnames reported by Workers are often only resolvable on their own
    # LAN. The connection address must be reachable from this Controller.
    try:
        ipaddress.ip_address(body.address)
    except ValueError:
        source = request.client.host if request.client else ""
        try:
            ipaddress.ip_address(source)
        except ValueError:
            pass
        else:
            body = body.model_copy(update={"address": source})
    worker = service().repository.register_worker(body.model_dump())
    if not service().repository.list_suites(body.worker_id):
        service().repository.create_command({
            "worker_id": body.worker_id,
            "command_type": "refresh_suites",
            "operation_id": (
                f"inventory-refresh:{body.worker_id}:"
                f"{worker.get('connection_generation', 0)}"
            ),
            "payload": {},
        })
    return {"success": True, "worker": worker,
            "session_id": worker.get("session_id", ""),
            "connection_generation": worker.get("connection_generation", 0)}


@router.post("/workers/{worker_id}/heartbeat")
def heartbeat(worker_id: str, body: WorkerHeartbeat, authorization: str | None = Header(default=None)):
    _authenticate(worker_id, authorization)
    try:
        worker = service().repository.heartbeat(worker_id, body.model_dump())
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if worker is None:
        raise HTTPException(404, "worker is not registered")
    try:
        from features.devices import (
            get_adb_proxy_service,
            reconcile_cluster_usbip_heartbeat,
        )

        reconcile_cluster_usbip_heartbeat(
            worker_id,
            [item.model_dump() for item in body.devices],
        )
        get_adb_proxy_service().observe_worker(worker_id, body.adb_proxy)
    except Exception:
        logger.warning(
            "Failed to reconcile USB/IP inventory for Worker %s",
            worker_id,
            exc_info=True,
        )
    reconciled = []
    from .commands_api import synchronize_command

    for state in body.command_states:
        command = service().repository.ack_command(
            worker_id, state.id, state.model_dump(exclude={"id"})
        )
        if command is None:
            continue
        try:
            synchronize_command(command)
        except Exception:
            logger.warning(
                "Failed to reconcile Worker command %s during heartbeat",
                state.id,
                exc_info=True,
                extra={
                    "worker_id": worker_id,
                    "command_id": state.id,
                    "session_id": body.session_id,
                },
            )
            continue
        reconciled.append(state.id)
    return {
        "success": True,
        "worker": worker,
        "reconciled_command_ids": reconciled,
        "revoked_attempt_ids": worker.get("revoked_attempt_ids", []),
    }


@router.get("/workers")
def list_workers(request: Request):
    _require_agent_scope_when_agent(request, "devices.read")
    return {"success": True, "workers": _visible_workers(request)}


@router.get("/worker-tests")
def list_worker_tests(
    request: Request,
    worker_id: str = Query(default=""),
):
    if (worker_id and not service().effective_enabled
            and worker_id != service().config.local_worker_id):
        raise HTTPException(409, "cluster mode is disabled")
    tests = service().repository.list_worker_tests(worker_id)
    if not service().effective_enabled:
        tests = [item for item in tests
                 if item["worker_id"] == service().config.local_worker_id]
    user = get_authenticated_user(request)
    if user is None and authentication_required():
        user = require_authenticated_user(request)
    if user and user.role != "admin":
        visible = []
        for item in tests:
            # External tests come from host process scanning and have no
            # owning user; expose their basic info (PID, suite, devices,
            # uptime) to all authenticated users.
            if item.get("source") == "external":
                visible.append(item)
                continue
            job_id = str(item.get("job_id") or "")
            job = service().repository.get_job(job_id) if job_id else None
            # ADR 0010: job.owner_id stores the resource-owner ACCOUNT.
            if job and job.get("owner_id") == user.resource_owner_id:
                visible.append(item)
        tests = visible
    return {"success": True, "tests": tests,
            "retention": {"automatic_cleanup": False,
                          "policy": "artifacts and test history are retained until explicitly deleted"}}


@router.get("/metrics/history")
def get_metrics_history(
    request: Request,
    worker_id: str = Query(default=""),
):
    _require_agent_scope_when_agent(request, "devices.read")
    svc = service()
    if worker_id and not svc.effective_enabled and worker_id != svc.config.local_worker_id:
        raise HTTPException(409, "cluster mode is disabled")
    # Agent token 的可见 Worker 集合按 ACL 收敛（与 /workers 同口径）；
    # 人类会话保持原全量行为。
    if getattr(request.state, "auth_method", "") == "agent_token":
        visible_ids = {worker["id"] for worker in _visible_workers(request)}
        if worker_id:
            if worker_id not in visible_ids:
                raise HTTPException(404, "worker not found")
            return {
                "success": True,
                "metrics": svc.repository.get_worker_metrics_history(worker_id),
            }
        metrics = []
        for visible_id in sorted(visible_ids):
            metrics.extend(svc.repository.get_worker_metrics_history(visible_id))
        return {"success": True, "metrics": metrics}
    return {"success": True, "metrics": svc.repository.get_worker_metrics_history(worker_id)}


@router.delete("/workers/{worker_id}")
async def delete_worker(
    worker_id: str,
    _admin: CurrentUser | None = Depends(require_elevated_admin_when_auth_required),
):
    svc = service()
    if worker_id == svc.config.local_worker_id:
        raise HTTPException(409, "local Worker cannot be deleted")
    worker = next((item for item in svc.list_workers() if item.get("id") == worker_id), None)
    if worker is None:
        raise HTTPException(404, "worker not found")
    if int(worker.get("running_jobs") or 0) > 0:
        raise HTTPException(
            409,
            "Worker has a running platform or external test and cannot be deleted",
        )
    # Remove a reachable remote Agent first.  An offline Worker cannot ACK an
    # uninstall command, but its stale inventory and revoked token must still
    # be removable from the Controller.
    if worker.get("status") in {"online", "busy"}:
        await _run_worker_command(worker_id, "uninstall_agent", {}, timeout=15)
    if not svc.repository.delete_worker(worker_id):
        raise HTTPException(409, "Worker has an active job and cannot be deleted")
    _revoke_worker_token(worker_id)
    return {"success": True, "deleted": worker_id}


@router.get("/status")
def cluster_status(request: Request):
    _require_agent_scope_when_agent(request, "devices.read")
    svc = service()
    config = svc.config
    # The local bridge remains online in single-host mode, but it must not
    # override the explicit runtime mode selected by the user.
    workers = _visible_workers(request)
    local_online = any(
        w['id'] == config.local_worker_id and w.get('status') in {'online', 'busy'}
        for w in workers
    )
    enabled = svc.effective_enabled
    return {"success": True, "enabled": enabled,
            "remote_dispatch_enabled": config.remote_dispatch_enabled and enabled,
            "global_device_pool_enabled": config.global_device_pool_enabled and enabled,
            "lease_enforcement_enabled": config.lease_enforcement_enabled and enabled,
            "local_worker_id": config.local_worker_id,
            "local_worker_online": local_online,
            "worker_count": len(workers),
            # The shell needs the same directory immediately after status.
            # Reuse this already-computed snapshot to avoid a second startup
            # query to /workers; the dedicated endpoint remains compatible.
            "workers": workers}



def _require_cluster_enabled(remote: bool = False) -> None:
    svc = service()
    config = svc.config
    # Local-worker operations always work — even when cluster mode is off.
    # This keeps single-host mode fully functional.
    if not remote:
        return
    if not svc.effective_enabled:
        raise HTTPException(409, "cluster mode is disabled")
    if not config.remote_dispatch_enabled:
        raise HTTPException(409, "remote dispatch is disabled")


def _command_owner_id(request: Request, user: CurrentUser | None) -> str:
    """Best-effort owner tagging for commands created on behalf of a user.

    Returns the authenticated account id so non-admin creators can still
    poll their own command status; empty in anonymous dev mode.
    """
    authenticated = user or get_authenticated_user(request)
    return str(authenticated.id) if authenticated else ""


def _require_agent_scope_when_agent(request: Request, scope: str) -> None:
    """Scope gate for Agent Service Tokens on cluster read endpoints.

    Mirrors the jobs.api jobs.read enforcement (ADR 0006) with the
    /api/cluster/devices variant: machine and Agent principals need their
    explicit capability; human sessions retain their existing access because
    the user role does not carry devices.read/suites.read. Anonymous dev-mode
    callers pass as before.
    """
    user = get_authenticated_user(request)
    if user is not None and user.role == "agent_service" and not user.has_permission(scope):
        raise HTTPException(
            status_code=403,
            detail={
                "message": f"Agent token scope '{scope}' required",
                "scope_required": scope,
            },
        )


def _visible_workers(request: Request):
    workers = service().list_workers()
    if getattr(request.state, "auth_method", "") == "agent_token":
        record = getattr(request.state, "agent_token_record", None)
        workers = [worker for worker in workers if auth_service.agent_acl_allows(record, "workers", worker["id"])]
    return workers


@router.get("/hosts")
def list_hosts(request: Request):
    """Return the stable host directory used by host-scoped UI pages."""
    _require_agent_scope_when_agent(request, "devices.read")
    hosts = []
    workers = _visible_workers(request)
    if not service().effective_enabled:
        workers = [worker for worker in workers if worker["id"] == service().config.local_worker_id]
    for worker in workers:
        capabilities = worker.get("capabilities") or {}
        address = worker.get("address") or worker.get("hostname") or ""
        ssh_user = capabilities.get("ssh_user", "")
        hosts.append({
            "worker_id": worker["id"],
            "name": worker.get("name") or worker["id"],
            "hostname": worker.get("hostname", ""),
            "address": address,
            "ssh_user": ssh_user,
            "ssh_connection": f"{ssh_user}@{address}" if ssh_user and address else "",
            "status": worker.get("status", "offline"),
            "capabilities": capabilities,
        })
    return {"success": True, "hosts": hosts}


@router.get("/commands/{command_id}")
def get_command(command_id: str, request: Request):
    command = service().repository.get_command(command_id)
    if not command:
        raise HTTPException(404, "command not found")
    user = get_authenticated_user(request)
    if user is None and authentication_required():
        user = require_authenticated_user(request)
    if user and user.role != "admin" and not is_elevated(request):
        job_id = str(command.get("job_id") or "")
        job = service().repository.get_job(job_id) if job_id else None
        owner_id = str((command.get("payload") or {}).get("owner_id") or "")
        # ADR 0010: both job.owner_id and payload.owner_id store the
        # resource-owner ACCOUNT id, not the (possibly synthetic) actor id.
        if not (
            (job and job.get("owner_id") == user.resource_owner_id)
            or owner_id == user.resource_owner_id
        ):
            raise HTTPException(404, "command not found")
    return {"success": True, "command": _redact_command_payload(command)}


def _redact_command_payload(command: dict[str, Any]) -> dict[str, Any]:
    """Strip secrets from a command payload before browser serialization.

    device_action(wifi) 在 Controller 侧把全局配置的 wifi.password 填入
    payload 并随 cluster_commands 持久化；命令 owner（普通用户）可以通过
    本端点读回完整 payload，等于泄露共享基础设施凭据。返回前统一打码。
    """
    payload = command.get("payload")
    if not isinstance(payload, dict):
        return command
    redacted = False
    safe_payload = dict(payload)
    for key in ("password", "wifi_password"):
        if safe_payload.get(key):
            safe_payload[key] = "***redacted***"
            redacted = True
    if not redacted:
        return command
    return {**command, "payload": safe_payload}


@router.get("/suites")
def list_suites(
    request: Request,
    worker_id: str = Query(default=""),
):
    _require_agent_scope_when_agent(request, "suites.read")
    raw_suites = service().repository.list_suites(worker_id)
    local_worker_id = service().config.local_worker_id
    local_present = any(item.get("worker_id") == local_worker_id for item in raw_suites)
    if (not local_present and (not worker_id or worker_id == local_worker_id)):
        # The bridge normally refreshes this inventory. Keep the single-host
        # page usable during the first heartbeat or after a stale DB refresh.
        from .local_bridge import scan_local_suites

        raw_suites = list(raw_suites)
        raw_suites.extend(
            {**item, "worker_id": local_worker_id}
            for item in scan_local_suites()
        )
    suites = []
    for item in raw_suites:
        test_type = str(item.get("suite_type") or "").lower()
        version = str(item.get("suite_version") or "")
        full_version = f"android-{test_type}-{version}" if version and not version.startswith("android-") else version
        suites.append({
            "worker_id": item.get("worker_id", ""),
            "suite_type": item.get("suite_type", ""),
            "suite_version": version,
            "test_type": test_type,
            "version": full_version,
            "tools_path": item.get("tools_path", ""),
            "full_path": item.get("tools_path", ""),
            "suite_key": item.get("suite_key", ""),
            "available": bool(item.get("available", 1)),
        })
    # Agent token 只能看到其 ACL 允许的 Worker 的套件清单（与 /workers 同口径）。
    if getattr(request.state, "auth_method", "") == "agent_token":
        visible_ids = {worker["id"] for worker in _visible_workers(request)}
        suites = [item for item in suites if item.get("worker_id") in visible_ids]
    return {"success": True, "suites": suites}


def _local_execute(command_type: str, payload: dict) -> dict:
    """Execute a command directly on the Controller host (local Worker)."""
    from worker.config import WorkerConfig
    from worker.suite_actions import execute_suite_action as _exec_suite

    from .local_bridge import _suite_roots, scan_local_suites

    if command_type == "refresh_devices":
        from worker.device_actions import probe_devices

        return {"devices": probe_devices(include_details=True)}
    if command_type == "refresh_suites":
        return {"suites": scan_local_suites()}
    if command_type == "suite_action":
        config = WorkerConfig.__new__(WorkerConfig)
        config.suite_roots = _suite_roots()
        return _exec_suite(config, payload)
    if command_type == "file_browse":
        from worker.device_actions import browse_directory

        # 默认打开套件根目录（如 ~/GMS-Suite），未配置则回落主目录。
        default_dir = next(
            (Path(root) for root in _suite_roots() if Path(root).expanduser().exists()),
            None,
        )
        # 与远端 Worker 的 file_browse 同一边界：浏览限制在套件根内，
        # 防止本机桥把 Controller 任意主机路径回显给调用方。
        allowed_roots = [
            Path(root).expanduser() for root in _suite_roots()
        ]
        try:
            return browse_directory(
                str(payload.get("path") or ""),
                default_path=default_dir,
                allowed_roots=allowed_roots,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    if command_type == "get_config":
        return _read_local_worker_config()
    if command_type == "update_config":
        return _update_local_worker_config(payload)
    if command_type == "adb_proxy":
        from features.devices import pair_code_for_worker
        from worker.adb_proxy import execute_adb_proxy_action

        action = str(payload.get("action") or "")
        pair_code = ""
        if action in {"source_start", "target_connect"}:
            source_worker_id = str(payload.get("source_worker_id") or "")
            pair_code = pair_code_for_worker(
                source_worker_id,
                service().config.local_worker_id,
                str(payload.get("access_token") or ""),
            )
        return execute_adb_proxy_action(action, payload, pair_code=pair_code)
    if command_type in {"ensure_vnc", "restart_vnc"}:
        from features.system import vnc_manager

        result = (vnc_manager.restart_local_vnc() if command_type == "restart_vnc"
                  else vnc_manager.ensure_local_vnc())
        return {
            **result,
            "rfb_ok": bool(result.get("x11vnc_running")),
            "websockify_listening": bool(result.get("websockify_running")),
        }
    if command_type == "check_vpn":
        from features.system import check_local_vpn_connected

        return {"connected": check_local_vpn_connected()}
    raise HTTPException(400, f"local execution not supported for {command_type}")


def _worker_config_path() -> Path:
    import os
    return Path(os.getenv("GMS_WORKER_CONFIG",
                          Path.home() / ".config/gms-worker/config.json"))


_CONFIG_FIELDS = {"max_jobs": int}


def _read_local_worker_config() -> dict:
    import json
    path = _worker_config_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raw = {}
    return {key: raw.get(key) for key in _CONFIG_FIELDS}


def _update_local_worker_config(updates: dict) -> dict:
    import json
    import subprocess
    path = _worker_config_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raw = {}
    changed = {}
    for key, caster in _CONFIG_FIELDS.items():
        if key in updates:
            try:
                raw[key] = caster(updates[key])
                changed[key] = raw[key]
            except (TypeError, ValueError):
                raise HTTPException(400, f"invalid value for {key}") from None
    if not changed:
        return {"updated": changed, "restarted": False}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(raw, indent=2, ensure_ascii=False), encoding="utf-8")
    # 配置已落盘；重启 Worker agent 并回传真实结果，不再发后即忘地谎报成功。
    result: dict = {"updated": changed, "restarted": False}
    try:
        restart = subprocess.run(
            ["systemctl", "--user", "restart", "gms-worker-agent"],
            capture_output=True, text=True, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        result["restart_error"] = str(exc)
        return result
    result["restarted"] = restart.returncode == 0
    if not result["restarted"]:
        result["restart_error"] = (
            restart.stderr or restart.stdout or "restart failed"
        ).strip()
    return result


async def _run_worker_command(worker_id: str, command_type: str, payload: dict, timeout: float = 10):
    worker = service().repository.get_worker(worker_id)
    if worker is None:
        # 等待运行中的 Worker 在数据清理后重新注册。
        for _ in range(60):
            await asyncio.sleep(0.1)
            worker = service().repository.get_worker(worker_id)
            if worker is not None:
                break
    if not worker or worker.get("status") not in {"online", "busy"}:
        raise HTTPException(409, "worker is not online")
    # Controller 本机命令直接执行。
    if worker_id == service().config.local_worker_id:
        return await asyncio.to_thread(_local_execute, command_type, payload)
    command = service().repository.create_command({
        "worker_id": worker_id, "command_type": command_type, "payload": payload,
    })
    for _ in range(max(1, int(timeout * 10))):
        await asyncio.sleep(0.1)
        current = service().repository.get_command(command["id"])
        if current and current["status"] in {"completed", "failed", "cancelled"}:
            if current["status"] != "completed":
                result = current.get("result") or {}
                if result.get("error_code"):
                    raise HTTPException(502, {
                        "message": current.get("error") or "worker command failed",
                        **result,
                    })
                raise HTTPException(502, current.get("error") or "worker command failed")
            return current.get("result") or {}
    raise HTTPException(504, "worker command timed out")


@router.get("/suites/files")
async def cluster_suite_files(
    request: Request,
    worker_id: str = Query(...), suite_path: str = Query(...),
    path: str = Query(default=""),
):
    _require_agent_scope_when_agent(request, "suites.read")
    ensure_agent_worker_allowed(request, worker_id)
    _require_cluster_enabled(remote=worker_id != service().config.local_worker_id)
    result = await _run_worker_command(worker_id, "suite_action", {
        "action": "list", "suite_path": suite_path, "path": path,
    })
    return {"success": True, "data": result}


@router.get("/files/browse")
async def cluster_file_browse(
    worker_id: str = Query(...),
    path: str = Query(default=""),
    _admin: CurrentUser | None = Depends(require_elevated_admin_when_auth_required),
):
    """Browse one directory on a Worker host (admin elevation, same as /api/files/list)."""
    _require_cluster_enabled(remote=worker_id != service().config.local_worker_id)
    try:
        result = await _run_worker_command(worker_id, "file_browse", {"path": path})
    except HTTPException as exc:
        detail = exc.detail
        message = detail.get("message") if isinstance(detail, dict) else str(detail)
        if "unsupported command type" in str(message) and "file_browse" in str(message):
            raise HTTPException(
                502,
                f"Worker {worker_id} 的 agent 版本过旧，不支持目录浏览；"
                "请在集群管理页重新部署该 Worker 后重试",
            ) from exc
        raise
    return {"success": True, "data": result}


@router.get("/suites/search")
async def cluster_suite_search(
    request: Request,
    worker_id: str = Query(...), suite_path: str = Query(...),
    query: str = Query(..., min_length=1),
    limit: int = Query(default=30, ge=1, le=200),
):
    _require_agent_scope_when_agent(request, "suites.read")
    ensure_agent_worker_allowed(request, worker_id)
    _require_cluster_enabled(remote=worker_id != service().config.local_worker_id)
    result = await _run_worker_command(worker_id, "suite_action", {
        "action": "search", "suite_path": suite_path, "query": query, "limit": limit,
    }, timeout=30)
    return {"success": True, "data": result}


@router.post("/suites/results")
async def cluster_suite_results(
    request: Request,
    worker_id: str = Query(...),
    suite_path: str = Query(...),
    _user: CurrentUser | None = Depends(require_authenticated_user_when_auth_required),
    metadata_only: bool = False,
    test_type: str = "",
    limit: int = Query(default=100, ge=1, le=100),
):
    from features.test_execution import (
        extract_project_from_result_fields,
        parse_tradefed_list_results,
    )

    _require_agent_scope_when_agent(request, "suites.read")
    ensure_agent_worker_allowed(request, worker_id)
    _require_cluster_enabled(remote=worker_id != service().config.local_worker_id)
    if metadata_only:
        result = await _run_worker_command(worker_id, "suite_action", {
            "action": "report_summaries", "suite_path": suite_path,
            "test_type": test_type, "limit": limit,
        }, timeout=100)
        return {"success": True, **result, "worker_id": worker_id}
    result = await _run_worker_command(worker_id, "suite_action", {
        "action": "list_results", "suite_path": suite_path,
    }, timeout=100)
    parsed = parse_tradefed_list_results(result.get("raw_output") or "")
    results = parsed.get("results", [])
    # Enrich project from device_serial/product (no XML access on remote worker).
    for item in results:
        if not item.get("project"):
            project = extract_project_from_result_fields(item)
            if project:
                item["project"] = project
    return {
        "success": True,
        "columns": parsed.get("columns", []),
        "results": results,
        "count": len(parsed.get("results", [])),
        "worker_id": worker_id,
        "launcher": result.get("launcher", ""),
    }


@router.post("/suites/download")
def cluster_suite_download(
    body: ClusterSuiteDownload,
    request: Request,
    _admin: CurrentUser = Depends(require_role("admin")),
):
    _require_cluster_enabled(remote=body.worker_id != service().config.local_worker_id)
    worker = service().repository.get_worker(body.worker_id)
    if not worker or worker.get("status") not in {"online", "busy"}:
        raise HTTPException(409, "worker is not online")
    if body.sha256 and not (worker.get('capabilities') or {}).get('suite_cache_sha256_v1'):
        raise ApiError.conflict('Update the Worker Agent before using verified suite caching')
    # 套件库内的压缩包若残缺（如下载中断的 ZIP），直接拒绝下发，
    # 避免向 Worker 传输数 GB 后才在解压阶段失败。
    filename = str(body.filename or "")
    if filename:
        from .transfers.api import controller_suite_archives

        library_archive = next(
            (item for item in controller_suite_archives() if item.name == filename),
            None,
        )
        if library_archive is not None and not is_complete_archive_file(str(library_archive)):
            raise HTTPException(
                409,
                f"suite archive is incomplete or corrupted: {filename}; "
                "delete and re-download it",
            )
    owner_id = _command_owner_id(request, _admin)
    command = service().repository.create_command({
        "worker_id": body.worker_id, "command_type": "suite_action",
        "payload": {"action": "download_url", "url": body.url, "sha256": body.sha256,
                    "filename": body.filename, "size_bytes": body.size_bytes,
                    "owner_id": owner_id},
    })
    return {"success": True, "accepted": True, "command_id": command["id"]}


@router.get("/suites/archives")
async def cluster_suite_archives(
    worker_id: str = Query(...),
    _admin: CurrentUser = Depends(require_role("admin")),
):
    _require_cluster_enabled(remote=worker_id != service().config.local_worker_id)
    result = await _run_worker_command(worker_id, "suite_action", {"action": "list_archives"})
    return {"success": True, **result}


@router.post("/suites/extract")
def cluster_suite_extract(
    body: ClusterSuiteExtract,
    request: Request,
    _admin: CurrentUser = Depends(require_role("admin")),
):
    _require_cluster_enabled(remote=body.worker_id != service().config.local_worker_id)
    worker = service().repository.get_worker(body.worker_id)
    if not worker or worker.get("status") not in {"online", "busy"}:
        raise HTTPException(409, "worker is not online")
    owner_id = _command_owner_id(request, _admin)
    command = service().repository.create_command({
        "worker_id": body.worker_id, "command_type": "suite_action",
        "payload": {"action": "extract", "archive_path": body.archive_path,
                    "target_dir_name": body.target_dir_name,
                    "owner_id": owner_id},
    })
    return {"success": True, "accepted": True, "command_id": command["id"]}


@router.get("/suites/download")
async def cluster_suite_download_file(
    request: Request,
    worker_id: str = Query(...), suite_path: str = Query(...),
    path: str = Query(...), inline: bool = Query(default=False),
):
    _require_agent_scope_when_agent(request, "suites.read")
    ensure_agent_worker_allowed(request, worker_id)
    _require_cluster_enabled(remote=worker_id != service().config.local_worker_id)
    result = await _run_worker_command(worker_id, "suite_action", {
        "action": "read_file", "suite_path": suite_path, "path": path,
    }, timeout=40)
    encoded = result.get("content_base64") or ""
    try:
        content = base64.b64decode(encoded, validate=True)
    except ValueError as exc:
        raise HTTPException(502, "worker returned invalid file data") from exc
    disposition = "inline" if inline else "attachment"
    filename = re.sub(r"[^A-Za-z0-9._-]", "_", result.get("filename") or "download")
    return Response(content=content, media_type=result.get("content_type") or "application/octet-stream",
                    headers={"Content-Disposition": f'{disposition}; filename="{filename}"'})


@router.post("/commands")
def create_command(
    body: CommandCreate,
    _admin: CurrentUser = Depends(require_role("admin")),
):
    if service().repository.get_worker(body.worker_id) is None:
        raise HTTPException(404, "worker not found")
    return {"success": True, "command": service().repository.create_command(body.model_dump())}


@router.get("/jobs/{job_id}/timeline")
def list_job_timeline(
    job_id: str,
    request: Request,
    after: int = Query(default=0, ge=0),
    limit: int = Query(default=500, ge=1, le=2000),
):
    """Correlated state and command timeline for Cluster Jobs."""
    job = service().repository.get_job(job_id)
    if not job:
        raise HTTPException(404, "job not found")
    require_resource_owner(
        request,
        job.get("owner_id"),
        not_found_detail="job not found",
    )
    return {
        "success": True,
        "trace_id": job.get("trace_id", ""),
        "events": service().repository.list_timeline(
            job_id=job_id, after=after, limit=limit
        ),
    }


def _mount_subrouters() -> None:
    """Mount split routers after this module's shared dependencies exist."""
    global device_action
    from .artifacts_api import retention_router
    from .artifacts_api import router as artifacts_router
    from .commands_api import router as commands_router
    from .deployment.api import router as deployment_router
    from .device_operations.api import device_action as device_action
    from .device_operations.api import router as device_actions_router
    from .devices_api import router as devices_router
    from .jobs.api import router as jobs_router
    from .transfers.api import router as transfers_router
    from .worker_settings_api import router as worker_settings_router

    router.include_router(deployment_router)
    router.include_router(devices_router)
    router.include_router(device_actions_router)
    router.include_router(commands_router)
    router.include_router(transfers_router)
    router.include_router(jobs_router)
    router.include_router(artifacts_router)
    router.include_router(worker_settings_router)
    router.include_router(retention_router)


_mount_subrouters()
