"""Elevated host-level ADB tunnel controls."""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from features.auth import (
    ensure_agent_device_allowed,
    ensure_agent_worker_allowed,
    require_elevated_admin,
    require_permission_when_auth_required,
)
from foundation.cluster_port import authenticate_worker
from foundation.error_model import ApiError, record_internal_error
from foundation.responses import error_response

from ..models import (
    ADBForwardStartRequest,
    ADBForwardStopRequest,
    ADBProxyPairCodeRequest,
)
from .forwarding import adb_forward_manager
from .proxy_security import pair_code_for_worker, validate_pair_grant
from .proxy_service import adb_proxy_service


logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/api/adb-forward/status")
async def adb_forward_status(_admin=Depends(require_permission_when_auth_required("devices.lease"))):
    return JSONResponse(content=adb_proxy_service.status())


@router.get("/api/adb-forward/logs")
async def adb_proxy_logs(
    worker_id: str = Query(min_length=1, max_length=128),
    _admin=Depends(require_permission_when_auth_required("devices.lease")),
):
    return JSONResponse(content=await adb_proxy_service.logs(worker_id))


@router.post("/api/adb-forward/start")
async def start_adb_forward(
    request: Request,
    req: ADBForwardStartRequest | None = Body(default=None),
    _admin=Depends(require_permission_when_auth_required("devices.lease")),
):
    try:
        if req and req.source_worker_id and req.target_worker_id:
            ensure_agent_worker_allowed(request, req.source_worker_id)
            ensure_agent_worker_allowed(request, req.target_worker_id)
            for serial in req.devices:
                ensure_agent_device_allowed(request, serial)
            result = await adb_proxy_service.connect(
                req.source_worker_id,
                req.target_worker_id,
                req.devices,
            )
            return JSONResponse(content=result)

        # DEPRECATED: former controller-only SSH tunnel API, kept only for old
        # clients. The web UI exclusively uses the worker-aware adbproxy-rs
        # flow above (firmware-burn-adb-proxy.js), and no agent/frontend
        # consumer passes a bare device_host here. The branch is already
        # fenced by require_elevated_admin, which subsumes the usbip
        # per-client host-access check (enforce_usbip_host_access is a no-op
        # for elevated sessions). Do not add new callers; remove with the
        # legacy client retirement.
        require_elevated_admin(request)
        config = adb_forward_manager.config_manager.load_config()
        device_host = str(
            (req.device_host if req else "")
            or config.get("device_host")
            or config.get("local_server")
            or ""
        ).strip()
        result = await asyncio.to_thread(adb_forward_manager.start_forward, device_host)
        if result.get("success"):
            return JSONResponse(content=result)
        return error_response(
            result.get("error", "ADB转发启动失败"), status_code=502
        )
    except (HTTPException, ApiError):
        raise
    except RuntimeError as exc:
        # adb-proxy/adb-hub 流程失败（如 5037 端口 ADB 协议初始化失败）
        # 属设备/远端环境失败，映射 502；500 保留给编程错误。
        logger.error("ADB proxy operation failed: %s", exc)
        return error_response(f"{exc!s}. 请检查配置和参数是否正确。", status_code=502)
    except Exception:
        message = record_internal_error(logger, "启动 ADB 转发", "Error starting ADB forward")
        return error_response(f"{message} 请检查配置和参数是否正确。", status_code=500)


@router.post("/api/adb-forward/stop")
async def stop_adb_forward(
    request: Request,
    req: ADBForwardStopRequest | None = Body(default=None),
    _admin=Depends(require_permission_when_auth_required("devices.lease")),
):
    try:
        if req and req.source_worker_id and req.target_worker_id:
            ensure_agent_worker_allowed(request, req.source_worker_id)
            ensure_agent_worker_allowed(request, req.target_worker_id)
            result = await adb_proxy_service.disconnect(
                req.source_worker_id,
                req.target_worker_id,
            )
            return JSONResponse(content=result)
        require_elevated_admin(request)
        result = await asyncio.to_thread(adb_forward_manager.stop_forward)
        if result.get("success"):
            return JSONResponse(content=result)
        return error_response(
            result.get("error", "ADB转发停止失败"), status_code=502
        )
    except (HTTPException, ApiError):
        raise
    except RuntimeError as exc:
        # 与 start 一致：adb-proxy 流程失败映射 502。
        logger.error("ADB proxy stop failed: %s", exc)
        return error_response(f"{exc!s}. 请检查配置和参数是否正确。", status_code=502)
    except Exception:
        message = record_internal_error(logger, "停止 ADB 转发", "Error stopping ADB forward")
        return error_response(f"{message} 请检查配置和参数是否正确。", status_code=500)


@router.post("/api/cluster/workers/{worker_id}/adb-proxy/pair-code")
async def worker_adb_proxy_pair_code(
    worker_id: str,
    body: ADBProxyPairCodeRequest,
    authorization: str | None = Header(default=None),
    worker_session: str = Header(default="", alias="X-GMS-Worker-Session"),
    worker_generation: int = Header(default=0, alias="X-GMS-Worker-Generation"),
):
    """Return a pair code only to the target Worker holding a short-lived grant."""
    authenticate_worker(worker_id, authorization)
    from foundation.cluster_port import require_worker_session

    require_worker_session(worker_id, worker_session, worker_generation)
    from foundation.cluster_port import get_cluster_service

    local_worker_id = get_cluster_service().config.local_worker_id
    try:
        validate_pair_grant(
            body.access_token,
            body.source_worker_id,
            worker_id,
            local_worker_id,
        )
        pair_code = pair_code_for_worker(
            body.source_worker_id,
            local_worker_id,
            body.access_token,
        )
    except (RuntimeError, ValueError) as exc:
        raise ApiError.forbidden(str(exc)) from exc
    # Use an already-redacted response key so middleware cannot persist the
    # short-lived infrastructure credential in an audit response body.
    return JSONResponse(
        content={"success": True, "access_token": pair_code},
        headers={"Cache-Control": "no-store"},
    )
