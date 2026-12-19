"""GSI firmware burning for Ubuntu test hosts."""
from __future__ import annotations

import contextlib
import logging
import os
import re
import shlex
from collections.abc import Callable

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from features.auth import principal_actor_id, require_elevated_admin_when_auth_required
from features.devices import device_fencing_owner_id, device_lock_manager
from features.test_execution import get_default_suites_path
from foundation.command_result import CommandResult, remote_work_unconfirmed
from foundation.common_utils import strip_ansi_codes
from foundation.error_model import ApiError, record_internal_error
from foundation.fastboot_workflow import FastbootPreparer, vendor_partition
from foundation.remote_execution import (
    begin_remote_execution,
    observe_remote_execution,
    public_remote_execution,
)
from foundation.responses import error_response
from foundation.ssh_connection import sftp_session
from foundation.ssh_executor import ssh_executor
from foundation.task_lifecycle import TaskResourceScope
from foundation.tasks import run_owned_task, run_owned_thread
from foundation.websocket_registry import has_notification_target

from . import runtime, task_contract
from .api_helpers import DeviceClaimKeepalive as _DeviceClaimKeepalive
from .api_helpers import (
    adb_proxy_devices as _adb_proxy_devices,
)
from .api_helpers import lock_burn_devices as _lock_devices
from .api_helpers import (
    normalize_firmware_devices as _normalize_firmware_devices,
)
from .api_helpers import (
    resolve_gsi_remote_image as _resolve_gsi_remote_image,
)
from .upload_transport import transfer_timeout_seconds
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
def _gsi_remote_fields(burn_execution, reboot_execution=None) -> dict[str, str]:
    """Keep the burn id and surface an unconfirmed reboot ahead of a later exit."""
    fields = public_remote_execution(burn_execution)
    if reboot_execution is None:
        return fields
    reboot_fields = public_remote_execution(reboot_execution)
    confirmation = reboot_fields["remote_confirmation"]
    if fields["remote_confirmation"] == "unconfirmed":
        confirmation = "unconfirmed"
    return {
        "execution_id": burn_execution.execution_id,
        "reboot_execution_id": reboot_execution.execution_id,
        "remote_confirmation": confirmation,
    }


class GSIBurnRequest(BaseModel):
    devices: list[str] = Field(default_factory=list, description="设备序列号列表")
    script_path: str = Field("", description="测试主机上的 GSI 烧写脚本路径")
    system_img: str = Field("", description="System 镜像路径")
    vendor_img: str = Field("", description="Boot / Vendor Boot 镜像路径")
    gki: bool | None = Field(None, description="GKI 模式；true 烧写 vendor_boot，false 烧写 boot，省略兼容旧调用")
    aoa_profile_id: str = ""
    aoa_boot_wait_seconds: int = 60


@router.post("/api/burn/gsi")
async def burn_gsi(
    req: GSIBurnRequest,
    request: Request,
    _admin=Depends(require_elevated_admin_when_auth_required),
):
    """Finish an accepted burn even if its HTTP response is abandoned."""
    return await run_owned_task(_burn_gsi(req, request))


