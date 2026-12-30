"""Post-flash boot wait and AOA snapshot validation, without retrying input."""
from __future__ import annotations

import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from foundation.aoa.calibration import mapping_options
from foundation.aoa.hid_mode import profile_hid_options
from foundation.aoa.profile import commands_digest, parse_profile_commands
from foundation.aoa.recovery_policy import (
    firmware_compatibility,
    recovery_failure_reason,
    require_firmware_digest,
    require_verified_recovery,
)
from foundation.task_runtime.tasks import poll_until

from .aoa_usb import same_physical_usb_port


def recovery_options(snapshot: dict) -> dict:
    commands = snapshot.get("commands") or []
    digest = commands_digest(commands)
    if digest != snapshot.get("commands_sha256"):
        raise ValueError("AOA recovery snapshot changed; inspect before retrying")
    parse_profile_commands(commands)
    if not snapshot.get("usb_port_path"):
        raise ValueError("AOA recovery has no frozen physical USB port")
    wait_adb_seconds = int(snapshot["wait_adb_seconds"])
    if not 0 <= wait_adb_seconds <= 1800:
        # 与 boot_wait_seconds 同款上界：可信快照之外的数据不得把
        # 命令线程卡在 _wait_adb_state 任意久。
        raise ValueError("AOA recovery wait_adb_seconds out of range")
    hid_options = profile_hid_options(snapshot.get("metadata"))
    mappings = snapshot.get("mapping_options") or {
        "aoa_touch_mapping": snapshot.get("touch_mapping"),
        "aoa_source_touch_mapping": ((snapshot.get("metadata") or {}).get("calibration") or {}).get("mapping"),
    }
    checked_mappings = mapping_options({**hid_options, **mappings})
    require_verified_recovery(commands, checked_mappings, snapshot.get("metadata") or {})
    if snapshot.get("firmware_compatibility") != firmware_compatibility(snapshot.get("metadata") or {}, commands):
        raise ValueError("AOA firmware compatibility snapshot changed")
    return {"aoa_commands": commands, "usb_port_path": snapshot["usb_port_path"],
            **hid_options, **checked_mappings,
            "wait_adb_seconds": wait_adb_seconds,
            "aoa_metadata": snapshot.get("metadata") or {},
            "post_flash_recovery": snapshot}


# 放行集合（_PASSABLE_STATES）：判据是「Android 已启动且物理在位」，
# 与 adbd 健康度解耦——usb_only（user 固件无 adb）、unresponsive（adbd
# 半死）、offline 均放行回放；available/device 为常规就绪态，unauthorized 不阻塞。
# adb_proxy 传输另行排除；唯一拦截是幽灵条目（端口不符，循环内显式抛错）。
_PASSABLE_STATES = {"available", "device", "usb_only", "unauthorized",
                    "unresponsive", "offline"}
# 等待 Android 启动的目的：确认系统已起来、稳定在可预期的界面，随后回放
# （pyusb accessory 通道，不依赖 adbd）——user 固件 USB 调试关闭时本就
# 没有 adbd（usb_only），adbd 半死（unresponsive）或 offline 都不阻止
# 回放。真正的陷阱只有一种：adb server 里挂着同 serial 的旧缓存条目，
# 但设备不在冻结的物理端口上——回放会打到别的设备/端口，必须拦截。
# adbd 半死（unresponsive）或 offline 都不阻塞回放，但半死时仍做有界
# ``adb reconnect`` 踢腿：趁 settle 窗口（默认 60s）内首踢，间隔 45s，
# 最多 3 次——踢活则终验一次通过，踢不活不影响回放继续。
_KICK_AFTER_SECONDS = 30
_KICK_INTERVAL_SECONDS = 45
_KICK_MAX = 3
_PROGRESS_INTERVAL_SECONDS = 30
# 烧写后 U-Boot/Kernel/init 会做 2~3 次 USB 重枚举：仅在连续在位满 5s 后
# 才上报「Android 已就绪」，避免 0/60 秒假就绪刷屏；对 3s 内瞬时断连（如
# gadget 切换或 adb reconnect 抖动）给予宽限期，不立即清空稳定计时。
_READY_DEBOUNCE_SECONDS = 5
_ABSENT_GRACE_SECONDS = 3
# 总启动等待（delay，默认 60s）与最短连续稳定保持（20s）双条件门控：
# 前期重枚举已耗时 30~40s 时，稳定在位满 20s 且总等待满 60s 即可回放，
# 不必从 0 再盲等一整轮 60s。
_MIN_SETTLE_SECONDS = 20
# 当固件 ADB 本身可用（available/device）且已检测到 sys.boot_completed=1 时，
# 只需短稳 8s 让开机向导/桌面渲染完成即可回放，无需死等 60s。
_BOOT_COMPLETED_SETTLE_SECONDS = 8
_BOOT_PROBE_INTERVAL_SECONDS = 5


