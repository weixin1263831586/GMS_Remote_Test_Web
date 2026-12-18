"""Safe batch flashing for devices attached to one Linux Worker."""

from __future__ import annotations

import asyncio
import contextlib
import re
import shlex
import time
from collections.abc import Callable

from features.devices import device_lock_manager, parse_adb_device_states
from foundation.aoa_recovery_policy import format_aoa_recovery_log_line
from foundation.cluster_port import (
    FirmwareRecoveryResult,
    PreparedFirmwareRecovery,
    prepare_local_firmware_recovery,
    run_local_firmware_recovery,
)
from foundation.command_result import remote_work_unconfirmed
from foundation.common_utils import strip_ansi_codes
from foundation.error_model import ApiError
from foundation.networking import is_local_host
from foundation.remote_execution import (
    begin_remote_execution,
    observe_remote_execution,
    public_remote_execution,
)
from foundation.ssh_executor import ssh_executor
from foundation.websocket_registry import has_notification_target

from . import runtime
from .usbip_transport import (
    USB_ACCESS_PENDING,
    wait_for_rockusb_loader_exit,
    wait_for_single_rockusb_loader,
)


def _single_rockusb_location(output: str) -> tuple[str, str] | None:
    """Fail closed on ambiguous, malformed or serial-less extra devices in tool ld."""
    clean = strip_ansi_codes(output)
    count = re.search(r"List of rockusb connected\s*\(\s*(\d+)\s*\)", clean, re.I)
    rows = re.findall(
        r"\bDevNo\s*=\s*\d+[^\r\n]*?\bLocationID\s*=\s*([0-9A-Fa-f]+)\s+Mode\s*=\s*(Loader|Maskrom)\b",
        clean, re.I,
    )
    if not count or count.group(1) != "1" or len(rows) != 1:
        return None
    return rows[0][0], rows[0][1].lower()


async def _wait_erase_location(ssh, tool: str, *, location: str = "",
                               modes: tuple[str, ...] = ("loader", "maskrom"),
                               timeout: float = 30) -> str | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        probe = await asyncio.to_thread(
            runtime.ssh_manager.execute_command, ssh, f"{tool} ld", timeout=8,
        )
        row = _single_rockusb_location(probe.stdout or "") if probe.ok else None
        if row and (not location or row[0] == location) and row[1] in modes:
            return row[0]
        if time.monotonic() >= deadline:
            return None
        await asyncio.sleep(0.5)
    return None


async def _wait_erase_rockusb_exit(ssh, tool: str, *, timeout: float = 180) -> tuple[bool, str]:
    """After MaskROM the serial may disappear; verify the tool's actual enumeration."""
    deadline = time.monotonic() + timeout
    detail = ""
    while time.monotonic() < deadline:
        probe = await asyncio.to_thread(
            runtime.ssh_manager.execute_command, ssh, f"{tool} ld", timeout=8,
        )
        detail = strip_ansi_codes(probe.stdout or probe.stderr or "")
        if probe.ok and re.search(r"List of rockusb connected\s*\(\s*0\s*\)", detail, re.I):
            return True, detail
        if time.monotonic() >= deadline:
            return False, detail
        await asyncio.sleep(2)
    return False, detail