async def _burn_gsi(req: GSIBurnRequest, request: Request):
    # 烧写作业记录（归属/状态/终态）与固件烧写共用同一个任务种类：
    # GSI 同样是重写设备分区、可能无法确认远端退出的破坏性操作。
    if req.aoa_profile_id:
        return ApiError.conflict("传统 SSH GSI 烧写不支持可信 AOA 接续；请选择已升级的 Worker 或 ATS").to_response()
    burn = None
    results: list[dict] = []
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
                "At least one of system image or boot/vendor boot image is required"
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
            online_devices, offline_devices = await run_owned_thread(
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

            lock_owner_id = device_fencing_owner_id(request)
            burn = task_contract.BurnTask(
                lock_owner_id, actor_id=principal_actor_id(request),
                devices=online_devices, firmware=system_img or vendor_img,
            )
            claim_source_id = f"firmware:{burn.execution_id}"
            locked_devices, lock_err = await _lock_devices(
                request, lock_owner_id, online_devices, source_id=claim_source_id,
            )
            if lock_err:
                return lock_err
            claim_keepalive = _DeviceClaimKeepalive(lock_owner_id, locked_devices, source_id=claim_source_id)

            # Devices whose remote fastboot exit was not observed stay locked
            # until the claim TTL. Closing the SSH channel is not confirmation.
            retained_devices: set[str] = set()
            cleanup = TaskResourceScope("gsi-burn")
            cleanup.defer_async(
                "device locks",
                lambda: runtime.release_firmware_devices(
                    lock_owner_id, [device for device in locked_devices if device not in retained_devices],
                    source_id=claim_keepalive.source_id, anchors=claim_keepalive.anchors,
                ),
            )

            async def release_locks():
                if not cleanup.released:
                    for step, error in await cleanup.release_async():
                        logger.warning("[GSI Burn] Failed to release %s: %s", step, error)

            try:
                burn.start()
                await burn.start_heartbeat()
                claim_keepalive.start()
                # Every physical step re-checks the burn lease and the device
                # claim; losing either aborts before the next device write.
                def _authorize_step() -> None:
                    burn.check_execution()
                    claim_keepalive.authorize()
                # USB/IP 设备在 ADB→Fastboot→Fastbootd 切换时会重新枚举 USB 身份；
                # 与固件路径一致先做 AutoBind 预检，保证物理 BUSID 可被自动共享。
                _usbip_flash_routes, usbip_route_error = (
                    await _prepare_usbip_firmware_routes(online_devices)
                )
                if usbip_route_error:
                    return error_response(usbip_route_error, status_code=409)

                gms_suite_dir = get_default_suites_path(config)
                # upload_gsi_assets 失败直接抛 ApiError（本地资产缺失 503 /
                # SCP、chmod 失败 502），由公共作用域统一释放设备锁，
                # ApiError 按错误码表返回信封。
                remote_script, resolved_misc = await run_owned_thread(
                    upload_gsi_assets,
                    ssh=ssh,
                    ssh_manager=runtime.ssh_manager,
                    project_root=str(runtime.project_root),
                    suite_dir=gms_suite_dir,
                )

                resolved_system = ""
                if system_img:
                    resolved_system, system_error = await run_owned_thread(
                        _resolve_gsi_remote_image,
                        ssh,
                        gms_suite_dir,
                        system_img,
                        "System image",
                    )
                    if system_error:
                        return ApiError.not_found(system_error).to_response()

                remote_vendor = ""
                if vendor_img:
                    resolved_vendor, vendor_error = await run_owned_thread(
                        _resolve_gsi_remote_image,
                        ssh,
                        gms_suite_dir,
                        vendor_img,
                        "Boot/Vendor boot image",
                    )
                    if vendor_error:
                        return ApiError.not_found(vendor_error).to_response()
                    remote_vendor = resolved_vendor or ""

                if has_notification_target(runtime.global_state, client_id):
                    with contextlib.suppress(Exception):
                        await runtime.safe_websocket_send(client_id, {"type": "log_update", "log": f"Starting GSI burn for {len(online_devices)} devices...", "log_type": "info"})

                burn.mark(task_contract.FLASHING)
                for device in online_devices:
                    if has_notification_target(runtime.global_state, client_id):
                        with contextlib.suppress(Exception):
                            await runtime.safe_websocket_send(client_id, {"type": "log_update", "log": f"Burning device: {device}", "log_type": "info"})

                    _authorize_step()
                    try:
                        burn_cmd = await run_owned_thread(
                            prepare_gsi_command,
                            ssh=ssh,
                            ssh_manager=runtime.ssh_manager,
                            remote_script=remote_script,
                            device=device,
                            system_img=resolved_system,
                            misc_img=resolved_misc,
                            vendor_img=remote_vendor,
                            gki=req.gki,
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
                    lock_status = device_lock_manager.get_lock_status(device) or {}
                    claim_id = str(lock_status.get("lease_id") or "")
                    claim_gen = lock_status.get("generation")
                    source_id = claim_source_id
                    burn_execution = begin_remote_execution(
                        "gsi_burn",
                        claim_id=claim_id,
                        claim_generation=claim_gen,
                        task_id=burn.execution_id,
                        task_generation=burn.task_generation,
                        source_id=source_id,
                    )
                    _authorize_step()
                    burn_result = await ssh_executor.run_stream(
                        ssh, burn_cmd, _forward_burn_log,
                        timeout=600, get_pty=True,
                    )
                    burn_execution = observe_remote_execution(burn_execution, burn_result)
                    remote_fields = public_remote_execution(burn_execution)
                    if remote_work_unconfirmed(burn_result):
                        retained_devices.add(device)
                    final_output = burn_result.stdout
                    error_output = burn_result.stderr
                    exit_status = burn_result.code

                    if exit_status == 0:
                        _authorize_step()
                        reboot_execution = begin_remote_execution(
                            "gsi_reboot",
                            claim_id=claim_id,
                            claim_generation=claim_gen,
                            task_id=burn.execution_id,
                            task_generation=burn.task_generation,
                            source_id=source_id,
                        )
                        reboot_result = await run_owned_thread(
                            runtime.ssh_manager.execute_command,
                            ssh,
                            f"fastboot -s {shlex.quote(device)} reboot",
                            timeout=30,
                        )
                        # Schedule even if fastboot reports a transport race:
                        # the device may already have accepted the reboot.
                        _schedule_usbip_mode_reconnect(device, "adb")
                        reboot_execution = observe_remote_execution(reboot_execution, reboot_result)
                        remote_fields = _gsi_remote_fields(burn_execution, reboot_execution)
                        if remote_work_unconfirmed(reboot_result):
                            retained_devices.add(device)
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
                                **remote_fields,
                            })
                            if has_notification_target(runtime.global_state, client_id):
                                with contextlib.suppress(Exception):
                                    await runtime.safe_websocket_send(client_id, {"type": "log_update", "log": f"Device {device} GSI burn failed: {error_msg}", "log_type": "error"})
                            continue
                        results.append({
                            "device": device, "success": True, "output": final_output, **remote_fields,
                        })
                        if has_notification_target(runtime.global_state, client_id):
                            with contextlib.suppress(Exception):
                                await runtime.safe_websocket_send(client_id, {"type": "log_update", "log": f"Device {device} GSI burn complete", "log_type": "success"})
                    else:
                        combined_output = "\n".join(
                            part for part in (final_output, error_output) if part
                        )
                        error_msg = diagnose_gsi_burn_failure(combined_output)
                        results.append({"device": device, "success": False, "error": error_msg,
                                        "output": combined_output, "timed_out": bool(burn_result.timed_out),
                                        **remote_fields})
                        if has_notification_target(runtime.global_state, client_id):
                            try:
                                await runtime.safe_websocket_send(client_id, {"type": "log_update", "log": f"Device {device} GSI burn failed: {error_msg}", "log_type": "error"})
                            except Exception:
                                pass

                all_success = bool(results) and all(r["success"] for r in results)
                if burn is not None:
                    await burn.stop_heartbeat()
                    burn.close(results, succeeded=all_success)
                await release_locks()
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
                return api_error.to_response()
            except Exception:
                message = record_internal_error(
                    logger, "GSI 烧写", "GSI burn error"
                )
                try:
                    runtime.store_notification(client_id, "GSI burn error", message[:300], "error", "firmware", {"devices": online_devices})
                except Exception as notify_error:
                    logger.warning("[GSI Burn] Failed to store error notification: %s", notify_error)
                return ApiError.internal(message).to_response()
            finally:
                if claim_keepalive is not None:
                    await claim_keepalive.stop()
                if burn is not None:
                    await burn.stop_heartbeat()
                    burn.close(results, succeeded=False)
                await release_locks()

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
    clean_output = strip_ansi_codes(output).strip()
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
        return "GSI 镜像文件不存在或无法读取，请检查 System/Boot/Vendor Boot 镜像路径和权限。"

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
    missing local assets are a deployment dependency problem (503), SFTP and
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
        with sftp_session(ssh, timeout=transfer_timeout_seconds(), bulk=True) as sftp:
            sftp.put(local_common, os.path.join(suite_dir, "fastboot_common.sh"), confirm=True)
            sftp.put(local_script, remote_script, confirm=True)
            sftp.put(local_misc, remote_misc, confirm=True)
    except Exception as exc:
        message = record_internal_error(logger, "GSI asset upload", "GSI asset upload failed")
        raise ApiError.upstream_failure(
            message, service="sftp"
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
    gki: bool | None = None,
    on_transport_reset: Callable[[str, str], None] | None = None,
) -> str:
    def remote_runner(argv: list[str], timeout: int) -> CommandResult:
        return ssh_manager.execute_command(
            ssh,
            shlex.join(argv),
            timeout=timeout,
        )

    partition = vendor_partition(vendor_img, gki=gki) if vendor_img else ""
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
        argv.extend([partition, vendor_img])
    return shlex.join(argv)