def _boot_blocker_text(device: dict, state: str | None, port: str) -> str:
    if not device:
        return f"尚未在原 USB 端口 {port} 上检测到设备"
    if state == "unresponsive":
        return f"设备已在原端口 {port}（adbd 握手成功但 I/O 未就绪）"
    if state == "offline":
        return "设备 adb 离线（offline）"
    if state == "fastboot":
        return "设备停留在 bootloader/fastboot（非 Android 就绪态）"
    return f"设备状态为 {state or '未知'}"


def _boot_timeout_error(device_present: bool, state: str | None, port: str,
                        waited: int, kicked: int) -> str:
    if not device_present:
        return "固件已烧写，但未等到原 USB 端口的 Android 设备；请检查设备后单独回放 AOA"
    if state == "unresponsive":
        detail = (f"固件已烧写，设备已回到原 USB 端口 {port}，但 Android 启动等待 {waited} 秒"
                  "仍未就绪：adbd 握手成功但 I/O 一直关闭（unresponsive）；"
                  "请给设备断电重启，adb 恢复后再单独回放 AOA")
        if kicked:
            detail += f"（等待期间已自动尝试 {kicked} 次 adb reconnect）"
        return detail
    return (f"固件已烧写，设备已回到原 USB 端口 {port}，但 Android 未在 {waited} 秒内进入就绪状态"
            f"（最后状态：{state or '未知'}）；请检查设备后单独回放 AOA")


def wait_for_boot(snapshot: dict, device_ids: list[str], validate, probe, on_event=None,
                  *, kick=None, boot_completed=None) -> None:
    """Require the original serial and port; loader/fastboot is not Android.

    ``kick(serial)`` 可选注入：adbd 半死（unresponsive）时重建 adb 传输的
    非破坏性尝试。Worker 侧传 ``_adb_reconnect``；抑制 adb daemon 的会话
    内必须传 None（reconnect 会拉起被压制的 server）。就绪判定不变。
    ``boot_completed(serial)`` 可选注入：ADB 可用态下查询 ``sys.boot_completed``，
    为真后短稳即可提前开始回放；抑制 adb daemon 时同样传 None。
    """
    recovery_options(snapshot)
    wait_for_boot_identity(device_ids, snapshot["usb_port_path"], int(snapshot["boot_wait_seconds"]),
                           len(snapshot["commands"]), validate, probe, on_event,
                           kick=kick, boot_completed=boot_completed)