async def run_local_firmware_batch(
    *, ssh, devices: list[str], protocols: dict[str, str], suite_dir: str,
    remote_tool: str, remote_firmware: str, client_id: str,
    authorize: Callable[[], None],
    task_id: str = "",
    task_generation: int | None = None,
    erase_flash: bool = False,
) -> tuple[list[dict], str | None]:
    """Flash local devices safely as a verified batch.

    ``upgrade_tool uf`` has no serial selector. Only one selected device is
    therefore put in Loader at a time; this prevents a second board from being
    reported successful when the tool actually operated on the first loader.
    """
    tool = f"cd {shlex.quote(suite_dir)} && {shlex.quote(remote_tool)}"
    command_prefix = f"{tool} uf "
    if erase_flash and len(devices) != 1:
        raise ApiError.conflict("擦除 Flash 仅支持单台设备")
    results: list[dict] = []
    for device in devices:
        try:
            authorize()
        except ApiError as exc:
            results.append({"device": device, "success": False, "stage": "EXECUTION_LEASE", "error": exc.message})
            break
        lock_status = device_lock_manager.get_lock_status(device) or {}
        claim_id = str(lock_status.get("lease_id") or "")
        claim_gen = lock_status.get("generation")
        source_id = str(lock_status.get("source_id") or "")
        if protocols.get(device) != "rockusb-loader":
            loader_execution = begin_remote_execution(
                "firmware_enter_loader",
                claim_id=claim_id,
                claim_generation=claim_gen,
                task_id=task_id,
                task_generation=task_generation,
                source_id=source_id,
            )
            reboot = await asyncio.to_thread(
                runtime.ssh_manager.execute_command, ssh,
                f"adb -s {shlex.quote(device)} reboot loader", timeout=10,
            )
            loader_execution = observe_remote_execution(loader_execution, reboot)
            if remote_work_unconfirmed(reboot) or not reboot.ok:
                results.append({
                    "device": device, "success": False,
                    "stage": "ENTER_LOADER", "exit_code": reboot.code,
                    "error": (reboot.stderr or reboot.stdout or "").strip(),
                    "retain_lock": remote_work_unconfirmed(reboot),
                    "timed_out": bool(reboot.timed_out),
                    **public_remote_execution(loader_execution),
                })
                break
        ready, detail = await wait_for_single_rockusb_loader(ssh, device)
        if not ready:
            # 协议快照过期场景：快照时设备是 rockusb-loader，执行前已
            # 自行恢复 adb（例如上一轮烧写实际已完成的迟到回报）。此时
            # 卡满 120s 超时只会得到误导性的「唯一 Loader」错误；先复查
            # adb 再定性，让上层能选择直接重试而非排查烧写链路。
            adb_probe = await asyncio.to_thread(
                runtime.ssh_manager.execute_command, ssh, "adb devices", timeout=8,
            )
            if detail == USB_ACCESS_PENDING:
                wait_error = detail
            elif adb_probe.ok and device in parse_adb_device_states(adb_probe.stdout):
                wait_error = (
                    "目标设备未停留在 Loader（已恢复 ADB，"
                    "设备协议快照可能已过期，请刷新设备列表后重试）"
                )
            else:
                wait_error = "未能确认目标设备是唯一 Loader"
            results.append({
                "device": device, "success": False, "stage": "WAIT_LOADER",
                "error": wait_error,
                "loader_output": detail[-1000:],
            })
            break

        # 门禁通过到 ``uf`` 执行之间存在时间窗：共享 Worker 上其他任务
        # 可能在此窗口让第二块板进入 Loader。``upgrade_tool uf`` 无串号
        # 选择器，窗口内出现歧义必须中止而不是赌目标板被选中。
        reverified, reverify_detail = await wait_for_single_rockusb_loader(
            ssh, device, timeout=2, interval=0.2,
        )
        if not reverified:
            results.append({
                "device": device, "success": False, "stage": "RECONFIRM_LOADER",
                "error": reverify_detail if reverify_detail == USB_ACCESS_PENDING else (
                    "Loader 唯一性复核失败：烧写启动前检测到其他设备同时"
                    "处于 Loader，为避免错烧已中止"
                ),
                "loader_output": reverify_detail[-1000:],
            })
            break

        output_buffer: list[str] = []

        async def on_line(
            line: str, log_type: str, *, _device=device, _buffer=output_buffer,
        ) -> None:
            clean = strip_ansi_codes(line).strip()
            if not clean:
                return
            _buffer.append(clean)
            if has_notification_target(runtime.global_state, client_id):
                with contextlib.suppress(Exception):
                    await runtime.safe_websocket_send(client_id, {
                        "type": "log_update", "log": f"[{_device}] {clean}",
                        "log_type": log_type,
                    })

        try:
            authorize()
        except ApiError as exc:
            results.append({"device": device, "success": False, "stage": "EXECUTION_LEASE", "error": exc.message})
            break
        erase_location = None
        if erase_flash:
            # The serial gate establishes the target; ld additionally counts
            # anonymous MaskROM devices and pins the tool's physical LocationID.
            erase_location = await _wait_erase_location(ssh, tool, timeout=2)
            serial_ok, _ = await wait_for_single_rockusb_loader(ssh, device, timeout=2, interval=0.2)
            if not erase_location or not serial_ok or not await _wait_erase_location(
                ssh, tool, location=erase_location, timeout=2,
            ):
                results.append({"device": device, "success": False, "stage": "ERASE_IDENTITY",
                                "error": "无法唯一确认目标 RockUSB LocationID，拒绝擦除"})
                break

            async def erase_stage(
                stage: str, command: str, timeout: int, *,
                _device=device, _claim_id=claim_id, _claim_gen=claim_gen,
                _source_id=source_id, _erase_location=erase_location,
                _buffer=output_buffer,
            ):
                authorize()
                execution = begin_remote_execution(
                    f"firmware_{stage.lower()}", claim_id=_claim_id,
                    claim_generation=_claim_gen, task_id=task_id,
                    task_generation=task_generation, source_id=_source_id,
                )
                await on_line(f"{stage}: {_device} / LocationID={_erase_location}", "info")
                _buffer.clear()
                result = await ssh_executor.run_stream(
                    ssh, command, on_line, timeout=timeout, get_pty=True,
                )
                execution = observe_remote_execution(execution, result)
                diagnostic = "\n".join([*_buffer, result.stdout or "", result.stderr or ""])
                if (remote_work_unconfirmed(result) or result.code != 0
                        or (stage == "ERASE_FLASH" and not re.search(
                            r"erase\s*flash\s*(?:ok|success(?:ful(?:ly)?)?)\b",
                            diagnostic, re.I))):
                    return {"device": _device, "success": False, "stage": stage,
                            "error": diagnostic[-20000:] or "未确认操作成功",
                            "retain_lock": remote_work_unconfirmed(result),
                            "timed_out": bool(result.timed_out),
                            **public_remote_execution(execution)}
                return None

            selected = f"{tool} -s {shlex.quote(erase_location)}"
            try:
                maskrom = await _wait_erase_location(
                    ssh, tool, location=erase_location, modes=("maskrom",), timeout=0,
                )
                failure = None if maskrom else await erase_stage(
                    "ENTER_MASKROM", f"{selected} rd 3", 30,
                )
                if failure:
                    results.append(failure)
                    break
                if not await _wait_erase_location(
                    ssh, tool, location=erase_location, modes=("maskrom",),
                ):
                    results.append({"device": device, "success": False, "stage": "WAIT_MASKROM",
                                    "error": "未确认原 LocationID 已进入 MaskROM，拒绝擦除"})
                    break
                failure = await erase_stage(
                    "ERASE_FLASH", f"{selected} ef {shlex.quote(remote_firmware)}", 600,
                )
                if failure:
                    results.append(failure)
                    break
                if not await _wait_erase_location(ssh, tool, location=erase_location):
                    results.append({"device": device, "success": False, "stage": "VERIFY_ERASE",
                                    "error": "擦除后原 LocationID 未恢复，禁止继续烧写"})
                    break
                authorize()
            except ApiError as exc:
                results.append({"device": device, "success": False, "stage": "EXECUTION_LEASE",
                                "error": exc.message})
                break
            output_buffer.clear()
        burn_execution = begin_remote_execution(
            "firmware_burn",
            claim_id=claim_id,
            claim_generation=claim_gen,
            task_id=task_id,
            task_generation=task_generation,
            source_id=source_id,
        )
        burn = await ssh_executor.run_stream(
            ssh, (f"{tool} -s {shlex.quote(erase_location)} uf " if erase_location else command_prefix)
            + shlex.quote(remote_firmware), on_line,
            timeout=1800, get_pty=True,
        )
        burn_execution = observe_remote_execution(burn_execution, burn)
        output = "\n".join(output_buffer)
        if (remote_work_unconfirmed(burn) or burn.code != 0
                or (erase_flash and not re.search(r"upgrade\s*firmware\s*(?:ok|success(?:ful(?:ly)?)?)\b",
                    "\n".join([output, burn.stdout or "", burn.stderr or ""]), re.I))):
            results.append({
                "device": device, "success": False, "stage": "FLASHING",
                "exit_code": burn.code,
                "error": (output or burn.stderr or "未确认固件烧写成功")[-20000:],
                "retain_lock": remote_work_unconfirmed(burn),
                "timed_out": bool(burn.timed_out),
                **public_remote_execution(burn_execution),
            })
            break
        if erase_flash:
            exited_loader, loader_detail = await _wait_erase_rockusb_exit(ssh, tool)
        else:
            exited_loader, loader_detail = await wait_for_rockusb_loader_exit(
                ssh, device, timeout=180, interval=2,
            )
        if not exited_loader:
            results.append({
                "device": device, "success": False, "stage": "VERIFY",
                "exit_code": burn.code,
                "error": "烧写命令返回成功但设备仍停留在 Loader",
                "loader_output": loader_detail[-1000:],
                "output": output[-20000:],
            })
            break
        results.append({
            "device": device, "success": True, "stage": "SUCCEEDED",
            "exit_code": burn.code, "output": output[-20000:],
            **({"erase_flash": True, "erase_verified": True} if erase_flash else {}),
            **public_remote_execution(burn_execution),
        })

    completed = {str(item.get("device")) for item in results}
    for device in devices:
        if device not in completed:
            results.append({
                "device": device, "success": False, "stage": "SKIPPED",
                "error": "previous device failed",
            })
    failed = next((item for item in results if not item["success"]), None)
    return results, (failed.get("error") if failed else None)


