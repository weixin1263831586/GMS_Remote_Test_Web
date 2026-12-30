"""Safe batch flashing for devices attached to one Linux Worker."""

from __future__ import annotations

import asyncio
import contextlib
import shlex
import time
from collections.abc import Callable

from features.devices import device_lock_manager, parse_adb_device_states
from foundation.aoa.recovery_policy import (
    classify_post_burn_aoa_stage,
    format_aoa_recovery_log_line,
    format_post_burn_aoa_failure,
)
from foundation.devices.execution_channel import is_local_execution_channel
from foundation.devices.firmware_flash_policy import (
    confirm_upgrade_tool_stage_output,
    is_rockusb_ld_empty,
    parse_single_rockusb_location,
    resolve_rockusb_target_location,
)
from foundation.net.remote_execution import (
    begin_remote_execution,
    observe_remote_execution,
    public_remote_execution,
)
from foundation.net.websocket_registry import has_notification_target
from foundation.ports.cluster import (
    FirmwareRecoveryResult,
    PreparedFirmwareRecovery,
    prepare_local_firmware_recovery,
    run_local_firmware_recovery,
)
from foundation.proc.command_result import remote_work_unconfirmed
from foundation.ssh_runtime.executor import ssh_executor
from foundation.task_runtime.tasks import poll_until_async
from foundation.tradefed.common_utils import strip_ansi_codes
from foundation.web.error_model import ApiError

from . import runtime
from .usbip_transport import (
    USB_ACCESS_PENDING,
    wait_for_rockusb_loader_exit,
    wait_for_single_rockusb_loader,
)


_single_rockusb_location = parse_single_rockusb_location


async def _wait_erase_location(ssh, tool: str, *, location: str = "",
                               modes: tuple[str, ...] = ("loader", "maskrom"),
                               timeout: float = 30) -> str | None:
    async def _probe() -> tuple[bool, str | None]:
        probe = await asyncio.to_thread(
            runtime.ssh_manager.execute_command, ssh, f"{tool} ld", timeout=8,
        )
        row = _single_rockusb_location(probe.stdout or "") if probe.ok else None
        if row and (not location or row[0] == location) and row[1] in modes:
            return True, row[0]
        return False, None

    ready, matched = await poll_until_async(_probe, timeout=timeout, interval=0.5)
    return matched if ready else None


async def _wait_erase_rockusb_exit(ssh, tool: str, *, timeout: float = 180) -> tuple[bool, str]:
    """After MaskROM the serial may disappear; verify the tool's actual enumeration."""
    deadline = time.monotonic() + timeout
    detail = ""
    while time.monotonic() < deadline:
        probe = await asyncio.to_thread(
            runtime.ssh_manager.execute_command, ssh, f"{tool} ld", timeout=8,
        )
        detail = strip_ansi_codes(probe.stdout or probe.stderr or "")
        if probe.ok and is_rockusb_ld_empty(detail):
            return True, detail
        if time.monotonic() >= deadline:
            return False, detail
        await asyncio.sleep(2)
    return False, detail


async def _wait_parallel_rockusb_location(
    ssh, tool: str, device: str, *, timeout: float = 90, interval: float = 1.5,
) -> tuple[bool, str | None, str]:
    """Poll ``upgrade_tool ld`` until ``device`` uniquely resolves a LocationID."""
    last_output = ""
    fatal_error = ""

    async def _probe() -> tuple[bool, str | None]:
        nonlocal last_output, fatal_error
        probe = await asyncio.to_thread(
            runtime.ssh_manager.execute_command, ssh, f"{tool} ld", timeout=8,
        )
        last_output = strip_ansi_codes(probe.stdout or probe.stderr or "").strip()
        if not probe.ok:
            return False, None
        ready, location_id, fatal_ambiguity = resolve_rockusb_target_location(
            probe.stdout or "", serial=device, require_explicit_identity=True,
        )
        if fatal_ambiguity:
            fatal_error = (
                f"多设备并行烧写需要 upgrade_tool ld 输出 SerialNo 以精确绑定 LocationID，"
                f"当前列表存在歧义（已 fail-closed 中止）: {last_output[-400:]}"
            )
            return True, None
        if ready and location_id:
            return True, location_id
        return False, None

    ok, location_id = await poll_until_async(_probe, timeout=timeout, interval=interval)
    if fatal_error:
        return False, None, fatal_error
    if ok and location_id:
        return True, location_id, last_output
    return False, None, last_output