def wait_for_boot_identity(device_ids: list[str], port: str, delay: int, command_count: int,
                           validate, probe, on_event=None, *, kick=None,
                           boot_completed=None) -> None:
    """Shared physical identity and Android settling gate for all recovery stages."""
    if not callable(validate) or len(device_ids) != 1 or not port:
        raise RuntimeError("firmware AOA recovery requires one fenced device")
    if not 0 <= delay <= 600:
        raise ValueError("invalid AOA boot wait")
    serial = str(device_ids[0]).split(":", 1)[-1]
    if on_event:
        on_event({"phase": "waiting_boot", "index": 0, "total": command_count,
                  "command": f"固件已烧写，等待 Android 启动（至少 {delay} 秒）"})
    ready_debounce = _READY_DEBOUNCE_SECONDS if delay >= 10 else 0
    min_settle = min(delay, _MIN_SETTLE_SECONDS)
    ready_since = None
    absent_since = None
    halfdead_since = None
    boot_completed_at = None
    last_boot_probe_at = None
    kick_count = 0
    last_kick_at = None
    timeout = 180 + delay
    deadline = time.monotonic() + timeout
    started = deadline - timeout
    # 事件模型：去抖后的状态迁移即时上报；状态无变化时每 30s 一次心跳。
    # 初始锚定 absent（烧写后设备必然缺席），进入时不打"已等待 0 秒"噪音。
    last_situation = "absent"
    last_progress_at = started
    last_device: dict = {}
    last_state = None

    def _probe() -> tuple[bool, None]:
        nonlocal ready_since, absent_since, halfdead_since, boot_completed_at
        nonlocal last_boot_probe_at, kick_count, last_kick_at
        nonlocal last_situation, last_progress_at, last_device, last_state
        validate()
        now = time.monotonic()
        attached = {item["serial"]: item for item in probe()}
        entry = attached.get(serial) or {}
        usb_port = str((entry.get("properties") or {}).get("usb") or "").strip()
        same_port = bool(usb_port) and same_physical_usb_port(port, usb_port)
        if entry and usb_port and not same_port:
            raise RuntimeError(
                f"physical USB identity changed after flash "
                f"(expected {port}, got {usb_port}, state={entry.get('state') or 'unknown'}); "
                f"reconcile required"
            )
        device = entry if same_port else {}
        state = device.get("state")
        last_device = device
        last_state = state
        ready = (device.get("transport") != "adb_proxy"
                 and state in _PASSABLE_STATES)
        if state == "unresponsive":
            if halfdead_since is None:
                halfdead_since = now
        else:
            halfdead_since = None
        # 半死态不阻塞回放，但趁 settle 窗口先踢 adbd：踢活则终验一次通过。
        # 必须排在 settle 返回之前，否则 60s settle 先到、踢腿永远轮空。
        if (callable(kick) and state == "unresponsive" and kick_count < _KICK_MAX
                and now - halfdead_since >= _KICK_AFTER_SECONDS
                and (last_kick_at is None or now - last_kick_at >= _KICK_INTERVAL_SECONDS)):
            kick_ok = bool(kick(serial))
            kick_count += 1
            last_kick_at = now
            if on_event:
                text = (f"adbd I/O 未就绪，已自动尝试 adb reconnect"
                        f"（第 {kick_count}/{_KICK_MAX} 次）")
                if not kick_ok:
                    text += "（adb 命令下发失败，adb server 可能不可用）"
                on_event({"phase": "waiting_boot", "index": 0, "total": command_count,
                          "command": text})
        in_absent_grace = False
        if ready:
            absent_since = None
            if ready_since is None:
                ready_since = now
            if (callable(boot_completed) and state in {"available", "device"}
                    and delay > _BOOT_COMPLETED_SETTLE_SECONDS):
                if (boot_completed_at is None
                        and (last_boot_probe_at is None
                             or now - last_boot_probe_at >= _BOOT_PROBE_INTERVAL_SECONDS)):
                    last_boot_probe_at = now
                    if boot_completed(serial):
                        boot_completed_at = now
                        if on_event:
                            last_situation = "boot_completed"
                            last_progress_at = now
                            on_event({
                                "phase": "waiting_boot", "index": 0, "total": command_count,
                                "command": (f"Android 启动完成（sys.boot_completed=1），"
                                            f"稳定 {_BOOT_COMPLETED_SETTLE_SECONDS} 秒后开始回放"),
                            })
                if (boot_completed_at is not None
                        and now - boot_completed_at >= _BOOT_COMPLETED_SETTLE_SECONDS):
                    return True, None
            settled_ready = now - ready_since
            elapsed_total = now - started
            if settled_ready >= delay or (elapsed_total >= delay and settled_ready >= min_settle):
                return True, None
        else:
            boot_completed_at = None
            last_boot_probe_at = None
            if ready_since is not None and not device:
                if absent_since is None:
                    absent_since = now
                if now - absent_since < _ABSENT_GRACE_SECONDS:
                    in_absent_grace = True
                else:
                    ready_since = None
                    absent_since = None
            else:
                ready_since = None
                absent_since = None
        if now >= deadline:
            raise RuntimeError(_boot_timeout_error(bool(device), state, port,
                                                   int(now - started), kick_count))
        if on_event and not in_absent_grace:
            situation = state or "absent"
            elapsed = int(now - started)
            if ready and now - ready_since < ready_debounce:
                # 刚闪现不到去抖窗口：暂不上报假就绪，维持心跳可见性。
                if now - last_progress_at >= _PROGRESS_INTERVAL_SECONDS:
                    last_progress_at = now
                    on_event({
                        "phase": "waiting_boot", "index": 0, "total": command_count,
                        "command": f"已等待 {elapsed} 秒，等待设备在原 USB 端口 {port} 稳定就绪",
                    })
                return False, None
            if situation == "absent":
                text = (f"设备从原端口 {port} 消失（重枚举中），继续等待"
                        if last_situation != "absent" else
                        f"已等待 {elapsed} 秒，设备尚未回到原 USB 端口 {port}")
            elif ready:
                settled = int(now - ready_since)
                remaining = max(0, int(max(delay - (now - started), min_settle - (now - ready_since))))
                if boot_completed_at is not None:
                    remaining = max(0, int(_BOOT_COMPLETED_SETTLE_SECONDS - (now - boot_completed_at)))
                    text = f"Android 启动完成，还需约 {remaining} 秒开始回放"
                elif state == "unresponsive":
                    text = (f"Android 已启动（adbd 半死，回放不依赖 adbd），"
                            f"已稳定 {settled} 秒，还需约 {remaining} 秒开始回放")
                else:
                    text = f"Android 已就绪，已稳定 {settled} 秒，还需约 {remaining} 秒开始回放"
            else:
                text = (f"已等待 {elapsed} 秒仍未就绪："
                        f"{_boot_blocker_text(device, state, port)}")
            if situation != last_situation:
                last_situation = situation
                last_progress_at = now
                on_event({"phase": "waiting_boot", "index": 0,
                          "total": command_count, "command": text})
            elif now - last_progress_at >= _PROGRESS_INTERVAL_SECONDS:
                last_progress_at = now
                on_event({"phase": "waiting_boot", "index": 0,
                          "total": command_count, "command": text})
        return False, None

    poll_until(
        _probe,
        timeout=float("inf"),
        interval=1.0,
        monotonic=lambda: 0.0,
        sleep=time.sleep,
    )


