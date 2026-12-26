from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from features.auth import (
    CurrentUser,
    require_authenticated_user,
    require_elevated_admin,
    require_elevated_admin_when_auth_required,
    require_human_principal_when_auth_required,
    require_permission_when_auth_required,
)
from foundation.devices.action_spec import (
    WAKE_SCREEN_SHELL_COMMAND,
    WIFI_ENABLE_SHELL_COMMAND,
    wake_screen_result,
    wifi_connect_shell_command,
)
from foundation.devices.claim_policy import (
    FORCE_RELEASE_AOA,
    FORCE_RELEASE_FIRMWARE,
    FORCE_RELEASE_RESERVATION,
    get_claim_policy,
)
from foundation.net.remote_execution import (
    begin_remote_execution,
    observe_remote_execution,
    public_remote_execution,
    reconcile_remote_execution,
)
from foundation.ports import automation as automation_port
from foundation.ports import cluster as cluster_port
from foundation.ports.cluster import get_cluster_service
from foundation.proc.command_result import CommandResult, remote_work_unconfirmed
from foundation.security import quote_device_shell_arg, sanitize_device_ids
from foundation.security.audit import security_audit_logger
from foundation.task_runtime.tasks import run_owned_task
from foundation.web.error_model import ApiError, record_internal_error
from foundation.web.errors import handle_api_errors
from foundation.web.responses import ApiResponse, error_response, success_response

from .. import reconnect, runtime
from ..inventory.management import aliased_device_claims, claim_alias_for_review
from ..locks import device_lock_manager
from ..management_api import (
    known_usbip_device_ids,
)
from ..management_api import (
    router as management_router,
)
from ..manager import device_manager
from ..models import (
    DeviceActionRequest,
    DeviceLockRequest,
    DeviceReviewReleaseRequest,
    DeviceShellRequest,
    WifiConnectRequest,
)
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


def _lease_token_for_device(request: Request, device_id: str) -> tuple[str, int | None, str]:
    tokens = getattr(request.state, "device_lease_tokens", None) or []
    source_id = str(getattr(request.state, "device_claim_source_id", "") or "")
    device_key = f"{device_lock_manager.local_worker_id}:{device_id}"
    for token in tokens:
        if token.get("device_id") == device_key and token.get("lease_id") and token.get("generation") is not None:
            return str(token.get("lease_id") or ""), token.get("generation"), source_id
    raise ApiError.conflict(f"设备 {device_id} 缺少当前操作的占用凭证")


def _claim_for_device(request: Request, device_id: str) -> dict:
    """The claim record authorising this device for the current request."""
    claim_id, generation, source_id = _lease_token_for_device(request, device_id)
    return {"lease_id": claim_id, "generation": generation, "source_id": source_id}


def _is_unconfirmed_ssh(result) -> bool:
    if isinstance(result, CommandResult):
        return remote_work_unconfirmed(result)
    return (
        getattr(result, "timed_out", False) is True
        or getattr(result, "remote_exit_confirmed", True) is False
    )


def force_release_device_lock(device_id: str) -> tuple[bool, str | None]:
    worker_id = device_lock_manager.local_worker_id
    serial = device_id.removeprefix(f"{worker_id}:")
    key = f"{worker_id}:{serial}"
    claim = device_lock_manager.registry.active_claim(key)
    if claim is None and ":" in device_id:
        claim = device_lock_manager.registry.active_claim(device_id)
        if claim is not None:
            key = device_id
    mode = get_claim_policy(claim.get("source_type")).force_release_mode if claim else ""
    if claim and mode == FORCE_RELEASE_AOA:
        try:
            cluster = get_cluster_service()
        except RuntimeError:
            return False, "回放服务暂不可用，请恢复服务后再释放"
        if cluster.config.local_worker_id != worker_id:
            return False, "本机 Worker 配置已变化，请刷新后重试"
        return cluster_port.force_release_local_aoa_operation(cluster, key, worker_id)
    if claim and mode == FORCE_RELEASE_FIRMWARE:
        try:
            cluster = get_cluster_service()
        except RuntimeError:
            return False, "集群服务暂不可用，请恢复服务后再释放"
        return cluster_port.force_release_firmware_operation(cluster, key)
    if claim and (mode == FORCE_RELEASE_RESERVATION or str(claim.get("source_id") or "").startswith("reservation:")):
        res_id = str(claim.get("source_id") or "").removeprefix("reservation:")
        cluster = None
        reservation = None
        try:
            cluster = get_cluster_service()
            reservation = cluster_port.reservation_record(cluster, res_id) if res_id else None
        except RuntimeError:
            cluster = None
        run_id = str((reservation or {}).get("source_id") or "").strip()
        active_runs = automation_port.active_run_ids()
        if cluster is not None and active_runs is not None and (not run_id or run_id not in active_runs):
            return cluster_port.force_release_stale_reservation(cluster, key)
        if run_id:
            return (
                False,
                f"设备 {serial} 正由自动工坊任务 {run_id}（预约 {res_id}）占用，请前往「自动工坊 → 自动化任务」取消该任务",
            )
    return device_lock_manager.force_unlock_device(serial)


