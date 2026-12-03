"""GSI firmware burning for Ubuntu test hosts."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shlex
from collections.abc import Callable

import scp
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from features.auth import require_elevated_admin_when_auth_required
from features.test_execution import get_default_suites_path
from foundation.websocket_registry import has_notification_target
from foundation.command_result import CommandResult
from foundation.error_model import ApiError, record_internal_error
from foundation.fastboot_workflow import FastbootPreparer, vendor_partition
from foundation.responses import error_response
from foundation.ssh_executor import ssh_executor

from . import runtime
from .api_helpers import (
    adb_proxy_devices as _adb_proxy_devices,
)
from .api_helpers import (
    normalize_firmware_devices as _normalize_firmware_devices,
)
from .api_helpers import (
    resolve_gsi_remote_image as _resolve_gsi_remote_image,
)
from .usbip_transport import (
    notify_skipped_devices as _notify_skip,
)
from .usbip_transport import (
    partition_devices_by_flash_state as _partition_devices_by_flash_state,
)
from .usbip_transport import (
    prepare_usbip_firmware_routes as _prepare_usbip_firmware_routes,
)
from .usbip_transport import (
    schedule_usbip_mode_reconnect as _schedule_usbip_mode_reconnect,
)


logger = logging.getLogger(__name__)

router = APIRouter()

_FASTBOOT_OKAY_RE = re.compile(r"\s+OKAY\s+\[\s*[\d.]+s\]$")
_ANSI_ESCAPE_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")


def strip_ansi_codes(text: str) -> str:
    """Strip ANSI escape sequences from remote tool output."""
    return _ANSI_ESCAPE_RE.sub("", text)


async def _lock_devices(
    request: Request, client_id: str, devices: list, error_prefix="Devices occupied"
):
    """Lock devices for a burn operation (moved from firmware_api.py).

    The split-out copy passed four positional arguments while the real
    runtime binding (workflows/firmware_device.lock_firmware_devices) only
    accepts keyword parameters — any legitimate request failed with
    ``TypeError`` at the lock stage, before flashing. Mirror the original
    wrapper: resolve the display username from the request and call with
    keyword arguments.
    """
    from features.users import get_client_username_from_request

    username = get_client_username_from_request(request)
    return await runtime.lock_firmware_devices(
        client_id=client_id,
        username=username,
        devices=devices,
        error_prefix=error_prefix,
    )


class GSIBurnRequest(BaseModel):
    devices: list[str] = Field(default_factory=list, description="设备序列号列表")
    script_path: str = Field("", description="测试主机上的 GSI 烧写脚本路径")
    system_img: str = Field("", description="System 镜像路径")
    vendor_img: str = Field("", description="Vendor Boot 镜像路径")


@router.post("/api/burn/gsi")
async def burn_gsi(
    req: GSIBurnRequest,
    request: Request,
    _admin=Depends(require_elevated_admin_when_auth_required),
):
    """GSI burning using run_GSI_Burn.sh script."""
    try:
        client_id = runtime.get_client_id_from_request(request)
        # devices 进入远端 fastboot/脚本命令，先过与固件烧写一致的
        # sanitize_device_ids 归一（拒绝即 400，绝不静默丢弃设备）。
        devices, invalid_devices = _normalize_firmware_devices(req.devices)
        script_path = req.script_path.strip()
        system_img = req.system_img.strip()
        vendor_img = req.vendor_img.strip()

        if invalid_devices:
            return ApiError.malformed_request("Invalid device serial").to_response()
        if not devices:
            return ApiError.malformed_request("No devices selected").to_response()
        proxy_devices = _adb_proxy_devices(devices)
        if proxy_devices:
            return error_response(
                "ADB Proxy远程设备不支持GSI烧写，请在设备来源主机操作: "
                + ", ".join(proxy_devices),
                status_code=409,
            )
        if not script_path:
            return ApiError.malformed_request("Script path is required").to_response()
        if not system_img and not vendor_img:
            return ApiError.malformed_request(
                "At least one of system image or vendor boot image is required"
            ).to_response()

        config = runtime.config_manager.load_config()
        async with runtime.ssh_manager.async_optional_connection(config) as ssh:
            if not ssh:
                # SSH 建连失败属远端基础设施故障（502）。
                return ApiError.upstream_failure(
                    "SSH connection failed", service="ssh"
                ).to_response()

            # 烧写前预检：允许设备从 ADB、bootloader Fastboot 或 Fastbootd
            # 开始；其他离线/未授权状态仍提前剔除。
            online_devices, offline_devices = await asyncio.to_thread(
                _partition_devices_by_flash_state, ssh, devices
            )
            if not online_devices:
                # 设备状态不满足属客户端可修正的冲突（409），与同文件
                # ADB Proxy / USB/IP 路由错误语义一致。
                return ApiError.conflict(
                    "没有可烧写的 ADB/Fastboot 设备，离线/状态异常: "
                    + ", ".join(offline_devices)
                ).to_response()
            await _notify_skip(client_id, offline_devices)

            locked_devices, lock_err = await _lock_devices(request, client_id, online_devices)
            if lock_err:
                return lock_err

            # 锁获取之后的每一步（含 USB/IP 路由预检）都必须在内层 try 内：
            # 异常路径经 except 分支释放设备锁，不能把设备占用到锁 TTL。
            try:
                # USB/IP 设备在 ADB→Fastboot→Fastbootd 切换时会重新枚举 USB 身份；
                # 与固件路径一致先做 AutoBind 预检，保证物理 BUSID 可被自动共享。
                _usbip_flash_routes, usbip_route_error = (
                    await _prepare_usbip_firmware_routes(online_devices)
                )
                if usbip_route_error:
                    await runtime.release_firmware_devices(client_id, locked_devices)
                    return error_response(usbip_route_error, status_code=409)

                gms_suite_dir = get_default_suites_path(config)
                # upload_gsi_assets 失败直接抛 ApiError（本地资产缺失 503 /
                # SCP、chmod 失败 502），由下方 except ApiError 统一释放
                # 设备锁并按错误码表返回信封。
                remote_script, resolved_misc = await asyncio.to_thread(
                    upload_gsi_assets,
                    ssh=ssh,
                    ssh_manager=runtime.ssh_manager,
                    project_root=str(runtime.project_root),
                    suite_dir=gms_suite_dir,
                )

                resolved_system = ""
                if system_img:
                    resolved_system, system_error = await asyncio.to_thread(
                        _resolve_gsi_remote_image,
                        ssh,
                        gms_suite_dir,
                        system_img,
                        "System image",
                    )
                    if system_error:
                        await runtime.release_firmware_devices(client_id, locked_devices)
                        return ApiError.not_found(system_error).to_response()

                remote_vendor = ""
                if vendor_img:
                    resolved_vendor, vendor_error = await asyncio.to_thread(
                        _resolve_gsi_remote_image,
                        ssh,
                        gms_suite_dir,
                        vendor_img,
                        "Vendor boot image",
                    )
                    if vendor_error:
                        await runtime.release_firmware_devices(client_id, locked_devices)
                        return ApiError.not_found(vendor_error).to_response()
                    remote_vendor = resolved_vendor or ""

                results = []

                if has_notification_target(runtime.global_state, client_id):
                    with contextlib.suppress(Exception):
                        await runtime.safe_websocket_send(client_id, {"type": "log_update", "log": f"Starting GSI burn for {len(online_devices)} devices...", "log_type": "info"})

                for device in online_devices:
                    if has_notification_target(runtime.global_state, client_id):
                        with contextlib.suppress(Exception):
                            await runtime.safe_websocket_send(client_id, {"type": "log_update", "log": f"Burning device: {device}", "log_type": "info"})

                    try:
                        burn_cmd = await asyncio.to_thread(
                            prepare_gsi_command,
                            ssh=ssh,
                            ssh_manager=runtime.ssh_manager,
                            remote_script=remote_script,
                            device=device,
                            system_img=resolved_system,
                            misc_img=resolved_misc,
                            vendor_img=remote_vendor,
                            on_transport_reset=_schedule_usbip_mode_reconnect,
                        )
                    except Exception as prep_error:
                        error_msg = f"Fastboot preparation failed: {prep_error}"
                        results.append({
                            "device": device,
                            "success": False,
                            "error": error_msg,
                            "output": error_msg,
                        })
                        if has_notification_target(runtime.global_state, client_id):
                            with contextlib.suppress(Exception):
                                await runtime.safe_websocket_send(client_id, {"type": "log_update", "log": f"Device {device} GSI burn failed: {error_msg}", "log_type": "error"})
                        continue

                    async def _forward_burn_log(line: str, _level: str) -> None:
                        clean_line = strip_ansi_codes(line)
                        # 过滤 fastboot 冗余输出
                        if (clean_line.startswith("OKAY") or
                                clean_line.startswith("Writing '") or
                                clean_line.startswith("Finished.") or
                                clean_line.startswith("< waiting for")):
                            return
                        if has_notification_target(runtime.global_state, client_id):
                            with contextlib.suppress(Exception):
                                # 保留操作名，去掉尾部的 OKAY [x.xxxs]
                                await runtime.safe_websocket_send(client_id, {"type": "log_update", "log": _FASTBOOT_OKAY_RE.sub("", clean_line), "log_type": "info"})

                    # 统一 SSH 执行层：run_stream 自带整体 deadline（远端
                    # fastboot 卡在 `< waiting for device>` 时按超时返回
                    # code=-1/timed_out，请求不会永挂）与 stdout/stderr
                    # 并发 drain，业务代码不再裸调 ssh.exec_command。
                    burn_result = await ssh_executor.run_stream(
                        ssh, burn_cmd, _forward_burn_log,
                        timeout=600, get_pty=True,
                    )
                    final_output = burn_result.stdout
                    error_output = burn_result.stderr
                    exit_status = burn_result.code

                    if exit_status == 0:
                        reboot_result = await asyncio.to_thread(
                            runtime.ssh_manager.execute_command,
                            ssh,
                            f"fastboot -s {shlex.quote(device)} reboot",
                            timeout=30,
                        )
                        # Schedule even if fastboot reports a transport race:
                        # the device may already have accepted the reboot.
                        _schedule_usbip_mode_reconnect(device, "adb")
                        if not reboot_result.ok:
                            detail = (
                                reboot_result.stderr
                                or reboot_result.stdout
                                or "unknown error"
                            ).strip()
                            error_msg = f"镜像已写入，但设备重启失败: {detail}"
                            results.append({
                                "device": device,
                                "success": False,
                                "error": error_msg,
                                "output": final_output,
                            })
                            if has_notification_target(runtime.global_state, client_id):
                                with contextlib.suppress(Exception):
                                    await runtime.safe_websocket_send(client_id, {"type": "log_update", "log": f"Device {device} GSI burn failed: {error_msg}", "log_type": "error"})
                            continue
                        results.append({"device": device, "success": True, "output": final_output})
                        if has_notification_target(runtime.global_state, client_id):
                            with contextlib.suppress(Exception):
                                await runtime.safe_websocket_send(client_id, {"type": "log_update", "log": f"Device {device} GSI burn complete", "log_type": "success"})
                    else:
                        combined_output = "\n".join(
                            part for part in (final_output, error_output) if part
                        )
                        error_msg = diagnose_gsi_burn_failure(combined_output)
                        results.append({"device": device, "success": False, "error": error_msg,
                                        "output": combined_output, "timed_out": bool(burn_result.timed_out)})
                        if has_notification_target(runtime.global_state, client_id):
                            try:
                                await runtime.safe_websocket_send(client_id, {"type": "log_update", "log": f"Device {device} GSI burn failed: {error_msg}", "log_type": "error"})
                            except Exception:
                                pass

                try:
                    await runtime.release_firmware_devices(client_id, locked_devices)
                except Exception as release_error:
                    logger.warning("[GSI Burn] Failed to release device locks: %s", release_error)

                all_success = all(r["success"] for r in results)
                if all_success:
                    try:
                        runtime.store_notification(client_id, "GSI burn complete", f"Devices: {', '.join(online_devices)}", "success", "firmware", {"devices": online_devices, "results": results})
                    except Exception as notify_error:
                        logger.warning("[GSI Burn] Failed to store success notification: %s", notify_error)
                    # 设备锁已释放，通知前端刷新 ADB 设备状态
                    if has_notification_target(runtime.global_state, client_id):
                        with contextlib.suppress(Exception):
                            await runtime.safe_websocket_send(client_id, {"type": "firmware_burn_complete", "devices": online_devices, "success": True})
                    return JSONResponse(content={"success": True, "message": "GSI burn completed successfully", "results": results})
                else:
                    failed_results = [r for r in results if not r.get("success")]
                    failure_summary = "; ".join(
                        f"{result.get('device')}: {result.get('error')}"
                        for result in failed_results
                    )
                    try:
                        runtime.store_notification(client_id, "GSI burn failed", failure_summary[:300], "error", "firmware", {"devices": online_devices, "results": results})
                    except Exception as notify_error:
                        logger.warning("[GSI Burn] Failed to store failure notification: %s", notify_error)
                    # 烧写经 SSH 在远端主机执行，fastboot 失败属远端操作失败
                    # （错误模型 502），500 保留给未预期的编程错误。
                    message = f"部分设备烧写失败: {failure_summary}"
                    failure = (ApiError.dependency_timeout(message) if any(r.get("timed_out") for r in failed_results)
                               else ApiError.upstream_failure(message))
                    return JSONResponse(status_code=failure.status_code,
                                        content={**failure.envelope(), "results": results})

            except ApiError as api_error:
                # 语义化基础设施错误（如 Worker ADB/Fastboot 探测失败 502）
                # 按全局错误码表返回信封，不落回通用 500。
                try:
                    await runtime.release_firmware_devices(client_id, locked_devices)
                except Exception as release_error:
                    logger.warning("[GSI Burn] Failed to release device locks after error: %s", release_error)
                return api_error.to_response()
            except Exception:
                message = record_internal_error(
                    logger, "GSI 烧写", "GSI burn error"
                )
                try:
                    runtime.store_notification(client_id, "GSI burn error", message[:300], "error", "firmware", {"devices": online_devices})
                except Exception as notify_error:
                    logger.warning("[GSI Burn] Failed to store error notification: %s", notify_error)
                try:
                    await runtime.release_firmware_devices(client_id, locked_devices)
                except Exception as release_error:
                    logger.warning("[GSI Burn] Failed to release device locks after error: %s", release_error)
                return ApiError.internal(message).to_response()

    except ApiError as api_error:
        # 锁获取前的探测步骤（partition_devices_by_flash_state 在远端
        # adb/fastboot 探测失败时抛 502）同样按错误码表原样返回。
        return api_error.to_response()
    except Exception:
        message = record_internal_error(
            logger, "GSI 烧写", "Error in burn_gsi"
        )
        return ApiError.internal(message).to_response()


def diagnose_gsi_burn_failure(output: str) -> str:
    """Convert common fastboot failures into an actionable user-facing message."""
    clean_output = _ANSI_ESCAPE_RE.sub("", output or "").strip()
    lowered = clean_output.lower()

    if (
        "command not available on locked devices" in lowered
        or "download is not allowed on locked devices" in lowered
        or "flashing is not allowed in lock state" in lowered
    ):
        return (
            "设备 Bootloader 自动解锁未成功，仍禁止删除、调整或写入分区。"
            "请确认设备允许 OEM 解锁并检查解锁命令输出。"
        )

    if "partition should be flashed in fastbootd" in lowered:
        return "设备未处于 Fastbootd，无法写入动态分区；请重新进入 Fastbootd 后重试。"

    if "no such file or directory" in lowered or "cannot load" in lowered:
        return "GSI 镜像文件不存在或无法读取，请检查 System/Vendor Boot 镜像路径和权限。"

    if "device " in lowered and " not found" in lowered:
        return "Fastboot 未找到目标设备，请检查 USB 连接、设备序列号和当前 Fastboot/Fastbootd 状态。"

    meaningful_lines = [
        line.strip()
        for line in clean_output.splitlines()
        if line.strip() and not line.strip().startswith("< waiting for")
    ]
    if meaningful_lines:
        return " ".join(meaningful_lines[-3:])[-600:]
    return "GSI 烧写命令执行失败，未返回有效错误信息；请检查设备连接和 Fastboot 状态。"


def upload_gsi_assets(
    *,
    ssh,
    ssh_manager,
    project_root: str,
    suite_dir: str,
) -> tuple[str, str]:
    """Upload run_GSI_Burn.sh + misc.img to the test host.

    Failures raise typed ApiError so the route maps them by semantics:
    missing local assets are a deployment dependency problem (503), SCP and
    chmod failures are remote-infrastructure failures (502).
    """
    local_script = os.path.join(project_root, "scripts/execution", "run_GSI_Burn.sh")
    local_common = os.path.join(project_root, "scripts/execution", "fastboot_common.sh")
    local_misc = os.path.join(project_root, "tools", "misc.img")
    if not os.path.exists(local_script):
        raise ApiError.dependency_unavailable(
            f"GSI burn script not found: {local_script}"
        )
    if not os.path.isfile(local_common):
        raise ApiError.dependency_unavailable(f"Fastboot helper not found: {local_common}")
    if not os.path.exists(local_misc):
        raise ApiError.dependency_unavailable(
            f"Misc image not found: {local_misc}"
        )

    remote_script = os.path.join(suite_dir, "run_GSI_Burn.sh")
    remote_misc = os.path.join(suite_dir, "misc.img")
    try:
        with scp.SCPClient(ssh.get_transport()) as client:
            client.put(local_common, os.path.join(suite_dir, "fastboot_common.sh"))
            client.put(local_script, remote_script)
            client.put(local_misc, remote_misc)
    except Exception as exc:
        message = record_internal_error(logger, "GSI asset upload", "GSI asset upload failed")
        raise ApiError.upstream_failure(
            message, service="scp"
        ) from exc
    chmod_result = ssh_manager.execute_command(
        ssh,
        f"chmod +x {shlex.quote(remote_script)}",
    )
    if not chmod_result.ok:
        raise ApiError.upstream_failure(
            chmod_result.stderr or "Failed to make GSI runner executable",
            service="ssh",
        )
    return remote_script, remote_misc


def prepare_gsi_command(
    *,
    ssh,
    ssh_manager,
    remote_script: str,
    device: str,
    system_img: str,
    misc_img: str,
    vendor_img: str,
    on_transport_reset: Callable[[str, str], None] | None = None,
) -> str:
    def remote_runner(argv: list[str], timeout: int) -> CommandResult:
        return ssh_manager.execute_command(
            ssh,
            shlex.join(argv),
            timeout=timeout,
        )

    prepared = FastbootPreparer(
        remote_runner,
        on_transport_reset=on_transport_reset,
    ).prepare_gsi_fastbootd(device)
    argv = [
        "env",
        "GMS_GSI_DEFER_REBOOT=1",
        remote_script,
        device,
        prepared.oem_argument("unlock"),
        system_img,
        misc_img,
    ]
    if vendor_img:
        argv.extend([vendor_partition(vendor_img), vendor_img])
    return shlex.join(argv)
