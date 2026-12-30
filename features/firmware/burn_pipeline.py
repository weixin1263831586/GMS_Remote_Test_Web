"""Staged execution helpers for physical firmware burn workflows.

Extracted from ``firmware_api.py`` so HTTP route handlers and top-level
orchestration stay concise while keeping source staging, agent approval
binding, USB/IP source-host flashing, local upgrade_tool flashing, and
finally-block resource cleanup modular and independently readable.

Every stage resolves patched collaborators dynamically through the ``api``
module argument so existing monkeypatches targeting
``features.firmware.firmware_api.*`` remain 100% effective.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shlex
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from foundation.net.remote_execution import (
    begin_remote_execution,
    observe_remote_execution,
    public_remote_execution,
)
from foundation.proc.command_result import remote_work_unconfirmed
from foundation.task_runtime.lifecycle import TaskResourceScope
from foundation.web.error_model import ApiError
from foundation.web.responses import error_response, success_response

from .source_flash import SourceFlashError


@dataclass
class BurnRunState:
    """Mutable workflow state shared with the ``finally`` cleanup block."""

    downloaded_firmware: str | None = None
    usbip_reconnect_after_finish: bool = False
    burn_succeeded: bool = False
    aoa_recovery_confirmed: bool = False
    aoa_reconcile_required: bool = True
    aoa_reconcile_devices: set[str] = field(default_factory=set)
    results: list[dict[str, Any]] = field(default_factory=list)
    retained_devices: set[str] = field(default_factory=set)


async def stage_firmware_source(
    api: Any,
    *,
    request: Any,
    ssh: Any,
    client_id: str,
    devices: list[str],
    gms_suite_dir: str,
    local_tool: str,
    firmware_file: Any,
    firmware_path: str,
    merged_firmware: dict[str, Any] | None,
    agent_burn: bool,
    approval_token: str,
    burn_mode: str,
    wipe_data: bool,
) -> tuple[str, str, str | None, Any]:
    """Resolve, validate, preflight-check, and upload the firmware image.

    Returns ``(firmware_name, remote_firmware, local_firmware_path, early_response)``.
    """
    local_firmware_path: str | None = None
    if firmware_file:
        firmware_name = os.path.basename(firmware_file.filename or "").strip()
        if not firmware_name:
            return (
                "",
                "",
                None,
                ApiError.malformed_request("Invalid firmware filename").to_response(),
            )

        firmware_stream = firmware_file.file
        try:
            firmware_stream.seek(0, os.SEEK_END)
            firmware_size = firmware_stream.tell()
            firmware_stream.seek(0)
        except Exception:
            message = api.record_internal_error(
                api.logger, "检查固件大小", "Failed to inspect firmware size"
            )
            return firmware_name, "", None, ApiError.internal(message).to_response()

        if firmware_size <= 0:
            return (
                firmware_name,
                "",
                None,
                ApiError.malformed_request("Uploaded firmware file is empty").to_response(),
            )

        remote_firmware = os.path.join(gms_suite_dir, firmware_name)
        if agent_burn:
            # SCP 前不消费地校验审批：垃圾令牌不得触发任何远端写入。
            # 摘要取将要上传的确切本地字节。
            preflight_sha = await api.run_owned_thread(
                api._sha256_of_source, firmware_stream
            )
            preflight_failure = await api._agent_approval_preflight_failure(
                request,
                devices,
                approval_token,
                burn_mode,
                wipe_data,
                preflight_sha,
            )
            if preflight_failure is not None:
                return firmware_name, remote_firmware, None, preflight_failure
        await api._upload_firmware_to_test_host(
            ssh, client_id, firmware_stream, remote_firmware, firmware_name, firmware_size
        )
        return firmware_name, remote_firmware, local_firmware_path, None

    firmware_name = (
        merged_firmware["name"]
        if merged_firmware
        else os.path.basename(firmware_path.rstrip("/"))
    )
    remote_firmware = os.path.join(gms_suite_dir, firmware_name)

    if firmware_path.startswith("/") or firmware_path.startswith("./"):
        if await api.run_owned_thread(api._remote_file_exists, ssh, firmware_path):
            remote_firmware = firmware_path
        elif api.os.path.exists(firmware_path):
            local_firmware_path = firmware_path
        else:
            return (
                firmware_name,
                remote_firmware,
                None,
                ApiError.not_found(f"Firmware not found: {firmware_path}").to_response(),
            )
    elif api.os.path.exists(firmware_path):
        local_firmware_path = firmware_path
    else:
        remote_candidate = os.path.join(gms_suite_dir, firmware_path)
        if await api.run_owned_thread(api._remote_file_exists, ssh, remote_candidate):
            remote_firmware = remote_candidate
        else:
            return (
                firmware_name,
                remote_firmware,
                None,
                ApiError.not_found(f"Firmware not found: {firmware_path}").to_response(),
            )

    if local_firmware_path:
        file_size = await api.run_owned_thread(os.path.getsize, local_firmware_path)
        if file_size <= 0:
            return (
                firmware_name,
                remote_firmware,
                local_firmware_path,
                ApiError.malformed_request("Firmware file is empty").to_response(),
            )
        if not merged_firmware:
            local_validation = await api.run_owned_thread(
                api.validate_local_update_image,
                local_tool,
                local_firmware_path,
            )
            if not local_validation.valid:
                return (
                    firmware_name,
                    remote_firmware,
                    local_firmware_path,
                    await api._reject_invalid_firmware(
                        client_id,
                        devices,
                        firmware_name,
                        local_validation,
                    ),
                )
        if agent_burn:
            # 同 multipart 分支：SCP 上传前做不消费的审批预检（摘要取本地文件的真实字节）。
            preflight_sha = await api.run_owned_thread(
                api._sha256_of_source, local_firmware_path
            )
            preflight_failure = await api._agent_approval_preflight_failure(
                request,
                devices,
                approval_token,
                burn_mode,
                wipe_data,
                preflight_sha,
            )
            if preflight_failure is not None:
                return firmware_name, remote_firmware, local_firmware_path, preflight_failure
        await api._upload_firmware_to_test_host(
            ssh,
            client_id,
            local_firmware_path,
            remote_firmware,
            firmware_name,
            file_size,
            upload_id=merged_firmware.get("upload_id", "") if merged_firmware else "",
        )

    return firmware_name, remote_firmware, local_firmware_path, None


async def prepare_agent_burn_approver(
    api: Any,
    *,
    request: Any,
    ssh: Any,
    devices: list[str],
    remote_firmware: str,
    remote_digest_cache: dict[str, str],
    approval_token: str,
    burn_mode: str,
    wipe_data: bool,
) -> tuple[str, Any, Any]:
    """Bind agent burn approval to the authoritative remote firmware digest.

    Returns ``(firmware_sha256, consume_approval_fn, preflight_failure)``.
    """
    from features.auth import auth_service as _auth

    burn_mode_for_approval = burn_mode
    firmware_sha256 = await api._cached_remote_sha256(
        ssh, remote_firmware, remote_digest_cache
    )
    canonical_devices = ",".join(sorted(devices))
    preflight_failure = await api._agent_approval_preflight_failure(
        request,
        devices,
        approval_token,
        burn_mode_for_approval,
        wipe_data,
        firmware_sha256,
    )
    if preflight_failure is not None:
        return firmware_sha256, None, preflight_failure

    approval_consumed = False

    def _consume_agent_burn_approval():
        nonlocal approval_consumed
        if approval_consumed:
            return None
        approval_consumed = True
        derived_cmd = _auth.derive_burn_command(
            device=canonical_devices,
            firmware_sha256=firmware_sha256,
            wipe_data=wipe_data,
            burn_mode=burn_mode_for_approval,
        )
        if not _auth.consume_approval_token(
            approval_token,
            tool="gms_rt_burn_firmware",
            device=canonical_devices,
            command=derived_cmd,
        ):
            return api._approval_refusal_response(
                _auth.approval_token_state(
                    approval_token,
                    tool="gms_rt_burn_firmware",
                    device=canonical_devices,
                    command=derived_cmd,
                )
            )
        return None

    return firmware_sha256, _consume_agent_burn_approval, None


async def execute_usbip_source_burn(
    api: Any,
    *,
    state: BurnRunState,
    ssh: Any,
    client_id: str,
    devices: list[str],
    firmware_name: str,
    remote_firmware: str,
    local_firmware_path: str | None,
    usbip_flash_routes: list[dict[str, Any]],
    agent_burn: bool,
    firmware_sha256: str,
    consume_approval: Any,
    burn: Any,
    claim_keepalive: Any,
    claim_source_id: str,
) -> Any:
    """Execute full firmware burning on Windows USB/IP source hosts."""
    routed_set = {
        str(dev or "").strip()
        for route in usbip_flash_routes
        for dev in route.get("device_ids") or []
        if str(dev or "").strip()
    }
    if routed_set != set(devices):
        return error_response(
            "USB/IP固件路由与所选设备不一致，请刷新设备列表后重试",
            status_code=409,
        )

    route_map = api._usbip_device_route_map(usbip_flash_routes)

    # source_os 分流：route 必须显式携带来源 OS；Linux source 拒绝进入
    # Windows backend，探测失败同样 fail closed，绝不默默走 Windows。
    linux_source_hosts = sorted({
        str(route.get("device_host") or "").strip()
        for route in usbip_flash_routes
        if route.get("source_os") == "linux"
    })
    unknown_source_hosts = sorted({
        str(route.get("device_host") or "").strip()
        for route in usbip_flash_routes
        if not str(route.get("source_os") or "").strip()
    })
    if linux_source_hosts or unknown_source_hosts:
        if linux_source_hosts:
            detail = (
                "Ubuntu/Linux 来源主机: "
                + ", ".join(linux_source_hosts)
                + "。Linux Source 完整固件烧写 backend 尚未实现。"
            )
        else:
            detail = (
                "无法确认来源主机操作系统: "
                + ", ".join(unknown_source_hosts)
                + "。请在设备管理页重新连接 USB 设备以完成探测。"
            )
        api.runtime.store_notification(
            client_id,
            "Source-side firmware burn rejected",
            detail[:300],
            "error",
            "firmware",
            {"devices": devices, "firmware": firmware_name},
        )
        return error_response(
            "完整固件烧写仅支持 Windows 来源的 USB/IP 设备。" + detail,
            status_code=409,
        )

    async def _source_log(message: str) -> None:
        if api.has_notification_target(api.runtime.global_state, client_id):
            with contextlib.suppress(Exception):
                await api.runtime.safe_websocket_send(client_id, {
                    "type": "log_update",
                    "log": message,
                    "log_type": "info",
                })

    await _source_log(
        "Starting source-side firmware burn "
        "(Windows Source Agent + RKDevTool)..."
    )

    controller_firmware, downloaded_firmware = (
        await api._controller_firmware_for_source_flash(
            ssh, remote_firmware, local_firmware_path,
        )
    )
    state.downloaded_firmware = downloaded_firmware
    if agent_burn:
        source_digest = await api.run_owned_thread(
            api._sha256_of_source, controller_firmware,
        )
        if source_digest != firmware_sha256:
            raise ApiError.conflict("源端待烧写固件与已审批的固件摘要不一致")

    # ownership handoff 是第一个破坏性动作：审批 token 在此消费。
    approval_failure = consume_approval() if agent_burn else None
    if approval_failure is not None:
        return approval_failure

    burn.mark(api.task_contract.FLASHING)
    state.usbip_reconnect_after_finish = True
    released, release_error = await api._release_usbip_devices_to_source(
        ssh, usbip_flash_routes,
    )
    if not released:
        return error_response(
            f"USB/IP 所有权交还源主机失败: {release_error}",
            status_code=409,
        )
    await _source_log(
        "USB/IP device released to source host; "
        "waiting for Source Agent..."
    )

    async def _run_source_device(device: str):
        route = route_map.get(device) or {}
        device_host = str(route.get("device_host") or "").strip()
        if not device_host:
            raise SourceFlashError(
                f"设备 {device} 缺少 Windows 源主机路由",
                status_code=409,
                stage="DISPATCH",
            )
        api._authorize_step(burn, claim_keepalive)()
        lock_status = api.device_lock_manager.get_lock_status(device) or {}
        claim_gen = lock_status.get("generation")
        return await api.run_source_flash(
            device=device,
            device_host=device_host,
            firmware_path=controller_firmware,
            authorize=api._authorize_step(burn, claim_keepalive),
            on_log=_source_log,
            claim_id=str(lock_status.get("lease_id") or ""),
            claim_generation=claim_gen,
            task_id=burn.execution_id,
            task_generation=burn.task_generation,
            source_id=claim_source_id,
        )

    outcomes = await asyncio.gather(
        *(_run_source_device(device) for device in devices),
        return_exceptions=True,
    )

    failures = []
    for device, outcome in zip(devices, outcomes):
        if isinstance(outcome, BaseException):
            failures.append((device, outcome))
            retain_lock = bool(getattr(outcome, "retain_device_lock", False))
            if retain_lock:
                state.retained_devices.add(device)
            exec_id = str(getattr(outcome, "execution_id", "") or "")
            exec_conf = str(getattr(outcome, "remote_confirmation", "") or "")
            state.results.append({
                "device": device,
                "success": False,
                "stage": getattr(outcome, "stage", "DISPATCH"),
                "error": str(outcome),
                "retain_lock": retain_lock,
                **({"execution_id": exec_id} if exec_id else {}),
                **({"remote_confirmation": exec_conf} if exec_conf else {}),
            })
            continue
        if getattr(outcome, "remote_confirmation", "") == "unconfirmed":
            state.retained_devices.add(device)
        state.results.append({
            "device": outcome.device,
            "success": outcome.success,
            "stage": outcome.stage,
            "status": outcome.status,
            "elapsed_seconds": round(outcome.elapsed_seconds, 1),
            **({"execution_id": outcome.execution_id} if outcome.execution_id else {}),
            **({"remote_confirmation": outcome.remote_confirmation} if outcome.remote_confirmation else {}),
        })
        if not outcome.success:
            failures.append((
                device,
                SourceFlashError(
                    outcome.error or outcome.status or "烧写失败",
                    status_code=502,
                    stage=outcome.stage,
                ),
            ))
    if failures:
        first_device, first_error = failures[0]
        detail = f"设备 {first_device}: {first_error}"
        api.runtime.store_notification(
            client_id,
            "Source-side firmware burn failed",
            detail[:300],
            "error",
            "firmware",
            {"devices": devices, "firmware": firmware_name, "results": state.results},
        )
        return error_response(
            f"源端烧写失败（{getattr(first_error, 'stage', 'FLASHING')}）: {detail}",
            status_code=getattr(first_error, "status_code", 502),
        )

    api.runtime.store_notification(
        client_id,
        "Source-side firmware burn complete",
        f"Devices: {', '.join(devices)}",
        "success",
        "firmware",
        {
            "devices": devices,
            "firmware": firmware_name,
            "backend": "source-agent",
        },
    )
    if api.has_notification_target(api.runtime.global_state, client_id):
        with contextlib.suppress(Exception):
            await api.runtime.safe_websocket_send(client_id, {
                "type": "firmware_burn_complete",
                "devices": devices,
                "success": True,
                "backend": "source-agent",
            })
    state.burn_succeeded = True
    return success_response(
        data={
            "results": state.results,
            "execution_mode": "parallel-by-source-host",
        },
        message="Source-side firmware burn completed successfully",
    )


async def execute_local_usb_burn(
    api: Any,
    *,
    state: BurnRunState,
    ssh: Any,
    client_id: str,
    devices: list[str],
    protocols: dict[str, Any],
    gms_suite_dir: str,
    remote_tool: str,
    remote_firmware: str,
    firmware_name: str,
    erase_flash: bool,
    aoa_recovery: dict[str, Any] | None,
    agent_burn: bool,
    consume_approval: Any,
    burn: Any,
    claim_keepalive: Any,
    claim_source_id: str,
) -> Any:
    """Execute firmware burning for Ubuntu local USB devices via ``upgrade_tool``."""
    approval_failure = consume_approval() if agent_burn else None
    if approval_failure is not None:
        return approval_failure

    burn.mark(api.task_contract.FLASHING)
    fastboot_devices = [
        device
        for device, protocol in protocols.items()
        if protocol == "fastboot"
    ]
    unconfirmed_reboots = []
    for device in fastboot_devices:
        burn.check_execution()
        lock_status = api.device_lock_manager.get_lock_status(device) or {}
        claim_gen = lock_status.get("generation")
        execution = begin_remote_execution(
            "firmware_fastboot_reboot",
            claim_id=str(lock_status.get("lease_id") or ""),
            claim_generation=claim_gen,
            task_id=burn.execution_id,
            task_generation=burn.task_generation,
            source_id=claim_source_id,
        )
        cmd = f"fastboot -s {shlex.quote(device)} reboot"
        reboot = await api.run_owned_thread(
            api.runtime.ssh_manager.execute_command,
            ssh,
            cmd,
            timeout=15,
        )
        execution = observe_remote_execution(execution, reboot)
        if remote_work_unconfirmed(reboot):
            state.retained_devices.add(device)
            unconfirmed_reboots.append({
                "device": device,
                **public_remote_execution(execution),
            })
    if state.retained_devices:
        return error_response(
            "未观察到 fastboot reboot 退出，设备锁保留到租约到期: "
            + ", ".join(sorted(state.retained_devices)),
            status_code=504,
            remote_executions=unconfirmed_reboots,
        )

    if fastboot_devices:
        adb_ready, observed = await api._wait_for_adb_devices(
            ssh,
            fastboot_devices,
        )
        if not adb_ready:
            return error_response(
                "Fastboot 设备重启后未恢复 ADB，无法自动进入 Loader；"
                "请确认系统可正常启动，或手动进入 Loader/MaskROM 后重试。"
                f" 设备: {', '.join(fastboot_devices)}；"
                f"当前 ADB: {', '.join(observed) or '无'}",
                status_code=409,
            )

    use_parallel = len(devices) > 1 and not erase_flash
    if use_parallel and api.has_notification_target(api.runtime.global_state, client_id):
        with contextlib.suppress(Exception):
            await api.runtime.safe_websocket_send(client_id, {
                "type": "log_update",
                "log": f"多设备固件任务将按 LocationID 并行烧写（{len(devices)} 台设备）",
                "log_type": "info",
            })
    api.validate_local_firmware_recovery(aoa_recovery)
    api._authorize_step(burn, claim_keepalive)()
    batch_results, batch_error = await api._run_local_firmware_batch(
        ssh=ssh,
        devices=devices,
        protocols=protocols,
        suite_dir=gms_suite_dir,
        remote_tool=remote_tool,
        remote_firmware=remote_firmware,
        client_id=client_id,
        authorize=api._authorize_step(burn, claim_keepalive),
        task_id=burn.execution_id,
        task_generation=burn.task_generation,
        erase_flash=erase_flash,
        **({"parallel": True} if use_parallel else {}),
    )
    state.results.extend(batch_results)
    state.retained_devices.update(
        str(item.get("device"))
        for item in batch_results
        if item.get("retain_lock") and item.get("device")
    )
    any_flashed = any(item.get("success") is True for item in batch_results)
    if batch_error is None or (use_parallel and any_flashed and aoa_recovery):
        state.burn_succeeded = batch_error is None
        if aoa_recovery:
            recovery = await api.recover_after_burn(aoa_recovery, client_id, state.results)
            state.aoa_recovery_confirmed = recovery["success"] is True and batch_error is None
            state.aoa_reconcile_required = bool(recovery.get("reconcile_required"))
            state.aoa_reconcile_devices.update(
                str(dev).split(":", 1)[-1]
                for dev in (recovery.get("reconcile_devices") or [])
                if dev
            )
            if not state.aoa_recovery_confirmed:
                combined_err = recovery["error"] if batch_error is None else f"{batch_error}; {recovery['error']}"
                return ApiError.upstream_failure(
                    combined_err,
                    service="aoa",
                    details={"flash_success": batch_error is None, "results": state.results},
                    next_actions=["检查设备当前页面，在 AOA 工作台单独调试；无需重新烧写固件"],
                ).to_response()
        if api.has_notification_target(api.runtime.global_state, client_id):
            with contextlib.suppress(Exception):
                await api.runtime.safe_websocket_send(client_id, {
                    "type": "firmware_progress",
                    "percentage": 100,
                })
                await api.runtime.safe_websocket_send(client_id, {
                    "type": "log_update",
                    "log": "固件烧写、AOA 回放及 ADB 验证完成" if aoa_recovery else "Firmware burn complete!",
                    "log_type": "success",
                })
                await api.runtime.safe_websocket_send(client_id, {
                    "type": "firmware_burn_complete",
                    "devices": devices,
                    "success": True,
                    "results": state.results,
                })
        api.runtime.store_notification(
            client_id,
            "Firmware burn complete",
            f"Devices: {', '.join(devices)}",
            "success",
            "firmware",
            {
                "devices": devices,
                "firmware": firmware_name,
                "results": state.results,
                "backend": "local-upgrade-tool",
            },
        )
        state.burn_succeeded = True
        return success_response(
            data={
                "results": state.results,
                "execution_mode": "parallel-rockusb" if use_parallel else "serial-per-device",
            },
            message="Firmware burn completed successfully",
        )

    detail = batch_error or "Firmware burn failed"
    if api.has_notification_target(api.runtime.global_state, client_id):
        with contextlib.suppress(Exception):
            await api.runtime.safe_websocket_send(client_id, {
                "type": "log_update",
                "log": detail,
                "log_type": "error",
            })
            await api.runtime.safe_websocket_send(client_id, {
                "type": "firmware_burn_complete",
                "devices": devices,
                "success": False,
                "results": state.results,
            })
    api.runtime.store_notification(
        client_id,
        "Firmware burn failed",
        detail[:300],
        "error",
        "firmware",
        {"devices": devices, "firmware": firmware_name, "results": state.results},
    )
    return ApiError.upstream_failure(
        f"Firmware burn failed: {detail}",
        service="upgrade_tool",
    ).to_response()


async def finalize_burn_cleanup(
    api: Any,
    *,
    state: BurnRunState,
    devices: list[str],
    locked_devices: list[str],
    lock_owner_id: str,
    usbip_flash_routes: list[dict[str, Any]],
    claim_keepalive: Any,
    burn: Any,
    pending_burn: Any,
    aoa_recovery: dict[str, Any] | None,
) -> None:
    """Release burn leases, temporary files, and USB/IP watchdog pauses in order."""
    resume_hosts = sorted({
        str(route.get("device_host") or "").strip()
        for route in usbip_flash_routes
        if str(route.get("device_host") or "").strip()
    })
    if claim_keepalive is not None:
        await claim_keepalive.stop()
    cleanup = TaskResourceScope("firmware-burn")
    if state.retained_devices:
        api.logger.warning(
            "Firmware burn keeping device locks; remote exit was not confirmed: %s",
            ", ".join(sorted(state.retained_devices)),
        )
    if burn is not None:
        workflow_succeeded = (
            state.burn_succeeded
            and all(row.get("success") for row in state.results)
            and (not aoa_recovery or state.aoa_recovery_confirmed)
        )
        burn.note_outcome(state.results, succeeded=workflow_succeeded)
        if pending_burn is None:
            await burn.stop_heartbeat()
            burn.close(state.results, succeeded=workflow_succeeded)
    any_flashed_for_aoa = state.burn_succeeded or any(
        row.get("flash_success") for row in state.results
    )
    retain_recovery = bool(
        aoa_recovery
        and (
            state.retained_devices
            or bool(state.aoa_reconcile_devices)
            or (any_flashed_for_aoa and not state.aoa_recovery_confirmed and state.aoa_reconcile_required)
        )
    )
    if retain_recovery:
        if aoa_recovery.get("batch") and (state.aoa_reconcile_devices or state.retained_devices):
            reconcile_serials = set(state.aoa_reconcile_devices) | {
                str(dev).split(":", 1)[-1] for dev in state.retained_devices if dev
            }
            state.retained_devices.update(
                dev for dev in locked_devices
                if str(dev).split(":", 1)[-1] in reconcile_serials
            )
            per_tokens = aoa_recovery.get("per_device_lease_tokens") or {}
            tokens_to_isolate = [
                token
                for dev_id, dev_tokens in per_tokens.items()
                if str(dev_id).split(":", 1)[-1] in reconcile_serials
                for token in dev_tokens
            ] or list(aoa_recovery.get("lease_tokens") or [])
        else:
            state.retained_devices.update(locked_devices)
            tokens_to_isolate = list(aoa_recovery.get("lease_tokens") or [])
        try:
            isolated = api.device_lock_manager.registry.isolate_recorded_group(
                [
                    (token["device_id"], token["lease_id"], int(token["generation"]))
                    for token in tokens_to_isolate
                ],
                reason="Firmware/AOA remote exit or device recovery not confirmed",
            )
            if not isolated:
                api.logger.warning(
                    "Firmware/AOA group isolation requires reconciliation; retaining leases"
                )
        except Exception:
            api.logger.exception("Firmware/AOA group isolation failed; retaining leases")
    releasable_devices = [
        device for device in locked_devices if device not in state.retained_devices
    ]
    if locked_devices and lock_owner_id:
        if releasable_devices and claim_keepalive is not None:
            cleanup.defer_async(
                "device locks",
                partial(
                    api.runtime.release_firmware_devices,
                    lock_owner_id,
                    releasable_devices,
                    source_id=claim_keepalive.source_id,
                    anchors=claim_keepalive.anchors,
                ),
            )
        if not retain_recovery:
            cleanup.defer(
                "local recovery",
                partial(api.release_local_firmware_recovery, aoa_recovery),
            )
        elif aoa_recovery and aoa_recovery.get("batch") and releasable_devices:
            retained_serials = {
                str(dev).split(":", 1)[-1] for dev in state.retained_devices if dev
            }
            cleanup.defer(
                "local recovery partial",
                partial(
                    api.release_local_firmware_recovery,
                    aoa_recovery,
                    exclude_devices=retained_serials,
                ),
            )
    if state.downloaded_firmware:
        cleanup.defer("downloaded firmware", partial(os.remove, state.downloaded_firmware))
    if state.usbip_reconnect_after_finish:
        for device in reversed(devices):
            cleanup.defer(
                "schedule reconnect",
                partial(api._schedule_usbip_mode_reconnect, device, "adb"),
            )
    for device in reversed(devices):
        cleanup.defer(
            "resume device",
            partial(api._resume_usbip_reconnect, device_id=str(device or "").strip()),
        )
    for host in reversed(resume_hosts):
        cleanup.defer(
            "resume host",
            partial(api._resume_usbip_reconnect, device_host=host),
        )
    failures = await cleanup.release_async()
    fatal_error = None
    for step, error in failures:
        api.logger.warning("Firmware cleanup failed (%s): %s", step, type(error).__name__)
        if fatal_error is None and (
            not isinstance(error, Exception)
            or step in {"staged upload", "burn lock", "upload progress", "schedule reconnect"}
            or (step == "downloaded firmware" and not isinstance(error, OSError))
        ):
            fatal_error = error
    if fatal_error is not None:
        raise fatal_error