def is_batch_snapshot(snapshot: dict | None) -> bool:
    """Return True when ``snapshot`` carries per-device frozen recovery configs."""
    return (
        isinstance(snapshot, dict)
        and bool(snapshot.get("batch"))
        and isinstance(snapshot.get("per_device"), dict)
    )


def device_snapshot_for(snapshot: dict, device_id: str) -> dict:
    """Resolve one device's recovery snapshot from either a single or batch snapshot."""
    if not is_batch_snapshot(snapshot):
        return snapshot
    per_device = snapshot["per_device"]
    if device_id in per_device:
        return per_device[device_id]
    serial = str(device_id).split(":", 1)[-1]
    if serial in per_device:
        return per_device[serial]
    for key, value in per_device.items():
        if str(key).split(":", 1)[-1] == serial:
            return value
    raise ValueError(f"missing frozen AOA recovery snapshot for device: {device_id}")


def wait_for_boot_batch(snapshot: dict, devices: list[str], validate, probe, on_event=None,
                        *, kick=None, boot_completed=None) -> dict[str, str]:
    """Concurrently wait for all flashed devices to return on their frozen USB ports.

    Returns a mapping of ``serial -> error`` for any device that failed to boot
    while allowing healthy devices to proceed to Phase 1 AOA replay. Raises
    ``RuntimeError`` only when every device in the batch failed to boot.
    """
    if len(devices) <= 1 and not is_batch_snapshot(snapshot):
        wait_for_boot(snapshot, devices, validate, probe, on_event, kick=kick, boot_completed=boot_completed)
        return {}

    def _wait_one(device_id: str) -> tuple[str, str | None]:
        serial = str(device_id).split(":", 1)[-1]
        sub = device_snapshot_for(snapshot, device_id)

        def _prefixed(event: dict) -> None:
            if callable(on_event):
                on_event({**event, "device": serial, "command": f"[{serial}] {event.get('command', '')}".strip()})

        try:
            wait_for_boot(sub, [device_id], validate, probe, _prefixed, kick=kick, boot_completed=boot_completed)
            return serial, None
        except Exception as exc:
            return serial, str(exc)

    boot_errors: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=min(max(len(devices), 1), 4)) as pool:
        futures = [pool.submit(_wait_one, dev) for dev in devices]
        for future in as_completed(futures):
            serial, err = future.result()
            if err:
                boot_errors[serial] = err
    if boot_errors and len(boot_errors) >= len(devices):
        combined = "; ".join(f"[{ser}] {err}" for ser, err in boot_errors.items())
        raise RuntimeError(combined)
    return boot_errors


