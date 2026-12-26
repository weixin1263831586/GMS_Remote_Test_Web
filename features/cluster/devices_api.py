"""Cluster device inventory routes and presentation annotations."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Query, Request

from features.auth import (
    CurrentUser,
    ensure_agent_worker_allowed,
    require_authenticated_user_when_auth_required,
)
from foundation.web.error_model import ApiError

from .api import service


router = APIRouter()
logger = logging.getLogger(__name__)


def _agent_acl_parts(record: dict | None, kind: str) -> tuple[str, set[str]]:
    """Return (raw ACL string, normalized value set) for allowed_{kind}."""

    allowed = str((record or {}).get(f"allowed_{kind}") or "").strip()
    if not allowed:
        allowed = "*"
    return allowed, {
        part.strip() for part in allowed.split(",") if part.strip()
    }


def _annotate_adb_proxy_source(devices: list[dict]) -> list[dict]:
    """Stamp ADB Proxy devices with their source worker name/address."""
    from features.devices import get_adb_proxy_service

    source_by_serial: dict[str, str] = {}
    adb_proxy_service = get_adb_proxy_service()
    assignments = list(adb_proxy_service.assignments().values())
    for assignment in assignments:
        target = str(assignment.get("target_worker_id") or "")
        for serial in assignment.get("devices") or []:
            serial = str(serial or "").strip()
            if serial:
                source_by_serial[serial] = target
    if not source_by_serial:
        return devices
    for device in devices:
        if str(device.get("transport") or "") != "adb_proxy":
            continue
        serial = str(device.get("serial") or "")
        target_worker = source_by_serial.get(serial)
        if not target_worker:
            continue
        for assignment in assignments:
            if (
                serial in (assignment.get("devices") or [])
                and str(assignment.get("target_worker_id") or "") == target_worker
            ):
                properties = device.get("properties") or {}
                properties.setdefault(
                    "adb_proxy_source_worker_id",
                    str(assignment.get("source_worker_id") or ""),
                )
                properties.setdefault(
                    "adb_proxy_source_name",
                    str(assignment.get("source_name") or ""),
                )
                properties.setdefault(
                    "adb_proxy_source_address",
                    str(assignment.get("source_address") or ""),
                )
                device["properties"] = properties
                break
    return devices


@router.get("/devices")
def list_devices(
    request: Request,
    worker_id: str = Query(default=""),
    _user: CurrentUser | None = Depends(
        require_authenticated_user_when_auth_required
    ),
):
    svc = service()
    user = _user
    # Agent Token 读取设备清单受 devices.read scope 和 Worker/设备
    # ACL 双重约束；人类会话保持原有行为不变。
    if (
        user is not None
        and getattr(request.state, "auth_method", None) == "agent_token"
    ):
        if not user.has_permission("devices.read"):
            raise ApiError.forbidden(
                "Agent token scope 'devices.read' required",
                details={
                    "message": "Agent token scope 'devices.read' required",
                    "scope_required": "devices.read",
                },
                next_actions=({"action": "Mint an agent token with devices.read scope"},),
            )
        if worker_id:
            ensure_agent_worker_allowed(request, worker_id)
    if not svc.effective_enabled:
        if worker_id and worker_id != svc.config.local_worker_id:
            raise ApiError.conflict(
                "cluster mode is disabled",
                next_actions=({"action": "Enable cluster mode or select the local Worker"},),
            )
        worker_id = svc.config.local_worker_id
    devices = svc.repository.list_devices(worker_id)
    if (
        user is not None
        and getattr(request.state, "auth_method", None) == "agent_token"
    ):
        record = getattr(request.state, "agent_token_record", None)
        workers_raw, workers_set = _agent_acl_parts(record, "workers")
        devices_raw, devices_set = _agent_acl_parts(record, "devices")
        if workers_raw != "*" or devices_raw != "*":
            devices = [
                item
                for item in devices
                if (workers_raw == "*"
                    or str(item.get("worker_id") or "") in workers_set)
                and (devices_raw == "*"
                     or str(item.get("serial") or "") in devices_set)
            ]
    worker_statuses = {
        str(worker.get("id") or ""): str(worker.get("status") or "offline")
        for worker in svc.list_workers()
    }
    for device in devices:
        # A heartbeat inventory can outlive its Worker. Do not advertise a
        # previously available device as usable after that host goes offline.
        if worker_statuses.get(str(device.get("worker_id") or "")) == "offline":
            device["state"] = "offline"
    try:
        from features.users import resolve_client_display_id

        for device in devices:
            claim_owner_id = str(device.get("claim_owner_id") or "").strip()
            claim_username = str(device.get("claim_username") or "").strip()
            if claim_owner_id or claim_username:
                # A username is display metadata, never an owner ACL.
                is_self = bool(_user and claim_owner_id
                               and _user.resource_owner_id == claim_owner_id)
                may_show_owner = _user is None or _user.role == "admin" or is_self
                device["claimed_by"] = (
                    resolve_client_display_id(claim_owner_id)
                    if may_show_owner and claim_owner_id
                    else "occupied"
                )
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        logger.warning(
            "failed to annotate device claim owners for %s: %s",
            worker_id or "all workers",
            exc,
        )
    for device in devices:
        device.pop("claim_owner_id", None)
        device.pop("claim_username", None)
    try:
        from features.devices import annotate_cluster_usbip_devices

        devices = annotate_cluster_usbip_devices(devices, worker_id)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        logger.warning(
            "failed to annotate USB/IP inventory for %s: %s",
            worker_id or "all workers",
            exc,
        )
    try:
        _annotate_adb_proxy_source(devices)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        logger.warning(
            "failed to annotate ADB Proxy source for %s: %s",
            worker_id or "all workers",
            exc,
        )
    return {"success": True, "devices": devices}


@router.post("/workers/{worker_id}/refresh")
async def refresh_worker_inventory(
    worker_id: str,
    request: Request,
    inventory: str = Query(
        default="devices",
        pattern="^(devices|suites|devices,suites|suites,devices)$",
    ),
    _user: CurrentUser | None = Depends(
        require_authenticated_user_when_auth_required
    ),
):
    """Trigger a real Worker-side inventory refresh (not a cached read).

    Sends ``refresh_devices`` / ``refresh_suites`` commands to the Worker
    Agent so it re-runs ``adb devices`` / suite scanning immediately, then
    applies the returned snapshot to the Controller repository. This closes
    the gap where "刚插入设备/刚回 adb/刚解压 suite"后点刷新仍看到旧值，
    必须等下一个 heartbeat。
    """
    import asyncio

    from .api import _local_execute, _require_cluster_enabled, _run_worker_command
    from .device_operations.api import _require_machine_reservation

    svc = service()
    machine_reservation = None
    if _user is not None and _user.role == "agent_service":
        if not _user.has_permission("devices.read"):
            raise ApiError.forbidden(
                "Agent token lacks devices.read scope",
                details={
                    "message": "Agent token scope 'devices.read' required",
                    "scope_required": "devices.read",
                },
                next_actions=({"action": "Request an agent token with devices.read scope"},),
            )
        auth_method = getattr(request.state, "auth_method", None)
        if auth_method == "agent_token":
            ensure_agent_worker_allowed(request, worker_id)
        elif auth_method == "machine_authority":
            machine_reservation = _require_machine_reservation(
                request, worker_id, []
            )
    _require_cluster_enabled(remote=worker_id != svc.config.local_worker_id)
    if svc.repository.get_worker(worker_id) is None:
        # 与 _run_worker_command 的语义一致：本地 Worker 由
        # LocalWorkerBridge 在服务启动约 1s 后才注册，冷启动窗口内
        # 直接 404 会让"点刷新"在刚开机的页面上必然失败。有界等待
        # 注册完成后再判定 404。
        for _ in range(60):
            await asyncio.sleep(0.1)
            if svc.repository.get_worker(worker_id) is not None:
                break
        else:
            raise ApiError.not_found(
                "worker not found",
                next_actions=({"action": "Verify the Worker ID and wait for registration"},),
            )

    requested = {item.strip() for item in inventory.split(",") if item.strip()}
    result: dict = {}
    if "devices" in requested:
        try:
            result.update(await _run_worker_command(
                worker_id, "refresh_devices", {}, timeout=15))
        except ApiError as exc:
            if exc.code == "DEPENDENCY_TIMEOUT":
                raise ApiError.dependency_timeout(
                    "worker did not answer the refresh in time") from exc
            raise
        devices = result.get("devices")
        if isinstance(devices, list):
            svc.repository.refresh_worker_devices(worker_id, devices)
    if "suites" in requested:
        if worker_id == svc.config.local_worker_id:
            suites = await asyncio.to_thread(
                _local_execute, "refresh_suites", {})
        else:
            suites = await _run_worker_command(
                worker_id, "refresh_suites", {}, timeout=30)
        if isinstance(suites, dict) and isinstance(suites.get("suites"), list):
            svc.repository.replace_worker_suites(worker_id, suites["suites"])

    devices_list = svc.repository.list_devices(worker_id)
    # 数据库保留 offline 历史记录（供离线计数/回溯），但刷新响应面向
    # "当前可用设备"：不过滤会让手动刷新闪现一批早已不存在的历史设备。
    devices_list = [
        device for device in devices_list
        if str(device.get("state") or "") not in {"offline", "unknown"}
    ]
    auth_method = getattr(request.state, "auth_method", None)
    if auth_method == "agent_token":
        allowed_raw, allowed_devices = _agent_acl_parts(
            getattr(request.state, "agent_token_record", None), "devices"
        )
        if allowed_raw != "*":
            devices_list = [
                device for device in devices_list
                if str(device.get("serial") or "") in allowed_devices
            ]
    elif machine_reservation is not None:
        reserved = {
            str(item.get("id") or "")
            for item in machine_reservation.get("devices") or []
        }
        devices_list = [
            device for device in devices_list
            if str(device.get("id") or "") in reserved
        ]
    for device in devices_list:
        device.pop("claim_owner_id", None)
        device.pop("claim_username", None)
    return {"success": True, "devices": devices_list,
            "refreshed": sorted(requested)}
