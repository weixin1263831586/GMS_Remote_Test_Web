from __future__ import annotations

import logging
import os
import re
import shlex
import time

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request

from features.auth import (
    require_elevated_admin_when_auth_required,
    require_permission_when_auth_required,
)
from foundation.command_result import CommandResult, remote_work_unconfirmed
from foundation.config_paths import default_suites_path
from foundation.error_model import ApiError, record_internal_error
from foundation.fastboot_workflow import FastbootPreparer, fastboot_lists_serial
from foundation.remote_execution import (
    begin_remote_execution,
    observe_remote_execution,
    public_remote_execution,
    reconcile_remote_execution,
)
from foundation.responses import error_response, success_response
from foundation.security import sanitize_device_ids
from foundation.ssh_connection import open_sftp_channel
from foundation.tasks import run_in_bulkhead, run_owned_thread

from . import runtime
from .locks import device_lock_manager
from .models import DeviceActionRequest, DeviceLockRequest, VerifiedBootState
from .support import (
    AsyncSSHConnection,
    device_claim_conflict_response,
    device_fencing_owner_id,
    device_mutation_guard,
    read_device_info,
)


logger = logging.getLogger(__name__)
router = APIRouter()
_BOOTLOADER_ANDROID_WAIT_SECONDS = 120
_BOOTLOADER_USER_FASTBOOT_EXIT_POLLS = 6
_BOOTLOADER_USER_FASTBOOT_EXIT_INTERVAL_SECONDS = 3


def _verify_user_build_reboot(ssh, device_id: str) -> tuple[bool, str]:
    """Verify a ``user`` build device left Fastboot after lock/unlock reboot.

    On ``user`` GMS builds, bootloader lock/unlock wipes ``userdata`` and
    leaves USB debugging disabled at Setup Wizard, so ``adb get-state``
    permanently reports ``device not found`` even after Android boots cleanly.
    Confirming the serial disappears from ``fastboot devices`` (and did not
    drop into ``recovery``) matches ``factory_reset_with_runner`` semantics
    without holding the device lease hostage for 120s.
    """
    for attempt in range(_BOOTLOADER_USER_FASTBOOT_EXIT_POLLS):
        listing = runtime.ssh_manager.execute_command(ssh, "fastboot devices")
        if (
            listing.ok
            and not remote_work_unconfirmed(listing)
            and not fastboot_lists_serial(listing, device_id)
        ):
            state_result = runtime.ssh_manager.execute_command(
                ssh, f"adb -s {device_id} get-state"
            )
            adb_state = (state_result.stdout or "").strip().lower()
            if state_result.ok and not remote_work_unconfirmed(state_result) and adb_state == "recovery":
                return (
                    False,
                    "设备操作命令已生效，但设备进入 recovery 未启动到 Android（当前 adb 状态: recovery）",
                )
            return (
                True,
                "user 固件命令已生效并已离开 Fastboot 正在开机（首次开机 USB 调试默认关闭，可按需完成向导或通过 AOA 开启）",
            )
        if attempt + 1 < _BOOTLOADER_USER_FASTBOOT_EXIT_POLLS:
            time.sleep(_BOOTLOADER_USER_FASTBOOT_EXIT_INTERVAL_SECONDS)
    return (
        False,
        "设备操作命令已生效，但设备仍停留在 Fastboot 模式，未启动到 Android",
    )


def _api_success(data=None, message="操作成功"):
    return success_response(data=data, message=message)


def _api_error(message, status_code=500):
    return error_response(message, status_code=status_code)


def _help_or_continue(help_requested: bool, method: str, path: str):
    return runtime.help_or_continue(help_requested, method, path)


def _adb_state_is_ready(output: str, code: int) -> bool:
    return code == 0 and output.strip() == "device"


def _adb_proxy_devices(devices: list[str]) -> list[str]:
    try:
        from worker.adb_proxy import imported_device_for_serial

        return [
            device_id
            for device_id in devices
            if imported_device_for_serial(device_id) is not None
        ]
    except (ImportError, OSError, RuntimeError, ValueError):
        return []