def validate_preflash(snapshot: dict, devices: list[str], validate, probe, *, firmware_sha256="") -> None:
    if len(devices) == 1 and not is_batch_snapshot(snapshot):
        recovery_options(snapshot)
        require_firmware_digest(snapshot.get("firmware_compatibility"), firmware_sha256)
        validate()
        serial = str(devices[0]).split(":", 1)[-1]
        device = next((item for item in probe() if item["serial"] == serial), {})
        if (not device or device.get("transport") == "adb_proxy"
                or not same_physical_usb_port(
                    snapshot["usb_port_path"], str((device.get("properties") or {}).get("usb") or ""),
                )):
            raise ValueError("physical USB identity changed before flash")
        return
    if not devices:
        raise ValueError("firmware AOA recovery requires at least one device")
    validate()
    attached = {item["serial"]: item for item in probe()}
    for device_id in devices:
        sub = device_snapshot_for(snapshot, device_id)
        recovery_options(sub)
        require_firmware_digest(sub.get("firmware_compatibility"), firmware_sha256)
        serial = str(device_id).split(":", 1)[-1]
        device = attached.get(serial) or {}
        if (not device or device.get("transport") == "adb_proxy"
                or not same_physical_usb_port(
                    sub["usb_port_path"], str((device.get("properties") or {}).get("usb") or ""),
                )):
            raise ValueError(f"physical USB identity changed before flash: {serial}")


def _recovery_needs_reconcile(aoa_result: dict, exc: BaseException | None = None) -> bool:
    """Only retain device locks when remote exit or USB cleanup is unconfirmed."""
    if exc is not None and (
        bool(getattr(exc, "cleanup_errors", None))
        or bool(getattr(exc, "unconfirmed", False))
        or isinstance(exc, (TimeoutError, ConnectionError, subprocess.TimeoutExpired))
        or (bool(getattr(exc, "cancelled", False)) and getattr(exc, "stop_confirmed", True) is False)
    ):
        return True
    if not isinstance(aoa_result, dict):
        return False
    return bool(
        aoa_result.get("cleanup_errors")
        or aoa_result.get("remote_confirmation") == "unconfirmed"
        or aoa_result.get("remote_exit_confirmed") is False
        or aoa_result.get("retain_device_lock") is True
        or aoa_result.get("unconfirmed")
        or aoa_result.get("timed_out")
        or aoa_result.get("async_pending")
        or aoa_result.get("native_mode_restored") is False
    )