def _resolve_review_claim(device_id: str, *, worker_id: str = ""):
    worker_id = worker_id or device_lock_manager.local_worker_id
    serial = device_id.removeprefix(f"{worker_id}:")
    local_key = f"{worker_id}:{serial}"
    claim = device_lock_manager.registry.held_claim(local_key)
    if claim is None and ":" in device_id:
        claim = device_lock_manager.registry.held_claim(device_id)
        if claim is not None:
            return claim, device_id
    return claim, local_key


def _resolve_review_fence(device_id: str, lease_id: str, generation: int):
    """Resolve the exact isolated claim an operator selected for this device.

    The reviewer identifies one claim id and generation, as the management page
    listed them. A direct fence of the device is checked first and needs no
    cluster read; only then is an alias claim accepted, and only while it still
    belongs to this device. A stale record therefore cannot release a successor.
    """
    claim, _ = _resolve_review_claim(device_id)
    if claim is not None and (claim.get("id"), int(claim.get("generation"))) == (
        lease_id, int(generation),
    ):
        return claim
    return claim_alias_for_review(device_id, lease_id, generation)


def _review_release_claim(
    device_id: str,
    *,
    reviewer_id: str,
    actor_id: str,
    reason: str,
    acknowledge_unconfirmed: bool,
    expected_fence: tuple[str, int] | None = None,
    expected_group: list[dict] | None = None,
) -> tuple[bool, str | None, dict | None]:
    if not acknowledge_unconfirmed:
        return False, f"设备 {device_id} 的远端工作未确认，释放前需要明确审核确认", None
    if expected_fence is not None:
        claim = _resolve_review_fence(device_id, *expected_fence)
        if claim is None:
            return False, f"设备 {device_id} 占用已变化，请刷新后重新审核", None
    else:
        claim, _ = _resolve_review_claim(device_id)
    if claim is None:
        if aliased_device_claims([device_id]).get(device_id):
            return False, f"设备 {device_id} 仍有关联占用，请刷新后按锁凭证审核", None
        return True, f"设备 {device_id} 未锁定", None
    if claim.get("status") != "review_required":
        return False, f"设备 {device_id} 仍由执行中的操作占用，请先停止该操作", None
    released = device_lock_manager.registry.release_review(
        claim["device_key"],
        expected_claim=claim,
        reviewer_id=reviewer_id,
        actor_id=actor_id,
        reason=reason,
        task_id=str(claim.get("task_id") or claim.get("source_id") or ""),
        expected_group=expected_group,
    )
    if released is None:
        return False, f"设备 {device_id} 占用已变化，请刷新后重试", None
    remaining, _ = _resolve_review_claim(device_id)
    if remaining or aliased_device_claims([device_id]).get(device_id):
        return False, f"设备 {device_id} 原资源已审核，但仍有其他占用，请刷新核对", released
    return True, f"设备 {device_id} 已审核释放关联资源", released


def review_release_device_lock(
    device_id: str,
    *,
    reviewer_id: str,
    acknowledge_unconfirmed: bool,
    actor_id: str = "",
    reason: str = "",
) -> tuple[bool, str | None]:
    """Release one isolated lock. Active operations stay on their own path."""
    success, message, _ = _review_release_claim(
        device_id,
        reviewer_id=reviewer_id,
        actor_id=actor_id or reviewer_id,
        reason=reason,
        acknowledge_unconfirmed=acknowledge_unconfirmed,
    )
    return success, message


