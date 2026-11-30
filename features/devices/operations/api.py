from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from features.auth import (
    CurrentUser,
    require_authenticated_user,
    require_elevated_admin,
)
from foundation.cluster_port import get_cluster_service
from foundation.device_action_spec import WAKE_SCREEN_SHELL_COMMAND, wake_screen_result
from foundation.error_model import ApiError, record_internal_error
from foundation.errors import handle_api_errors
from foundation.responses import ApiResponse, error_response
from foundation.security import quote_device_shell_arg, sanitize_device_ids
from foundation.security_audit import security_audit_logger

from .. import reconnect, runtime
from ..locks import device_lock_manager
from ..management_api import (
    known_usbip_device_ids,
)
from ..management_api import (
    router as management_router,
)
from ..manager import device_manager
from ..models import DeviceActionRequest, DeviceLockRequest, DeviceShellRequest, WifiConnectRequest
from ..screens_api import router as screens_router
from ..support import (
    AsyncSSHConnection,
    broadcast_device_lock_update,
    device_claim_conflict_response,
    device_fencing_owner_id,
    device_mutation_guard,
)
from ..usbip.manager import wait_for_adb_serial_ready


logger = logging.getLogger(__name__)
router = APIRouter()
router.include_router(management_router)


def force_release_device_lock(device_id: str) -> tuple[bool, str | None]:
    worker_id = device_lock_manager.local_worker_id
    serial = device_id.removeprefix(f"{worker_id}:")
    key = f"{worker_id}:{serial}"
    claim = device_lock_manager.registry.active_claim(key)
    if claim and claim.get("source_type") == "cluster-device-action":
        try:
            cluster = get_cluster_service()
        except RuntimeError:
            return False, "回放服务暂不可用，请恢复服务后再释放"
        if cluster.config.local_worker_id != worker_id:
            return False, "本机 Worker 配置已变化，请刷新后重试"
        return cluster.repository.force_release_local_aoa_operation(key, worker_id)
    return device_lock_manager.force_unlock_device(serial)


@router.get("/api/devices/user-locked")
async def list_user_locks(request: Request):
    """List all user-locked devices."""
    current_user = require_authenticated_user(request)
    locks = device_lock_manager.get_all_locks()
    if current_user.role != "admin":
        # 锁记录按 resource owner（fencing 身份）存储（ADR 0010）：agent
        # 令牌发起的操作登记在其所属账号名下，过滤也必须按 resource
        # owner 对齐，否则 agent 主体永远看不到自己触发的锁。
        owner_id = device_fencing_owner_id(request)
        locks = {
            key: value
            for key, value in locks.items()
            if value.get("client_id") == owner_id
        }
    return JSONResponse(
        content={"success": True, "data": locks}
    )


@router.post("/api/devices/force-release")
async def force_release_device_locks(
    req: DeviceLockRequest,
    request: Request,
    admin: CurrentUser = Depends(require_elevated_admin),
):
    """Force release platform device occupation locks."""
    device_ids = []
    if req.device_id:
        device_ids.append(req.device_id)
    if req.devices:
        device_ids.extend(req.devices)
    device_ids = list(dict.fromkeys(
        str(device_id or "").strip()
        for device_id in device_ids
        if str(device_id or "").strip()
    ))

    if not device_ids:
        return JSONResponse(
            content={"success": False, "error": "No devices selected"},
            status_code=400,
        )

    results = []
    for device_id in device_ids:
        success, message = force_release_device_lock(device_id)
        results.append(
            {
                "device_id": device_id,
                "success": success,
                "message": message,
            }
        )

    await broadcast_device_lock_update(device_ids)
    security_audit_logger.log_event({
        "action_type": "api",
        "source": "web",
        "operation": "force_release_device_claim",
        "method": request.method,
        "path": request.url.path,
        "status_code": 200 if all(item["success"] for item in results) else 409,
        "client_id": admin.id,
        "username": admin.username,
        "devices": device_ids,
        "results": results,
    })
    if not all(item["success"] for item in results):
        envelope = ApiError.conflict("；".join(
            str(item["message"] or "释放失败") for item in results if not item["success"]
        )).envelope()
        return JSONResponse(content={**envelope, "results": results}, status_code=409)
    return JSONResponse(
        content={
            "success": all(item["success"] for item in results),
            "results": results,
        }
    )