def recover_after_flash(flash_result: dict, snapshot: dict, devices: list[str],
                       validate, execute, on_event=None, *, suppress_adb_daemon=False,
                       suppress_adb_daemon_gate=None) -> dict:
    if len(devices) > 1 or is_batch_snapshot(snapshot):
        return _recover_after_flash_batch(
            flash_result, snapshot, devices, validate, execute, on_event,
            suppress_adb_daemon=suppress_adb_daemon,
            suppress_adb_daemon_gate=suppress_adb_daemon_gate,
        )
    if not flash_result.get("success"):
        return flash_result
    recovered = {}
    try:
        options = {**recovery_options(snapshot), "_validate_fencing": validate,
                   "suppress_adb_daemon": suppress_adb_daemon,
                   "suppress_adb_daemon_gate": suppress_adb_daemon_gate}
        recovered = execute("aoa_sequence", devices, options, progress_event_callback=on_event)
        if recovered.get("success") is not True or recovered.get("adb_recovered") is not True:
            raise RuntimeError(recovery_failure_reason(recovered))
        return {**flash_result, "flash_success": True, "stage": "ADB_READY", "aoa_recovery": recovered}
    except Exception as exc:
        replayed = bool(recovered.get("replay_completed"))
        stage = "REPLAY_DONE_ADB_UNAVAILABLE" if replayed else "AOA_RECOVERY_FAILED"
        if replayed:
            error = (f"固件烧写与 AOA 回放均已完成，但 ADB 恢复未确认：{exc}。"
                     "输入已生效，无需重新烧写或回放；请重启设备或人工确认 USB 调试后重新验证 ADB")
        else:
            error = (f"固件烧写已完成，AOA 恢复失败：{exc}。"
                     "请检查设备并单独调试 AOA，无需重新烧写")
        aoa_recovery = getattr(exc, "aoa_result", None) or recovered
        reconcile_required = _recovery_needs_reconcile(aoa_recovery, exc)
        return {**flash_result, "success": False, "flash_success": True,
                "stage": stage, "replay_completed": replayed,
                "reconcile_required": reconcile_required,
                "aoa_recovery": aoa_recovery,
                "error": error}