def _bootloader_operation_response(results: list[dict], action_text: str):
    success_count = sum(item.get("success", False) for item in results)
    payload = {
        "results": results,
        "summary": {
            "total": len(results),
            "success": success_count,
            "failed": len(results) - success_count,
        },
    }
    if not results:
        # 没有任何逐设备记录意味着操作根本没执行成功（历史 bug：脚本失败
        # 时结果被静默丢弃，这里被当成全部成功）。必须按失败处理。
        return ApiError.upstream_failure(
            f"Device {action_text} produced no per-device results",
            details={"service": "fastboot", **payload},
            next_actions=({"action": "检查 Worker/SSH 与 fastboot 输出后重试"},),
        ).to_response()
    if success_count != len(results):
        failed = [item for item in results if not item.get("success")]
        if any(item.get("retain_lock") for item in failed):
            return ApiError.upstream_failure(
                f"Device {action_text}: remote command exit could not be confirmed",
                details={"service": "fastboot", **payload},
                next_actions=({"action": "核对远端命令退出状态和设备占用锁，确认后再处置"},),
            ).to_response()
        details = "; ".join(
            f"{item.get('device')}: {item.get('error') or item.get('output') or 'unknown error'}"
            for item in failed
        )
        if failed and all(item.get("applied_pending_boot") for item in failed):
            # 每条失败记录都证明命令本身执行成功，只是设备没有回到 Android。
            # 这是"已生效 + 设备未就绪"，不是"操作失败"：调用方若按失败重试
            # 会重复下发解锁/上锁，而设备状态早已改变。
            return ApiError.upstream_failure(
                f"Device {action_text} applied but the device did not reach Android: {details}",
                details={"service": "fastboot", **payload},
                next_actions=(
                    {"action": "确认设备当前所处模式（系统/recovery/bootloader），据此人工处置"},
                    {"action": "该命令已生效，不要重复执行；设备未启动时按需擦除数据或重新烧写固件"},
                ),
            ).to_response()
        action = (
            "按设备核对结果，仅对确认未生效的设备单独重试"
            if success_count or any(item.get("applied_pending_boot") for item in failed)
            else "确认设备连接与 bootloader 状态后重试"
        )
        return ApiError.upstream_failure(
            f"Device {action_text} failed: {details}",
            details={"service": "fastboot", **payload},
            next_actions=({"action": action},),
        ).to_response()
    return _api_success(payload, f"Device {action_text} operation completed")


async def _manage_bootloader_lock(
    devices: list[str],
    action: str,
    client_id: str = "",
    *,
    request: Request | None = None,
):
    try:
        if not devices:
            return _api_error("No devices selected", status_code=400)
        proxy_devices = _adb_proxy_devices(devices)
        if proxy_devices:
            return _api_error(
                "ADB Proxy远程设备没有本地USB/Fastboot通道，不能锁定或解锁: "
                + ", ".join(proxy_devices),
                status_code=409,
            )
        conflict = device_claim_conflict_response(
            devices, client_id, allow_owner=True
        )
        if conflict:
            return conflict

        valid_device_pattern = re.compile(r"^[a-zA-Z0-9.:-]+$")
        for device_id in devices:
            if not valid_device_pattern.fullmatch(device_id):
                return _api_error(
                    f"Invalid device ID format: {device_id}", status_code=400
                )

        tokens = list(getattr(request.state, "device_lease_tokens", None) or []) if request else []
        source_id = str(getattr(request.state, "device_claim_source_id", "") or "") if request else ""
        config = runtime.config_manager.load_config()
        # 整个 SSH 块（SFTP 上传 + 脚本执行 + 120s 轮询）都是阻塞
        # 调用，必须整体放进线程池执行，不能在 async 路由里直接跑。
        result_holder: dict = {}
        try:
            return await run_owned_thread(
                _run_bootloader_lock_block, config, devices, action,
                tokens, source_id, result_holder,
            )
        finally:
            if request is not None and result_holder.get("retain_lock"):
                request.state.retain_device_lock = True
    except HTTPException:
        raise
    except Exception:
        message = record_internal_error(
            logger, "管理 bootloader 锁", "Error managing device lock"
        )
        return ApiError.internal(message).to_response()