async def _run_parallel_local_firmware_batch(
    *, ssh, devices: list[str], protocols: dict[str, str], suite_dir: str,
    remote_tool: str, remote_firmware: str, client_id: str,
    authorize: Callable[[], None],
    task_id: str = "",
    task_generation: int | None = None,
    max_concurrency: int = 4,
) -> tuple[list[dict], str | None]:
    """Flash multiple local USB devices concurrently using ``upgrade_tool -s <LocationID>``."""
    from foundation.devices.usb_classification import (
        is_maskrom_synthetic_id,
        rockusb_flash_guard,
    )

    tool = f"cd {shlex.quote(suite_dir)} && {shlex.quote(remote_tool)}"
    sem = asyncio.Semaphore(max(1, min(max_concurrency, len(devices))))

    async def _enter_loader(device: str) -> dict | None:
        try:
            authorize()
        except ApiError as exc:
            return {"device": device, "success": False, "stage": "EXECUTION_LEASE", "error": exc.message}
        is_maskrom = is_maskrom_synthetic_id(device) or protocols.get(device) == "rockusb-maskrom"
        if is_maskrom or protocols.get(device) == "rockusb-loader":
            return None
        lock_status = device_lock_manager.get_lock_status(device) or {}
        loader_execution = begin_remote_execution(
            "firmware_enter_loader",
            claim_id=str(lock_status.get("lease_id") or ""),
            claim_generation=lock_status.get("generation"),
            task_id=task_id,
            task_generation=task_generation,
            source_id=str(lock_status.get("source_id") or ""),
        )
        reboot = await asyncio.to_thread(
            runtime.ssh_manager.execute_command, ssh,
            f"adb -s {shlex.quote(device)} reboot loader", timeout=10,
        )
        loader_execution = observe_remote_execution(loader_execution, reboot)
        if remote_work_unconfirmed(reboot) or not reboot.ok:
            return {
                "device": device, "success": False,
                "stage": "ENTER_LOADER", "exit_code": reboot.code,
                "error": (reboot.stderr or reboot.stdout or "").strip(),
                "retain_lock": remote_work_unconfirmed(reboot),
                "timed_out": bool(reboot.timed_out),
                **public_remote_execution(loader_execution),
            }
        return None

    async def _flash_one(device: str, enter_failure: dict | None) -> dict:
        if enter_failure is not None:
            return enter_failure
        async with sem:
            try:
                authorize()
            except ApiError as exc:
                return {"device": device, "success": False, "stage": "EXECUTION_LEASE", "error": exc.message}
            is_maskrom = is_maskrom_synthetic_id(device) or protocols.get(device) == "rockusb-maskrom"
            ready, location_id, detail = await _wait_parallel_rockusb_location(ssh, tool, device)
            if not ready or not location_id:
                return {
                    "device": device, "success": False, "stage": "WAIT_LOADER",
                    "error": detail or f"未能解析设备 {device} 的唯一 RockUSB LocationID，已中止烧写",
                    "loader_output": detail[-1000:],
                }
            lock_status = device_lock_manager.get_lock_status(device) or {}
            output_buffer: list[str] = []

            async def on_line(
                line: str, log_type: str, *, _device=device, _buffer=output_buffer,
            ) -> None:
                clean = strip_ansi_codes(line).strip()
                if not clean:
                    return
                _buffer.append(clean)
                if runtime.global_state is not None and has_notification_target(runtime.global_state, client_id):
                    with contextlib.suppress(Exception):
                        await runtime.safe_websocket_send(client_id, {
                            "type": "log_update", "log": f"[{_device}] {clean}",
                            "log_type": log_type,
                        })

            try:
                authorize()
            except ApiError as exc:
                return {"device": device, "success": False, "stage": "EXECUTION_LEASE", "error": exc.message}

            await on_line(f"LocationID={location_id} 已锁定，开始并行烧写固件", "info")
            burn_execution = begin_remote_execution(
                "firmware_burn",
                claim_id=str(lock_status.get("lease_id") or ""),
                claim_generation=lock_status.get("generation"),
                task_id=task_id,
                task_generation=task_generation,
                source_id=str(lock_status.get("source_id") or ""),
            )
            burn = await ssh_executor.run_stream(
                ssh, f"{tool} -s {shlex.quote(location_id)} uf {shlex.quote(remote_firmware)}",
                on_line, timeout=1800, get_pty=True,
            )
            burn_execution = observe_remote_execution(burn_execution, burn)
            output = "\n".join(output_buffer)
            if remote_work_unconfirmed(burn) or burn.code != 0:
                return {
                    "device": device, "location_id": location_id, "success": False,
                    "stage": "FLASHING", "exit_code": burn.code,
                    "error": (output or burn.stderr or "未确认固件烧写成功")[-20000:],
                    "retain_lock": remote_work_unconfirmed(burn),
                    "timed_out": bool(burn.timed_out),
                    **public_remote_execution(burn_execution),
                }
            if not is_maskrom:
                exited_loader, loader_detail = await wait_for_rockusb_loader_exit(
                    ssh, device, timeout=180, interval=2,
                )
                if not exited_loader:
                    return {
                        "device": device, "location_id": location_id, "success": False,
                        "stage": "VERIFY", "exit_code": burn.code,
                        "error": "烧写命令返回成功但设备仍停留在 Loader",
                        "loader_output": loader_detail[-1000:],
                        "output": output[-20000:],
                    }
            return {
                "device": device, "location_id": location_id, "success": True,
                "stage": "SUCCEEDED", "exit_code": burn.code,
                "output": output[-20000:],
                **public_remote_execution(burn_execution),
            }

    with rockusb_flash_guard():
        enter_failures = await asyncio.gather(*(_enter_loader(dev) for dev in devices))
        results = list(await asyncio.gather(
            *(_flash_one(dev, fail) for dev, fail in zip(devices, enter_failures))
        ))

    failed = [item for item in results if not item.get("success")]
    error_summary = "; ".join(
        f"[{item['device']}] {item.get('error') or 'burn failed'}" for item in failed
    ) if failed else None
    return results, error_summary