def _recover_after_flash_batch(
    flash_result: dict, snapshot: dict, devices: list[str],
    validate, execute, on_event=None, *, suppress_adb_daemon=False,
    suppress_adb_daemon_gate=None,
) -> dict:
    """Run barrier-synchronized parallel AOA recovery for every flashed device."""
    rows = [dict(row) for row in (flash_result.get("results") or []) if isinstance(row, dict)]
    by_serial = {str(row.get("device") or "").split(":", 1)[-1]: row for row in rows}
    flash_reconcile: list[str] = [
        str(d).split(":", 1)[-1]
        for d in (flash_result.get("reconcile_devices") or [])
        if d
    ]
    for serial_key, row in by_serial.items():
        if row.get("remote_exit_confirmed") is False and serial_key and serial_key not in flash_reconcile:
            flash_reconcile.append(serial_key)
    flashed_devices = [
        dev for dev in devices
        if (by_serial.get(str(dev).split(":", 1)[-1]) or {}).get("success") is True
    ]
    if not flashed_devices:
        return flash_result
    per_device_options = {
        dev: recovery_options(device_snapshot_for(snapshot, dev))
        for dev in flashed_devices
    }
    options = {
        "post_flash_recovery": snapshot,
        "per_device_options": per_device_options,
        "_validate_fencing": validate,
        "suppress_adb_daemon": suppress_adb_daemon,
        "suppress_adb_daemon_gate": suppress_adb_daemon_gate,
    }
    try:
        recovered = execute("aoa_sequence", flashed_devices, options, progress_event_callback=on_event)
    except Exception as exc:
        reconcile_required = _recovery_needs_reconcile({}, exc) or bool(flash_reconcile)
        aoa_reconcile = [str(d).split(":", 1)[-1] for d in flashed_devices] if _recovery_needs_reconcile({}, exc) else []
        reconcile_devices = sorted(set([*flash_reconcile, *aoa_reconcile]))
        for dev in flashed_devices:
            serial = str(dev).split(":", 1)[-1]
            if serial in by_serial:
                by_serial[serial].update({
                    "flash_success": True, "success": False,
                    "stage": "AOA_RECOVERY_FAILED", "error": str(exc),
                })
        return {
            **flash_result,
            "success": False,
            "flash_success": all(r.get("success") for r in (flash_result.get("results") or [])),
            "stage": "AOA_RECOVERY_FAILED",
            "reconcile_required": reconcile_required,
            "reconcile_devices": reconcile_devices,
            "results": rows,
            "error": f"多设备 AOA 恢复失败：{exc}",
        }
    per_aoa = recovered.get("results") or {}
    reconcile_devices: list[str] = [*flash_reconcile, *list(recovered.get("reconcile_devices") or [])]
    errors: list[str] = []
    for dev in flashed_devices:
        serial = str(dev).split(":", 1)[-1]
        dev_aoa = per_aoa.get(serial) or per_aoa.get(dev) or {}
        row = by_serial.get(serial)
        ok = dev_aoa.get("success") is True and dev_aoa.get("adb_recovered") is True
        if row is not None:
            row["flash_success"] = True
            row["aoa_recovery"] = dev_aoa
            if ok:
                row["stage"] = "ADB_READY"
            else:
                replayed = bool(dev_aoa.get("replay_completed"))
                row["stage"] = "REPLAY_DONE_ADB_UNAVAILABLE" if replayed else "AOA_RECOVERY_FAILED"
                row["success"] = False
                reason = recovery_failure_reason(dev_aoa, str(dev_aoa.get("error") or ""))
                row["error"] = reason
                errors.append(f"[{serial}] {reason}")
                if _recovery_needs_reconcile(dev_aoa) and serial not in reconcile_devices:
                    reconcile_devices.append(serial)
    all_ok = bool(rows) and all(r.get("success") is True for r in rows)
    return {
        **flash_result,
        "success": all_ok,
        "flash_success": all(r.get("flash_success") or r.get("success") for r in rows),
        "stage": "ADB_READY" if all_ok else "AOA_RECOVERY_FAILED",
        "aoa_recovery": recovered,
        "results": rows,
        "reconcile_required": bool(reconcile_devices),
        "reconcile_devices": sorted(set(reconcile_devices)),
        "error": "" if all_ok else "; ".join(errors or [str(recovered.get("error") or "部分设备烧写或 AOA 恢复失败")]),
    }


def _physical_serial(devices, port, probe):
    if len(devices) != 1 or not port:
        raise ValueError("GSI AOA requires one frozen physical USB device")
    serial = str(devices[0]).split(":", 1)[-1]
    device = next((item for item in probe() if item["serial"] == serial), {})
    if (not device or device.get("transport") == "adb_proxy"
            or not same_physical_usb_port(port, str((device.get("properties") or {}).get("usb") or ""))):
        raise ValueError("physical USB identity changed")
    return serial


def _read_fingerprint(serial, run, prop):
    result = run(["adb", "-s", serial, "shell", "getprop", prop], timeout=10)
    return result.stdout.strip() if result.ok else ""