def _run_bootloader_lock_block(
    config: dict,
    devices: list[str],
    action: str,
    tokens: list[dict] | None = None,
    source_id: str = "",
    result_holder: dict | None = None,
):
    """Synchronous body of the bootloader lock/unlock flow (thread offload)."""
    with runtime.ssh_manager.connection(config) as ssh:
        local_script = os.path.join(
            runtime.project_root, "scripts/execution", "run_Device_Lock.sh"
        )
        remote_script = os.path.join(
            default_suites_path(
                config, runtime.config_manager.get_ubuntu_user(config)
            ),
            "run_Device_Lock.sh",
        )
        local_common = os.path.join(runtime.project_root, "scripts/execution", "fastboot_common.sh")
        remote_common = os.path.join(os.path.dirname(remote_script), "fastboot_common.sh")
        if not os.path.isfile(local_common):
            return _api_error("Fastboot helper missing", status_code=503)
        if not os.path.exists(local_script):
            return _api_error(
                f"Script file not found: {local_script}", status_code=404
            )
        try:
            with open_sftp_channel(ssh) as sftp:
                sftp.put(local_common, remote_common)
                sftp.put(local_script, remote_script)
            runtime.ssh_manager.execute_command(
                ssh, f"chmod +x {shlex.quote(remote_script)}"
            )
        except Exception as exc:
            # SFTP/SSH 基础设施失败属于远端故障：语义码 502，异常原文只进
            # 日志，不回显给客户端（可能包含远端路径/主机细节）。
            logger.error("device-lock script upload failed: %s", exc)
            return _api_error("脚本上传失败（远端 SSH/SFTP 错误）", status_code=502)

        results = []
        for device_id in devices:
            device_key = f"{device_lock_manager.local_worker_id}:{device_id}"
            token = next(
                (item for item in tokens or [] if item.get("device_id") == device_key),
                {},
            )
            remote_fields: dict[str, object] = {}
            retain_lock = False
            oem_applied = False

            def execute_mutation(
                kind: str, cmd: str, timeout: int | None = None, *, token=token,
            ) -> CommandResult:
                nonlocal remote_fields, retain_lock
                execution = begin_remote_execution(
                    kind,
                    claim_id=str(token.get("lease_id") or ""),
                    claim_generation=token.get("generation"),
                    task_id=source_id,
                    source_id=source_id,
                )
                try:
                    result = (
                        runtime.ssh_manager.execute_command(ssh, cmd)
                        if timeout is None
                        else runtime.ssh_manager.execute_command(ssh, cmd, timeout=timeout)
                    )
                    execution = observe_remote_execution(execution, result)
                except Exception:
                    retain_lock = True
                    if result_holder is not None:
                        result_holder["retain_lock"] = True
                    remote_fields = public_remote_execution(execution)
                    reconcile_remote_execution(execution)
                    raise ApiError.upstream_failure(
                        "Bootloader command exit could not be confirmed", service="ssh"
                    ) from None
                remote_fields = public_remote_execution(execution)
                if remote_work_unconfirmed(result):
                    retain_lock = True
                    if result_holder is not None:
                        result_holder["retain_lock"] = True
                    raise ApiError.upstream_failure(
                        "Bootloader command exit could not be confirmed", service="ssh"
                    )
                return result

            try:
                def remote_runner(argv: list[str], timeout: int) -> CommandResult:
                    if argv[3:4] == ["oem"]:
                        return execute_mutation(f"bootloader_{action}", shlex.join(argv), timeout)
                    if argv[3:4] == ["reboot"]:
                        return execute_mutation("bootloader_enter_fastboot", shlex.join(argv), timeout)
                    return runtime.ssh_manager.execute_command(
                        ssh,
                        shlex.join(argv),
                        timeout=timeout,
                    )

                preparer = FastbootPreparer(remote_runner)
                prepared = preparer.prepare_bootloader(device_id)
                # oem 命令（含 unrecognized 兜底重试）统一在 Python 侧执行：
                # 失败会带着明确原因进入失败记录，而不是把设备留在 fastboot
                # 后因脚本 `set -e` 退出且缺少失败记录被误报成功。
                oem_output = preparer.apply_oem_action(prepared, action)
                oem_applied = True

                cmd = shlex.join(["bash", remote_script, device_id, "-"])
                result = execute_mutation("bootloader_reboot_script", cmd)
                code = result.code
                output, error = result.stdout, result.stderr
                boot_pending = False
                if code == 0:
                    if prepared.is_user_build:
                        left_fastboot, detail = _verify_user_build_reboot(ssh, device_id)
                        if left_fastboot:
                            output = f"{output}\n{detail}".strip() if output else detail
                        else:
                            boot_pending = True
                            error = f"{error}\n{detail}" if error else detail
                    else:
                        deadline = time.monotonic() + _BOOTLOADER_ANDROID_WAIT_SECONDS
                        adb_ready = False
                        last_state = ""
                        while time.monotonic() < deadline:
                            check_result = runtime.ssh_manager.execute_command(
                                ssh, f"adb -s {device_id} get-state"
                            )
                            last_state = (
                                check_result.stdout or check_result.stderr or ""
                            ).strip()
                            if not remote_work_unconfirmed(check_result) and _adb_state_is_ready(
                                check_result.stdout, check_result.code,
                            ):
                                # get-state=device 只说明 adbd 已注册；系统仍在
                                # 初始化时 shell 通道会立即关闭。与
                                # usbip.wait_for_adb_serial_ready 保持一致，必须
                                # 再确认一次 shell 可用，否则会把"还在开机"误报
                                # 成解锁/上锁已完成。
                                shell_result = runtime.ssh_manager.execute_command(
                                    ssh, f"adb -s {device_id} shell echo ready"
                                )
                                if (
                                    shell_result.ok and not remote_work_unconfirmed(shell_result)
                                    and shell_result.stdout.strip() == "ready"
                                ):
                                    adb_ready = True
                                    break
                            time.sleep(1)
                        if not adb_ready:
                            # oem 命令与 fastboot reboot 都已成功执行，设备却没
                            # 回到 Android。这不是命令失败：把它报成 failed 会
                            # 诱导调用方重复执行解锁/上锁这一高风险操作，而命令
                            # 早已生效（例如解锁后设备停在 recovery）。保留
                            # "已生效"证据，交由响应层给出确定语义。
                            boot_pending = True
                            error = (
                                f"{error}\n" if error else ""
                            ) + (
                                f"设备操作命令已生效，但设备未在 {_BOOTLOADER_ANDROID_WAIT_SECONDS} 秒内启动到 "
                                f"Android（当前 adb 状态: {last_state or 'unknown'}）"
                            )
                else:
                    # 脚本失败后设备可能停在 fastboot/fastbootd，尽力把它
                    # 重启回系统，避免界面显示"无法开机"。
                    reboot = execute_mutation(
                        "bootloader_fastboot_reboot", f"fastboot -s {device_id} reboot",
                    )
                    boot_pending = True
                    error = "\n".join(filter(None, (
                        error, reboot.output, f"设备 {device_id} 的操作命令已生效，需核对重启状态",
                    )))
                if boot_pending and result_holder is not None:
                    result_holder["retain_lock"] = True
                time.sleep(2)
                result_output = "\n".join(
                    part.strip()
                    for part in (oem_output, output, error)
                    if part and part.strip()
                )
                results.append({
                    "device": device_id,
                    "success": not boot_pending,
                    "output": result_output[-500:],
                    **({"error": result_output[-500:], "applied_pending_boot": True,
                        "reconcile_required": True} if boot_pending else {}),
                    **remote_fields,
                })
            except Exception as exc:
                message = str(exc)
                if oem_applied:
                    if result_holder is not None:
                        result_holder["retain_lock"] = True
                    message = f"设备 {device_id} 的操作命令已生效，需核对重启状态: {message}"
                results.append({
                    "device": device_id, "success": False, "error": message,
                    **({"retain_lock": True} if retain_lock else {}),
                    **({"applied_pending_boot": True} if oem_applied else {}),
                    **remote_fields,
                })

        action_text = "unlock" if action == "unlock" else "lock"
        return _bootloader_operation_response(results, action_text)


