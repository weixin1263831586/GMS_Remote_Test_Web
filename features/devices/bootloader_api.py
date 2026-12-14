from __future__ import annotations

import asyncio
import logging
import os
import re
import shlex
import time

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request

from features.auth import require_elevated_admin_when_auth_required
from foundation.command_result import CommandResult, remote_work_unconfirmed
from foundation.config_paths import default_suites_path
from foundation.error_model import ApiError, record_internal_error
from foundation.fastboot_workflow import FastbootPreparer
from foundation.remote_execution import (
    begin_remote_execution,
    observe_remote_execution,
    public_remote_execution,
)
from foundation.responses import error_response, success_response
from foundation.security import sanitize_device_ids
from foundation.ssh_connection import open_sftp_channel

from . import runtime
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


def _api_success(data=None, message="操作成功"):
    return success_response(data=data, message=message)


def _api_error(message, status_code=500):
    return error_response(message, status_code=status_code)


def _help_or_continue(help_requested: bool, method: str, path: str):
    if runtime.generate_help_or_continue is None:
        return None
    return runtime.generate_help_or_continue(help_requested, method, path)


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
        return ApiError.upstream_failure(
            f"Device {action_text} failed: {details}",
            details={"service": "fastboot", **payload},
            next_actions=({"action": "确认设备连接与 bootloader 状态后重试"},),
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
            if not valid_device_pattern.match(device_id):
                return _api_error(
                    f"Invalid device ID format: {device_id}", status_code=400
                )

        tokens = list(getattr(request.state, "device_lease_tokens", None) or []) if request else []
        source_id = str(getattr(request.state, "device_claim_source_id", "") or "") if request else ""
        config = runtime.config_manager.load_config()
        # 整个 SSH 块（SFTP 上传 + 脚本执行 + 60s 轮询）都是阻塞
        # 调用，必须整体放进线程池执行，不能在 async 路由里直接跑。
        result_holder: dict = {}
        response = await asyncio.to_thread(
            _run_bootloader_lock_block,
            config,
            devices,
            action,
            tokens,
            source_id,
            result_holder,
        )
        if request is not None and result_holder.get("retain_lock"):
            request.state.retain_device_lock = True
        return response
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
            try:
                def remote_runner(argv: list[str], timeout: int) -> CommandResult:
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

                lock_exec = begin_remote_execution(
                    f"bootloader_{action}",
                    claim_id=str((tokens or [{}])[0].get("lease_id") or ""),
                    claim_generation=(tokens or [{}])[0].get("generation"),
                    task_id=source_id,
                    task_generation=None,
                    source_id=source_id,
                )
                cmd = shlex.join(["bash", remote_script, device_id, "-"])
                result = runtime.ssh_manager.execute_command(ssh, cmd)
                lock_exec = observe_remote_execution(lock_exec, result)
                code = result.code
                output, error = result.stdout, result.stderr
                remote_fields: dict[str, object] = public_remote_execution(lock_exec)
                retain_lock = remote_work_unconfirmed(result)
                boot_pending = False
                if retain_lock and result_holder is not None:
                    result_holder["retain_lock"] = True
                if retain_lock:
                    error = (
                        f"{error}\n" if error else ""
                    ) + "bootloader 脚本远端退出未确认，设备锁已隔离"
                elif code == 0:
                    start_time = time.time()
                    adb_ready = False
                    last_state = ""
                    while time.time() - start_time < 60:
                        check_result = runtime.ssh_manager.execute_command(
                            ssh, f"adb -s {device_id} get-state"
                        )
                        last_state = (
                            check_result.stdout or check_result.stderr or ""
                        ).strip()
                        if _adb_state_is_ready(check_result.stdout, check_result.code):
                            # get-state=device 只说明 adbd 已注册；系统仍在
                            # 初始化时 shell 通道会立即关闭。与
                            # usbip.wait_for_adb_serial_ready 保持一致，必须
                            # 再确认一次 shell 可用，否则会把"还在开机"误报
                            # 成解锁/上锁已完成。
                            shell_result = runtime.ssh_manager.execute_command(
                                ssh, f"adb -s {device_id} shell echo ready"
                            )
                            if shell_result.code == 0 and "ready" in shell_result.stdout:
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
                            "设备操作命令已生效，但设备未在 60 秒内启动到 "
                            f"Android（当前 adb 状态: {last_state or 'unknown'}）"
                        )
                else:
                    # 脚本失败后设备可能停在 fastboot/fastbootd，尽力把它
                    # 重启回系统，避免界面显示"无法开机"。
                    recovery = begin_remote_execution(
                        "bootloader_fastboot_reboot",
                        claim_id=str((tokens or [{}])[0].get("lease_id") or ""),
                        claim_generation=(tokens or [{}])[0].get("generation"),
                        task_id=source_id,
                        task_generation=None,
                        source_id=source_id,
                    )
                    reboot = runtime.ssh_manager.execute_command(
                        ssh, f"fastboot -s {device_id} reboot",
                    )
                    recovery = observe_remote_execution(recovery, reboot)
                    remote_fields = public_remote_execution(recovery)
                    if remote_work_unconfirmed(reboot):
                        retain_lock = True
                        if result_holder is not None:
                            result_holder["retain_lock"] = True
                        error = (
                            f"{error}\n" if error else ""
                        ) + "fastboot reboot 退出未确认，设备状态需要人工核对"
                time.sleep(2)
                result_output = "\n".join(
                    part.strip()
                    for part in (oem_output, output, error)
                    if part and part.strip()
                )
                results.append({
                    "device": device_id,
                    "success": code == 0 and not retain_lock and not boot_pending,
                    "output": result_output[-500:],
                    **({"error": result_output[-500:]} if (
                        code != 0 or retain_lock or boot_pending
                    ) else {}),
                    **({"retain_lock": True} if retain_lock else {}),
                    **({"applied_pending_boot": True} if boot_pending else {}),
                    **remote_fields,
                })
            except Exception as exc:
                if result_holder is not None and isinstance(exc, TimeoutError):
                    result_holder["retain_lock"] = True
                results.append({
                    "device": device_id, "success": False, "error": str(exc),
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
                results.append(await asyncio.to_thread(check_single_device, device_id))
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
                results.append(await asyncio.to_thread(read_device_info, device_id, ssh))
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