@router.post("/api/devices/reboot")
@handle_api_errors
@device_mutation_guard("reboot")
async def reboot_devices(req: DeviceActionRequest, request: Request):
    """Reboot devices."""
    devices = sanitize_device_ids(req.devices)
    if not devices:
        return error_response("No valid device serials", status_code=400)
    # 内层 conflict 复查必须与外层 @device_mutation_guard 同一 fencing
    # 身份（resource_owner_id，ADR 0010）；再取一次 actor id 会让
    # agent/machine principal 与自己 owner 的 claim 冲突（409 自己）。
    conflict = device_claim_conflict_response(
        devices, device_fencing_owner_id(request), allow_owner=True
    )
    if conflict:
        return conflict
    usbip_device_ids = known_usbip_device_ids()
    usbip_reconnect_hosts: dict[str, list[str]] = {}
    runtime_sources = (runtime.config_manager.get_runtime_config() or {}).get(
        "usbip_devices_source"
    ) or {}
    with runtime.global_state.usbip_devices_source_lock:
        memory_sources = dict(runtime.global_state.usbip_devices_source)

    async def reboot_single_device(device_id: str) -> dict:
        wait_for_online = device_id not in usbip_device_ids
        if not wait_for_online:
            source_info = memory_sources.get(device_id) or (
                runtime_sources.get(device_id) if isinstance(runtime_sources, dict) else {}
            ) or {}
            device_host = str(source_info.get("source") or "").strip()
            if device_host:
                usbip_reconnect_hosts.setdefault(device_host, []).append(device_id)
        result = await asyncio.to_thread(
            device_manager.reboot_device,
            device_id,
            None,
            wait_for_online,
        )
        result["device"] = device_id
        result["usbip_reconnect_expected"] = not wait_for_online
        return result

    results = await asyncio.gather(
        *[reboot_single_device(d) for d in devices]
    )
    if usbip_reconnect_hosts:
        for device_host, device_ids in usbip_reconnect_hosts.items():
            reconnect.schedule_usbip_reconnect(
                device_host,
                reason="USB/IP device reboot requested",
                expected_devices=device_ids,
            )
    return ApiResponse.device_results(results, "Device reboot")


@router.post("/api/devices/factory-reset")
@handle_api_errors
@device_mutation_guard("factory_reset")
async def factory_reset_devices(req: DeviceActionRequest, request: Request):
    """Factory-reset devices via fastboot erase userdata (irreversible)."""
    devices = sanitize_device_ids(req.devices)
    if not devices:
        return error_response("No valid device serials", status_code=400)
    # fencing 身份与 reboot 同标准（ADR 0010 resource_owner_id）。
    conflict = device_claim_conflict_response(
        devices, device_fencing_owner_id(request), allow_owner=True
    )
    if conflict:
        return conflict
    results = await asyncio.gather(*[
        asyncio.to_thread(device_manager.factory_reset_device, d) for d in devices
    ])
    return ApiResponse.device_results(results, "Device factory reset")


@router.post("/api/devices/wake-screen")
@handle_api_errors
@device_mutation_guard("wake_screen")
async def wake_screen_devices(req: DeviceActionRequest, request: Request):
    """Wake selected screens and request normal keyguard dismissal."""
    devices = sanitize_device_ids(req.devices)
    if not devices:
        return error_response("No valid device serials", status_code=400)
    conflict = device_claim_conflict_response(
        devices, device_fencing_owner_id(request), allow_owner=True
    )
    if conflict:
        return conflict

    async with AsyncSSHConnection() as ssh:
        def wake_one(device_id: str) -> dict:
            try:
                result = runtime.ssh_manager.execute_command(
                    ssh, f"adb -s {device_id} shell {quote_device_shell_arg(WAKE_SCREEN_SHELL_COMMAND)}", timeout=25,
                )
                return wake_screen_result(device_id, result.ok, (result.stdout or result.stderr or "").strip())
            except Exception:
                message = record_internal_error(logger, "Device screen wake failed", "ADB wake command failed")
                return wake_screen_result(device_id, False, message)

        results = []
        for device_id in devices:
            results.append(await asyncio.to_thread(wake_one, device_id))
        return ApiResponse.device_results(results, "Device screen wake")


@router.post("/api/devices/remount")
@handle_api_errors
@device_mutation_guard("remount")
async def remount_devices(req: DeviceActionRequest, request: Request):
    """Remount devices."""
    # fencing 用 resource_owner_id（ADR 0010）；client_id 仅用于运行时
    # WebSocket 日志路由（actor 身份），两个身份不许混用。
    fencing_owner_id = device_fencing_owner_id(request)
    client_id = require_authenticated_user(request).id
    devices = sanitize_device_ids(req.devices)
    if not devices:
        return error_response("No valid device serials", status_code=400)
    conflict = device_claim_conflict_response(devices, fencing_owner_id, allow_owner=True)
    if conflict:
        return conflict

    # Acquire and release SSH connections off the event loop (ADR 0004).
    async with AsyncSSHConnection() as ssh:
        async def remount_single_device(device_id: str) -> dict:
            await runtime.safe_websocket_send(
                client_id,
                {
                    "type": "log_update",
                    "log": f"[{device_id}] adb root && adb remount",
                    "log_type": "info",
                },
            )

            # remount_device does blocking SSH — run it off the event loop. The
            # surrounding for-loop is serial, so the shared ssh connection is
            # never used by two threads at once.
            result = await asyncio.to_thread(device_manager.remount_device, device_id, ssh)
            await runtime.safe_websocket_send(
                client_id,
                {
                    "type": "log_update",
                    "log": f"[{device_id}] remount: {(result.get('output') or '').strip()}",
                    "log_type": "info" if result.get("success") else "error",
                },
            )
            result["device"] = device_id
            return result

        # Serial execution (was a false-concurrency gather) — frees the loop
        # between devices and keeps the shared ssh connection single-threaded.
        results = []
        for device_id in devices:
            results.append(await remount_single_device(device_id))
        return ApiResponse.device_results(results, "Device Remount")