def _resolve_device_lock_devices(req: DeviceLockRequest | None) -> list[str]:
    if req is None:
        return []
    if req.device_id:
        return [req.device_id]
    return req.devices or []


@router.post("/api/devices/bootloader-lock")
@device_mutation_guard("bootloader-lock")
async def lock_bootloader(
    request: Request,
    help: bool = Query(False),
    req: DeviceLockRequest = Body(None),
    _admin=Depends(require_elevated_admin_when_auth_required),
):
    response = _help_or_continue(help, "POST", "/api/devices/bootloader-lock")
    if response:
        return response
    return await _manage_bootloader_lock(
        _resolve_device_lock_devices(req),
        "lock",
        device_fencing_owner_id(request),
        request=request,
    )


@router.post("/api/devices/bootloader-unlock")
@device_mutation_guard("bootloader-unlock")
async def unlock_bootloader(
    request: Request,
    help: bool = Query(False),
    req: DeviceLockRequest = Body(None),
    _admin=Depends(require_elevated_admin_when_auth_required),
):
    response = _help_or_continue(help, "POST", "/api/devices/bootloader-unlock")
    if response:
        return response
    return await _manage_bootloader_lock(
        _resolve_device_lock_devices(req),
        "unlock",
        device_fencing_owner_id(request),
        request=request,
    )