async def run_local_firmware_batch(
    *, ssh, devices: list[str], protocols: dict[str, str], suite_dir: str,
    remote_tool: str, remote_firmware: str, client_id: str,
    authorize: Callable[[], None],
    task_id: str = "",
    task_generation: int | None = None,
    erase_flash: bool = False,
    parallel: bool = False,
) -> tuple[list[dict], str | None]:
    """Flash local devices safely as a verified batch.

    When ``parallel=True`` and multiple devices are selected (without erase),
    dispatches concurrent ``upgrade_tool -s <LocationID> uf`` streams after
    uniquely disambiguating each target's RockUSB ``LocationID`` via ``ld``.
    Otherwise runs ``serial-per-device`` for single-device or legacy callers.
    """
    if parallel and len(devices) > 1 and not erase_flash:
        return await _run_parallel_local_firmware_batch(
            ssh=ssh, devices=devices, protocols=protocols, suite_dir=suite_dir,
            remote_tool=remote_tool, remote_firmware=remote_firmware,
            client_id=client_id, authorize=authorize, task_id=task_id,
            task_generation=task_generation,
        )
    from foundation.devices.usb_classification import (
        is_maskrom_synthetic_id,
        parse_maskrom_synthetic_id,
        rockusb_flash_guard,
    )

    tool = f"cd {shlex.quote(suite_dir)} && {shlex.quote(remote_tool)}"
    command_prefix = f"{tool} uf "
    if erase_flash and len(devices) != 1:
        raise ApiError.conflict("擦除 Flash 仅支持单台设备")
    results: list[dict] = []
    with rockusb_flash_guard():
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
            is_maskrom = is_maskrom_synthetic_id(device) or protocols.get(device) == "rockusb-maskrom"
            target_location: str | None = None
            if not is_maskrom and protocols.get(device) != "rockusb-loader":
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
            if is_maskrom:
                parsed_loc = parse_maskrom_synthetic_id(device)
                expected_loc = parsed_loc if parsed_loc and "-" not in parsed_loc else None
                target_location = await _wait_erase_location(
                    ssh, tool, location=expected_loc, modes=("maskrom",), timeout=10,
                )
                if not target_location:
                    results.append({
                        "device": device, "success": False, "stage": "WAIT_LOADER",
                        "error": "未能确认目标 MaskROM 设备 LocationID（多台或已断开），已中止烧写",
                    })
                    break
            else:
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
            erase_location = target_location
            if erase_flash:
                # The serial gate establishes the target; ld additionally counts
                # anonymous MaskROM devices and pins the tool's physical LocationID.
                erase_location = await _wait_erase_location(
                    ssh, tool, location=target_location, timeout=2,
                )
                serial_ok = True if is_maskrom else (
                    await wait_for_single_rockusb_loader(ssh, device, timeout=2, interval=0.2)
                )[0]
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
                            or (stage == "ERASE_FLASH"
                                and not confirm_upgrade_tool_stage_output("ERASE_FLASH", diagnostic))):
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
                    or (erase_flash and not confirm_upgrade_tool_stage_output(
                        "UPGRADE_FIRMWARE",
                        "\n".join([output, burn.stdout or "", burn.stderr or ""])))):
                results.append({
                    "device": device, "success": False, "stage": "FLASHING",
                    "exit_code": burn.code,
                    "error": (output or burn.stderr or "未确认固件烧写成功")[-20000:],
                    "retain_lock": remote_work_unconfirmed(burn),
                    "timed_out": bool(burn.timed_out),
                    **public_remote_execution(burn_execution),
                })
                break
            if erase_flash or is_maskrom:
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
    if not is_local_execution_channel(host=runtime.config_manager.get_ubuntu_host(config)):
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

    flashed_devices: list[str] | None = None
    if prepared.get("batch") or len(results) > 1:
        flashed_devices = [
            str(row.get("device") or "")
            for row in results
            if row.get("success") is True and row.get("device")
        ]
        if not flashed_devices:
            return {
                "success": False,
                "error": "无烧写成功设备，跳过 AOA 恢复",
                "reconcile_required": False,
                "reconcile_devices": [],
                "replay_completed": False,
            }

    try:
        recovery = (
            await run_local_firmware_recovery(prepared, report, target_devices=flashed_devices)
            if flashed_devices is not None
            else await run_local_firmware_recovery(prepared, report)
        )
    except Exception as exc:
        recovery = {"success": False, "error": str(exc), "reconcile_required": True,
                    "replay_completed": False}
    if prepared.get("batch") or len(results) > 1:
        per_aoa = ((recovery.get("result") or {}).get("results") or {}) if isinstance(recovery.get("result"), dict) else {}
        reconcile_devices: list[str] = list(recovery.get("reconcile_devices") or [])
        errors: list[str] = []
        for row in results:
            if not row.get("success"):
                continue
            serial = str(row.get("device") or "").split(":", 1)[-1]
            dev_aoa = per_aoa.get(serial) or per_aoa.get(row.get("device")) or recovery
            dev_ok = dev_aoa.get("success") is True and dev_aoa.get("adb_recovered", recovery.get("success")) is True
            stage, replayed = classify_post_burn_aoa_stage({**dev_aoa, "success": dev_ok})
            row.update({"flash_success": True, "aoa_recovery": dev_aoa, "stage": stage})
            if not dev_ok:
                detail = format_post_burn_aoa_failure(
                    str(dev_aoa.get("error") or recovery.get("error") or "AOA recovery failed"),
                    replay_completed=replayed,
                )
                row["success"] = False
                row["error"] = detail
                errors.append(f"[{serial}] {detail}")
                if dev_aoa.get("reconcile_required") and serial not in reconcile_devices:
                    reconcile_devices.append(serial)
        if recovery.get("success") and not errors:
            return {**recovery, "reconcile_devices": []}
        combined = "; ".join(errors) or str(recovery.get("error") or "部分设备 AOA 恢复未完成")
        await runtime.safe_websocket_send(client_id, {
            "type": "firmware_burn_complete",
            "devices": list(prepared.get("devices") or [r.get("device") for r in results]),
            "success": False, "flash_success": True, "error": combined, "results": results,
        })
        runtime.store_notification(client_id, "固件已烧写，部分设备 AOA 恢复未完成", combined[:500],
                                   "error", "firmware", {"results": results})
        return {**recovery, "success": False, "error": combined,
                "reconcile_required": bool(reconcile_devices) or bool(recovery.get("reconcile_required")),
                "reconcile_devices": sorted(set(reconcile_devices))}
    stage, replayed = classify_post_burn_aoa_stage(recovery)
    results[0].update({"flash_success": True, "aoa_recovery": recovery, "stage": stage})
    if recovery["success"]:
        return recovery
    detail = format_post_burn_aoa_failure(recovery["error"], replay_completed=replayed)
    results[0]["success"] = False
    results[0]["error"] = detail
    await runtime.safe_websocket_send(client_id, {
        "type": "firmware_burn_complete", "devices": [prepared["device_id"]],
        "success": False, "flash_success": True, "error": detail, "results": results})
    runtime.store_notification(client_id, "固件已烧写，AOA 恢复未完成", detail[:500],
                               "error", "firmware", {"results": results})
    return {**recovery, "error": detail}