def prepare_recovery(request, form, client_id, devices, config, *, source_id: str) -> PreparedFirmwareRecovery | None:
    profile_id = str(form.get("aoa_profile_id") or "").strip()
    if not profile_id:
        return None
    if not is_local_host(runtime.config_manager.get_ubuntu_host(config)):
        raise ApiError.conflict("烧写后 AOA 恢复请使用设备所在 Worker 的烧写入口")
    return prepare_local_firmware_recovery(
        request, client_id, devices, profile_id, form.get("aoa_boot_wait_seconds", 60), source_id=source_id)


async def recover_after_burn(prepared: PreparedFirmwareRecovery, client_id: str, results: list) -> FirmwareRecoveryResult:
    loop = asyncio.get_running_loop()

    async def emit(line: str):
        await runtime.safe_websocket_send(client_id, {
            "type": "log_update", "log_type": "info",
            "log": line,
        })

    def report(event):
        line = format_aoa_recovery_log_line(event)
        if line:
            asyncio.run_coroutine_threadsafe(emit(line), loop)

    try:
        recovery = await run_local_firmware_recovery(prepared, report)
    except Exception as exc:
        recovery = {"success": False, "error": str(exc), "reconcile_required": True,
                    "replay_completed": False}
    replayed = bool(recovery.get("replay_completed") or
                    (recovery.get("result") or {}).get("replay_completed"))
    results[0].update({"flash_success": True, "aoa_recovery": recovery,
                       "stage": "ADB_READY" if recovery["success"]
                       else ("REPLAY_DONE_ADB_UNAVAILABLE" if replayed
                             else "AOA_RECOVERY_FAILED")})
    if recovery["success"]:
        return recovery
    if replayed:
        detail = (f"固件烧写与 AOA 回放均已完成，但 ADB 恢复未确认：{recovery['error']}。"
                  "输入已生效，无需重新烧写或回放；请重启设备或人工确认 USB 调试后重新验证 ADB")
    else:
        detail = (f"固件烧写已完成，AOA 恢复失败：{recovery['error']}。"
                  "请检查设备并单独调试 AOA，无需重新烧写；若显示 unauthorized，请在设备上确认允许 USB 调试")
    results[0]["success"] = False
    results[0]["error"] = detail
    await runtime.safe_websocket_send(client_id, {
        "type": "firmware_burn_complete", "devices": [prepared["device_id"]],
        "success": False, "flash_success": True, "error": detail, "results": results})
    runtime.store_notification(client_id, "固件已烧写，AOA 恢复未完成", detail[:500],
                               "error", "firmware", {"results": results})
    return {**recovery, "error": detail}