@router.post("/api/devices/bootloader-status")
async def check_bootloader_status(
    req: DeviceActionRequest,
    request: Request,
):
    require_permission_when_auth_required("devices.use_leased")(request)
    try:
        devices = sanitize_device_ids(req.devices)
        if not devices:
            return _api_error("No valid device serials", status_code=400)
        conflict = device_claim_conflict_response(
            devices,
            device_fencing_owner_id(request),
            allow_owner=True,
        )
        if conflict:
            return conflict

        async with AsyncSSHConnection() as ssh:
            def check_single_device(device_id: str) -> dict:
                result = runtime.ssh_manager.execute_command(
                    ssh,
                    f"adb -s {device_id} shell getprop ro.boot.verifiedbootstate",
                )
                state = result.stdout.strip()
                try:
                    boot_state = VerifiedBootState(state)
                    is_locked = boot_state.is_locked
                    status_text = boot_state.display_text
                except ValueError:
                    is_locked = False
                    status_text = f"Unknown state ({state})"
                return {
                    "device": device_id,
                    "locked": is_locked,
                    "state": state,
                    "status": status_text,
                }

            results = []
            for device_id in devices:
                results.append(await run_in_bulkhead("bootloader", check_single_device, device_id, limit=6))
            return _api_success({"results": results}, "Lock status check completed")
    except HTTPException:
        raise
    except Exception:
        message = record_internal_error(
            logger, "查询 bootloader 锁状态", "Error checking lock status"
        )
        return ApiError.internal(message).to_response()


@router.post("/api/devices/info")
async def get_device_info(req: DeviceActionRequest, request: Request):
    require_permission_when_auth_required("devices.use_leased")(request)
    try:
        devices = sanitize_device_ids(req.devices)
        if not devices:
            return _api_error("No valid device serials", status_code=400)
        conflict = device_claim_conflict_response(
            devices,
            device_fencing_owner_id(request),
            allow_owner=True,
        )
        if conflict:
            return conflict

        async with AsyncSSHConnection() as ssh:
            results = []
            for device_id in devices:
                results.append(await run_in_bulkhead("bootloader", read_device_info, device_id, ssh, limit=6))
            partial = any(not item["complete"] for item in results)
            return _api_success({"results": results},
                                "设备信息部分读取成功" if partial else "Device info retrieved")
    except ApiError as exc:
        return exc.to_response()
    except HTTPException:
        raise
    except Exception:
        message = record_internal_error(
            logger, "读取设备信息", "Error getting device info"
        )
        return ApiError.internal(message).to_response()