@router.post("/api/devices/review-release")
async def review_release_device_locks(
    req: DeviceReviewReleaseRequest,
    request: Request,
    admin: CurrentUser = Depends(require_elevated_admin),
):
    """Release locks isolated after an unconfirmed or expired risky operation."""
    if not req.preview_only and not req.acknowledge_unconfirmed:
        return ApiError.conflict(
            "远端工作未确认，释放前需要明确审核确认",
            next_actions=({"action": "Confirm remote exit state and resend with acknowledge_unconfirmed=true"},),
        ).to_response()
    reason = str(req.reason or "").strip()
    if not req.preview_only and not reason:
        return ApiError.malformed_request(
            "审核释放隔离锁必须提供原因（reason）",
            next_actions=({"action": "Provide a non-empty review reason describing device verification"},),
        ).to_response()
    device_ids = []
    if req.device_id:
        device_ids.append(req.device_id)
    if req.devices:
        device_ids.extend(req.devices)
    device_ids = list(dict.fromkeys(
        str(device_id or "").strip() for device_id in device_ids if str(device_id or "").strip()
    ))
    if not device_ids:
        return ApiError.malformed_request(
            "No devices selected",
            next_actions=({"action": "Provide device_id or devices in the review-release request"},),
        ).to_response()
    expected_fence = None
    if req.claim_id or req.claim_generation is not None:
        if not req.claim_id or req.claim_generation is None or len(device_ids) != 1:
            return ApiError.malformed_request("请为单台设备同时提供占用 ID 和世代").to_response()
        expected_fence = (req.claim_id, req.claim_generation)
    if expected_fence is None:
        return ApiError.malformed_request("审核必须提供当前锁 ID 和世代；请刷新设备列表后重新审核").to_response()
    if req.preview_only:
        claim = _resolve_review_fence(device_ids[0], *expected_fence)
        if claim is None:
            return ApiError.conflict("设备占用已变化，请刷新后重试").to_response()
        group = device_lock_manager.registry.review_group_snapshot(claim["device_key"], expected_claim=claim)
        if not group:
            return ApiError.conflict("资源组已变化或有后继占用，请刷新核对").to_response()
        return success_response(
            message=None,
            claims=[
                {key: item[key] for key in ("id", "generation", "device_key", "source_type", "status")}
                for item in group
            ],
            ready=all(item["status"] == "review_required" for item in group),
        )
    if not req.expected_group:
        return ApiError.malformed_request("请先预览并确认全部关联资源的锁 ID 和世代").to_response()
    actor_id = admin.actor_id
    results = []
    for device_id in device_ids:
        success, message, released = _review_release_claim(
            device_id,
            reviewer_id=actor_id,
            actor_id=actor_id,
            reason=reason,
            acknowledge_unconfirmed=True,
            expected_fence=expected_fence,
            expected_group=[item.model_dump() for item in req.expected_group] if req.expected_group is not None else None,
        )
        results.append({
            "device_id": device_id,
            "success": success,
            "message": message,
            "actor_id": actor_id,
            "reason": reason,
            "claim_id": released.get("id") if released else None,
            "task_id": released.get("task_id") if released else None,
            "source_id": released.get("source_id") if released else None,
            "generation": released.get("generation") if released else None,
            "review_id": released.get("review_id") if released else None,
            "released_claims": [
                {key: item[key] for key in ("id", "generation", "device_key", "status", "review_id")}
                for item in (released or {}).get("released_claims", [])
            ],
        })
    await broadcast_device_lock_update(device_ids)
    security_audit_logger.log_event({
        "action_type": "api",
        "source": "web",
        "operation": "review_release_device_claim",
        "method": request.method,
        "path": request.url.path,
        "status_code": 200 if all(item["success"] for item in results) else 409,
        "actor_id": actor_id,
        "client_id": actor_id,
        "username": admin.username,
        "reason": reason,
        "devices": device_ids,
        "results": results,
    })
    if not all(item["success"] for item in results):
        envelope = ApiError.conflict("；".join(
            str(item["message"] or "审核释放失败") for item in results if not item["success"]
        )).envelope()
        return JSONResponse(content={**envelope, "results": results}, status_code=409)
    return success_response(message=None, results=results)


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
    return success_response(data=locks, message=None)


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
        return error_response(
            "No devices selected",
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
    return success_response(message=None, results=results)


@router.post("/api/devices/reboot")
@handle_api_errors
@device_mutation_guard("reboot")
async def reboot_devices(req: DeviceActionRequest, request: Request):
    """Reboot devices."""
    require_permission_when_auth_required("devices.use_leased")(request)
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
            _claim_for_device(request, device_id),
        )
        result["device"] = device_id
        result["usbip_reconnect_expected"] = not wait_for_online
        return result

    results = await asyncio.gather(
        *[reboot_single_device(d) for d in devices]
    )
    if any(
        item.get("retain_lock") or item.get("remote_confirmation") == "unconfirmed"
        for item in results
    ):
        request.state.retain_device_lock = True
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
async def factory_reset_devices(
    req: DeviceActionRequest,
    request: Request,
    _admin: CurrentUser | None = Depends(require_elevated_admin_when_auth_required),
):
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
    targets = [(device_id, _claim_for_device(request, device_id)) for device_id in devices]
    outcomes = await run_owned_task(asyncio.gather(*(
        asyncio.to_thread(device_manager.factory_reset_device, device_id, None, claim)
        for device_id, claim in targets
    ), return_exceptions=True))
    if all(isinstance(outcome, ApiError) for outcome in outcomes):
        raise outcomes[0]
    results = []
    for (device_id, _), outcome in zip(targets, outcomes, strict=True):
        if isinstance(outcome, ApiError):
            results.append({
                "device": device_id, "success": False, "code": outcome.code, "error": outcome.message,
            })
        elif isinstance(outcome, BaseException):
            request.state.retain_device_lock = True
            logger.error(
                "Factory reset execution did not settle",
                exc_info=(type(outcome), outcome, outcome.__traceback__),
            )
            results.append({"device": device_id, "success": False, "error": "恢复出厂执行状态未知"})
        else:
            results.append({**outcome, "device": device_id})
    if any(
        item.get("retain_lock") or item.get("remote_confirmation") == "unconfirmed"
        for item in results
    ):
        request.state.retain_device_lock = True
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
            claim_id, claim_gen, source_id = _lease_token_for_device(request, device_id)
            execution = begin_remote_execution(
                "device_wake_screen",
                claim_id=claim_id,
                claim_generation=claim_gen,
                task_id=source_id,
                task_generation=None,
                source_id=source_id,
            )
            try:
                result = runtime.ssh_manager.execute_command(
                    ssh, f"adb -s {device_id} shell {quote_device_shell_arg(WAKE_SCREEN_SHELL_COMMAND)}", timeout=25,
                )
                if _is_unconfirmed_ssh(result):
                    execution = reconcile_remote_execution(execution)
                    request.state.retain_device_lock = True
                    return {
                        **wake_screen_result(device_id, False, "亮屏命令远端退出未确认"),
                        "retain_lock": True,
                        **public_remote_execution(execution),
                    }
                execution = observe_remote_execution(
                    execution,
                    result if isinstance(result, CommandResult) else CommandResult(code=int(result.code)),
                )
                return {
                    **wake_screen_result(device_id, result.ok, (result.stdout or result.stderr or "").strip()),
                    **public_remote_execution(execution),
                }
            except Exception as exc:
                unconfirmed = isinstance(exc, (TimeoutError, ConnectionError))
                if unconfirmed:
                    execution = reconcile_remote_execution(execution)
                    request.state.retain_device_lock = True
                else:
                    execution = observe_remote_execution(
                        execution,
                        CommandResult(code=1, remote_exit_confirmed=True),
                    )
                message = record_internal_error(logger, "Device screen wake failed", "ADB wake command failed")
                return {
                    **wake_screen_result(device_id, False, message),
                    **({"retain_lock": True} if unconfirmed else {}),
                    **public_remote_execution(execution),
                }

        results = []
        for device_id in devices:
            results.append(await asyncio.to_thread(wake_one, device_id))
        return ApiResponse.device_results(results, "Device screen wake")


