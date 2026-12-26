from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request

from features.auth import (
    CurrentUser,
    require_authenticated_user_when_auth_required,
    require_elevated_admin_when_auth_required,
    require_role_when_auth_required,
)
from foundation.web.error_model import ApiError, record_internal_error

from .api import _run_worker_command, service


logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/workers/{worker_id}/config")
async def get_worker_config(
    worker_id: str,
    _admin: CurrentUser | None = Depends(require_role_when_auth_required("admin")),
):
    """Return the configurable parameters of a Worker."""
    worker = service().repository.get_worker(worker_id)
    if worker is None:
        raise ApiError.not_found("worker not found")
    if worker_id == service().config.local_worker_id and not service().has_command_agent(worker_id):
        raise ApiError.dependency_unavailable("local Worker Agent is offline")
    result = await _run_worker_command(worker_id, "get_config", {}, timeout=15)
    return {"success": True, "config": result}


@router.post("/workers/{worker_id}/config")
async def update_worker_config(
    worker_id: str,
    body: dict,
    _admin: CurrentUser | None = Depends(require_role_when_auth_required("admin")),
):
    """Update configurable Worker parameters and restart the agent to apply."""
    worker = service().repository.get_worker(worker_id)
    if worker is None:
        raise ApiError.not_found("worker not found")
    if worker.get("status") not in {"online", "busy"}:
        raise ApiError.conflict(
            "worker is not online",
            next_actions=({"action": "Wait for the Worker Agent to reconnect before editing config"},),
        )
    if int(worker.get("running_jobs") or 0) > 0:
        raise ApiError.conflict(
            "Worker configuration cannot change while tests are running",
            next_actions=({"action": "Stop or wait for active Worker tests to finish before changing max_jobs"},),
        )
    max_jobs = body.get("max_jobs")
    if max_jobs is not None:
        if isinstance(max_jobs, bool):
            raise ApiError.malformed_request("max_jobs must be an integer")
        try:
            max_jobs = int(max_jobs)
        except (TypeError, ValueError):
            raise ApiError.malformed_request("max_jobs must be an integer") from None
        if not 1 <= max_jobs <= 32:
            raise ApiError.malformed_request("max_jobs must be between 1 and 32") from None
        body["max_jobs"] = max_jobs
    if worker_id == service().config.local_worker_id and not service().has_command_agent(worker_id):
        raise ApiError.dependency_unavailable("local Worker Agent is offline")
    result = await _run_worker_command(worker_id, "update_config", body, timeout=15)
    return {"success": True, **result}


async def _manage_worker_vnc(worker_id: str, request: Request, *, force_restart: bool) -> dict:
    worker = service().repository.get_worker(worker_id)
    if worker is None:
        raise ApiError.not_found("worker not found")
    if worker.get("status") not in {"online", "busy"}:
        raise ApiError.conflict("worker is not online")
    is_local = worker_id == service().config.local_worker_id
    if is_local:
        require_elevated_admin_when_auth_required(request)
    if not is_local and not force_restart and not (worker.get("capabilities") or {}).get("vnc_ensure_v2"):
        raise ApiError.conflict("请先更新 Worker Agent，以支持 VNC 自动恢复")
    command = "restart_vnc" if force_restart else "ensure_vnc"
    try:
        result = await _run_worker_command(worker_id, command, {}, timeout=65)
    except (HTTPException, ApiError):
        raise
    except Exception as exc:
        message = record_internal_error(logger, "启动或恢复 VNC", "Worker VNC command failed")
        raise ApiError.upstream_failure(message, service="worker_vnc") from exc
    ready = bool(result.get("rfb_ok") and result.get("websockify_listening"))
    if not ready and not force_restart:
        message = str(result.get("error") or "Worker VNC 服务未就绪")
        if message == "VNC operation already in progress":
            raise ApiError.conflict(message)
        raise ApiError.upstream_failure(message, service="worker_vnc")
    return {"success": ready, "result": result}


@router.post("/workers/{worker_id}/ensure-vnc")
async def ensure_worker_vnc(
    worker_id: str,
    request: Request,
    _admin: CurrentUser | None = Depends(require_role_when_auth_required("admin")),
):
    """Ensure Worker VNC is healthy without restarting healthy services."""
    return await _manage_worker_vnc(worker_id, request, force_restart=False)


@router.post("/workers/{worker_id}/restart-vnc")
async def restart_worker_vnc(
    worker_id: str,
    request: Request,
    _admin: CurrentUser | None = Depends(require_role_when_auth_required("admin")),
):
    """Restart x11vnc/websockify on a worker to recover from zombie VNC processes."""
    return await _manage_worker_vnc(worker_id, request, force_restart=True)


@router.get("/workers/{worker_id}/vpn-status")
async def check_worker_vpn(
    worker_id: str,
    _user: CurrentUser | None = Depends(
        require_authenticated_user_when_auth_required
    ),
):
    """Check whether a VPN connection is active on the worker host.

    只读状态查询，登录用户即可访问，与本机 /api/vpn/status 权限一致；
    连接/断开等敏感操作仍由 vpn-connect 等接口的 admin 依赖把关。
    """
    worker = service().repository.get_worker(worker_id)
    if worker is None:
        raise ApiError.not_found("worker not found")
    if worker.get("status") not in {"online", "busy"}:
        return {"connected": None}
    try:
        result = await _run_worker_command(worker_id, "check_vpn", {}, timeout=10)
        return {"connected": result.get("connected")}
    except (HTTPException, ApiError):
        return {"connected": None}


@router.get("/workers/{worker_id}/vpn-connections")
async def list_worker_vpn_connections(
    worker_id: str,
    _admin: CurrentUser | None = Depends(require_role_when_auth_required("admin")),
):
    """List VPN connections preconfigured in the worker host's NetworkManager."""
    worker = service().repository.get_worker(worker_id)
    if worker is None:
        raise ApiError.not_found("worker not found")
    if worker.get("status") not in {"online", "busy"}:
        return {"success": False, "connections": [], "error": "worker is not online"}
    try:
        result = await _run_worker_command(
            worker_id, "list_vpn_connections", {}, timeout=10,
        )
    except ApiError as exc:
        return {"success": False, "connections": [], "error": exc.message}
    except HTTPException as exc:
        return {"success": False, "connections": [], "error": str(exc.detail)}
    return {"success": True, "connections": result.get("connections") or []}


@router.post("/workers/{worker_id}/vpn-connect")
async def connect_worker_vpn(
    worker_id: str,
    payload: dict,
    _admin: CurrentUser | None = Depends(require_role_when_auth_required("admin")),
):
    """Activate a preconfigured VPN connection on the worker host."""
    vpn_name = str(payload.get("vpn_name") or "").strip()
    if not vpn_name:
        raise ApiError.malformed_request("vpn_name is required")
    worker = service().repository.get_worker(worker_id)
    if worker is None:
        raise ApiError.not_found("worker not found")
    if worker.get("status") not in {"online", "busy"}:
        raise ApiError.conflict(
            "worker is not online",
            next_actions=({"action": "Verify the Worker is online before connecting VPN"},),
        )
    try:
        result = await _run_worker_command(
            worker_id, "connect_vpn", {"vpn_name": vpn_name}, timeout=70,
        )
    except (HTTPException, ApiError):
        raise
    return {
        "success": True,
        "connected": bool(result.get("connected")),
        "message": f"VPN 已在 {worker_id} 连接: {vpn_name}",
    }