def base_image_evidence(snapshot, payload, probe, run):
    """Observe the base fingerprint after successful fenced full-image recovery."""
    if is_batch_snapshot(snapshot) or len(payload.get("devices") or []) > 1:
        return None
    try:
        serial = _physical_serial(payload.get("devices", []), snapshot["usb_port_path"], probe)
        fingerprint = _read_fingerprint(serial, run, "ro.build.fingerprint")
        if fingerprint and payload.get("sha256"):
            return {"serial": serial, "usb_port_path": snapshot["usb_port_path"],
                    "sha256": payload["sha256"], "fingerprint": fingerprint}
    except (ValueError, RuntimeError, OSError):
        pass
    return None


def validate_manual_gsi_preflash(snapshot, devices, validate, probe, hashes, gki, run):
    from foundation.aoa.recovery_policy import (
        partition_recovery_compatibility,
        require_partition_recovery_identity,
        require_recovery_scene,
    )

    commands = snapshot["commands"]
    metadata = snapshot["metadata"]
    require_recovery_scene(metadata, commands, "gsi_launcher")
    declaration = partition_recovery_compatibility(metadata, commands)
    if snapshot.get("gsi_compatibility") != declaration:
        raise ValueError("GSI recovery declaration changed")
    if declaration is None:
        validate_preflash(snapshot, devices, validate, probe)
        return
    evidence = snapshot["base_image_evidence"]
    require_partition_recovery_identity(declaration, base_sha256=evidence["sha256"],
        hashes=hashes, gki=gki, system_fingerprint=declaration["system_fingerprint"])
    validate_preflash(snapshot, devices, validate, probe, firmware_sha256=evidence["sha256"])
    serial = _physical_serial(devices, snapshot["usb_port_path"], probe)
    if (serial != evidence["serial"]
            or not same_physical_usb_port(snapshot["usb_port_path"], evidence["usb_port_path"])
            or _read_fingerprint(serial, run, "ro.build.fingerprint") != evidence["fingerprint"]
            or not evidence["fingerprint"]):
        raise ValueError("Current base firmware fingerprint differs from the recorded full-image recovery")


def recover_manual_gsi(flash_result, snapshot, devices, validate, execute, on_event=None, **kwargs):
    """Reuse the recovery executor; skip HID when ADB is healthy."""
    from foundation.proc.processes import run_local_command

    from .device_actions import probe_devices

    if not flash_result.get("success"):
        return flash_result
    result = flash_result
    try:
        wait_for_boot(snapshot, devices, validate, probe_devices, on_event)
        serial = _physical_serial(devices, snapshot["usb_port_path"], probe_devices)
        validate()
        fingerprint = _read_fingerprint(serial, run_local_command, "ro.system.build.fingerprint")
        expected = (snapshot.get("gsi_compatibility") or {}).get("system_fingerprint") or ""
        if fingerprint:
            result = {**flash_result, "flash_success": True, "stage": "ADB_READY",
                      "aoa_recovery": {"success": True, "adb_recovered": True, "replay_skipped": True}}
        else:
            result = recover_after_flash(flash_result, {**snapshot, "boot_wait_seconds": 0},
                                         devices, validate, execute, on_event, **kwargs)
            if not result.get("success"):
                return result
            validate()
            serial = _physical_serial(devices, snapshot["usb_port_path"], probe_devices)
            fingerprint = _read_fingerprint(serial, run_local_command, "ro.system.build.fingerprint")
        if not fingerprint or (expected and fingerprint != expected):
            raise ValueError("GSI System Fingerprint verification failed")
        return {**result, "system_fingerprint": fingerprint}
    except Exception as exc:
        aoa_recovery = getattr(exc, "aoa_result", None) or (
            result.get("aoa_recovery") if isinstance(result, dict) else None
        ) or {}
        reconcile_required = _recovery_needs_reconcile(aoa_recovery, exc)
        return {**result, "success": False, "flash_success": True, "stage": "GSI_RECOVERY_FAILED",
                "reconcile_required": reconcile_required,
                "error": f"GSI 镜像已烧写，恢复或最终验证失败：{exc}；无需重新烧写"}