@router.post("/api/devices/remount")
@handle_api_errors
@device_mutation_guard("remount")
async def remount_devices(req: DeviceActionRequest, request: Request):
    """Remount devices."""
    require_permission_when_auth_required("devices.use_leased")(request)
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
            result = await asyncio.to_thread(
                device_manager.remount_device,
                device_id,
                ssh,
                _claim_for_device(request, device_id),
            )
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
        if any(
            item.get("retain_lock") or item.get("remote_confirmation") == "unconfirmed"
            for item in results
        ):
            request.state.retain_device_lock = True
        return ApiResponse.device_results(results, "Device Remount")


@router.post("/api/devices/wifi")
@device_mutation_guard("wifi")
async def connect_wifi(req: WifiConnectRequest, request: Request):
    """Connect to WiFi."""
    require_permission_when_auth_required("devices.use_leased")(request)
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
        resolved_wifi = runtime.config_manager.resolve_wifi_credentials(
            ssid=req.ssid or "",
            password=req.password or "",
        )
        ssid = resolved_wifi["ssid"]
        password = resolved_wifi["password"]
        if not ssid or not password:
            return ApiError.bad_request(
                "请提供Wi-Fi名称和密码（或选择已保存密码的Wi-Fi配置）"
            ).to_response()
        device_command = wifi_connect_shell_command(ssid, password)
        async with runtime.ssh_manager.async_optional_connection(config) as ssh:
            if not ssh:
                return ApiError.upstream_failure(
                    "SSH connection failed", service="ssh"
                ).to_response()

            def _connect_one(device_id: str) -> dict:
                claim_id, claim_gen, source_id = _lease_token_for_device(request, device_id)
                execution = begin_remote_execution(
                    "device_wifi_connect",
                    claim_id=claim_id,
                    claim_generation=claim_gen,
                    task_id=source_id,
                    task_generation=None,
                    source_id=source_id,
                )
                enable_cmd = f"adb -s {device_id} shell {WIFI_ENABLE_SHELL_COMMAND}"
                connect_cmd = f"adb -s {device_id} shell {quote_device_shell_arg(device_command)}"
                full_cmd = f"{enable_cmd} && sleep 2 && {connect_cmd}"
                try:
                    _result = runtime.ssh_manager.execute_command(ssh, full_cmd)
                    if _is_unconfirmed_ssh(_result):
                        execution = reconcile_remote_execution(execution)
                        request.state.retain_device_lock = True
                        return {
                            "device": device_id,
                            "success": False,
                            "retain_lock": True,
                            **public_remote_execution(execution),
                        }
                    execution = observe_remote_execution(
                        execution,
                        _result if isinstance(_result, CommandResult) else CommandResult(code=int(_result.code)),
                    )
                    return {
                        "device": device_id,
                        "success": _result.ok,
                        **public_remote_execution(execution),
                    }
                except Exception:
                    execution = reconcile_remote_execution(execution)
                    request.state.retain_device_lock = True
                    message = record_internal_error(logger, "连接设备 WiFi", "ADB wifi connect command failed")
                    return {
                        "device": device_id,
                        "success": False,
                        "error": message,
                        "retain_lock": True,
                        **public_remote_execution(execution),
                    }

            # Serial to_thread — frees the loop between devices and keeps the
            # shared ssh connection single-threaded (paramiko is not thread-safe).
            results = []
            for device_id in devices:
                results.append(await asyncio.to_thread(_connect_one, device_id))

            success_count = sum(1 for r in results if r.get("success", False))
            if success_count > 0:
                try:
                    runtime.config_manager.upsert_wifi_profile(
                        ssid,
                        password=(req.password or None),
                        mark_used=True,
                        source="history",
                    )
                except Exception as exc:
                    logger.warning("Failed to persist Wi-Fi history for %s: %s", ssid, exc)
            return success_response(
                message=None,
                results=results,
                summary={
                    "total": len(results),
                    "success": success_count,
                    "failed": len(results) - success_count,
                },
            )
    except ApiError as exc:
        return exc.to_response()
    except Exception:
        message = record_internal_error(logger, "连接设备 WiFi", "Error connecting WiFi")
        return error_response(f"{message} Please check configuration and parameters.", status_code=500)


@router.post("/api/devices/shell")
async def open_device_shell(req: DeviceShellRequest, request: Request):
    """Open device ADB Shell - prepare device connection for terminal page."""
    require_human_principal_when_auth_required(request)
    try:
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
                return success_response(
                    message=f"Device {req.serial_no} is ready",
                    serial_no=req.serial_no,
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
                not_ready_msg = f"Device {req.serial_no} is not online or unresponsive: {detail}"
                return error_response(
                    not_ready_msg,
                    status_code=400,
                    message=not_ready_msg,
                )
    except ApiError as exc:
        return exc.to_response()
    except Exception:
        message = record_internal_error(logger, "打开设备 shell", "Error opening device shell")
        return error_response(
            message,
            status_code=500,
            message=message,
        )


router.include_router(screens_router)