@router.post("/api/devices/wifi")
@device_mutation_guard("wifi")
async def connect_wifi(req: WifiConnectRequest, request: Request):
    """Connect to WiFi."""
    try:
        devices = sanitize_device_ids(req.devices)
        if not devices:
            return error_response("No valid device serials", status_code=400)
        conflict = device_claim_conflict_response(
            devices, device_fencing_owner_id(request), allow_owner=True
        )
        if conflict:
            return conflict
        config = runtime.config_manager.load_config()
        wifi_defaults = runtime.config_manager.get_wifi_defaults(config)
        ssid = req.ssid or wifi_defaults["ssid"]
        password = req.password or wifi_defaults["password"]
        # adb 会把 shell 后的参数拼成一行交设备端 shell 二次解析，WiFi 参数
        # 必须按设备端语法转义（foundation/security.py::quote_device_shell_arg）。
        ssid_q = quote_device_shell_arg(ssid)
        password_q = quote_device_shell_arg(password)
        async with runtime.ssh_manager.async_optional_connection(config) as ssh:
            if not ssh:
                return ApiError.upstream_failure(
                    "SSH connection failed", service="ssh"
                ).to_response()

            def _connect_one(device_id: str) -> dict:
                enable_cmd = f"adb -s {device_id} shell cmd wifi set-wifi-enabled enabled"
                connect_cmd = (
                    f"adb -s {device_id} shell cmd wifi connect-network {ssid_q} wpa2 {password_q}"
                )
                full_cmd = f"{enable_cmd} && sleep 2 && {connect_cmd}"
                _result = runtime.ssh_manager.execute_command(ssh, full_cmd)
                return {"device": device_id, "success": _result.ok}

            # Serial to_thread — frees the loop between devices and keeps the
            # shared ssh connection single-threaded (paramiko is not thread-safe).
            results = []
            for device_id in devices:
                results.append(await asyncio.to_thread(_connect_one, device_id))

            success_count = sum(1 for r in results if r.get("success", False))
            return JSONResponse(
                content={
                    "success": True,
                    "results": results,
                    "summary": {
                        "total": len(results),
                        "success": success_count,
                        "failed": len(results) - success_count,
                    },
                }
            )
    except ApiError as exc:
        return exc.to_response()
    except Exception:
        message = record_internal_error(logger, "连接设备 WiFi", "Error connecting WiFi")
        return error_response(f"{message} Please check configuration and parameters.", status_code=500)


@router.post("/api/devices/shell")
async def open_device_shell(req: DeviceShellRequest, request: Request):
    """Open device ADB Shell - prepare device connection for terminal page."""
    try:
        require_authenticated_user(request)
        conflict = device_claim_conflict_response(
            [req.serial_no],
            device_fencing_owner_id(request),
            allow_owner=True,
        )
        if conflict:
            return conflict
        config = runtime.config_manager.load_config()
        async with runtime.ssh_manager.async_optional_connection(config) as ssh:
            if not ssh:
                return ApiError.upstream_failure(
                    "SSH connection failed", service="ssh"
                ).to_response()

            ready_result = await asyncio.to_thread(
                wait_for_adb_serial_ready, ssh, req.serial_no, 30
            )

            if ready_result.get("ready"):
                return JSONResponse(
                    content={
                        "success": True,
                        "message": f"Device {req.serial_no} is ready",
                        "serial_no": req.serial_no,
                    }
                )
            else:
                detail = (
                    ready_result.get("state")
                    or ready_result.get("devices")
                    or "No response"
                )
                logger.warning(
                    f"[Device Shell] Device {req.serial_no} not ready: {detail}"
                )
                return JSONResponse(
                    content={
                        "success": False,
                        "message": f"Device {req.serial_no} is not online or unresponsive: {detail}",
                    },
                    status_code=400,
                )
    except ApiError as exc:
        return exc.to_response()
    except Exception:
        message = record_internal_error(logger, "打开设备 shell", "Error opening device shell")
        return JSONResponse(
            content={"success": False, "message": message},
            status_code=500,
        )


router.include_router(screens_router)
