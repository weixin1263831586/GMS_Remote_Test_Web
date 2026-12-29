"""USB/IP coordination used by firmware and GSI mode transitions."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shlex

from features.devices import (
    DeviceUtils,
    ensure_usbip_auto_bind_policies,
    parse_adb_device_states,
    pause_usbip_reconnect,
    probe_rockusb_sysfs,
    resolve_usbip_flash_routes,
    rockusb_loader_serials,
    rockusb_loader_vid_pids,
    schedule_usbip_reconnect,
    usbip_source_host_for_device,
)
from foundation.net.websocket_registry import has_notification_target
from foundation.task_runtime.tasks import poll_until_async
from foundation.web.error_model import ApiError

from . import runtime


logger = logging.getLogger(__name__)


def _normalize_usbip_host(value: object) -> str:
    """归一化 usbip 主机地址用于全等比较（剥用户/端口/方括号/大小写）。

    parse_usbip_port_entries 的契约要求 host 未知条目按"不匹配"处理；
    这里把 ``user@10.0.0.5``、``10.0.0.5:3240``、``[fd00::5]:3240``、
    ``10.0.0.5`` 统一成可比较形态，任一侧为空即不匹配（宁可漏 detach
    也不误拆他源端口）。
    """
    text = str(value or "").strip().lower()
    if "@" in text:
        text = text.rpartition("@")[2].strip()
    if text.startswith("[") and "]" in text:
        text = text[1:text.index("]")]
    elif ":" in text:
        head, _, tail = text.rpartition(":")
        if tail.isdigit() and "." in head:
            text = head
    return text.strip("[]")


def _configured_loader_pids() -> set[str] | None:
    """Return the platform-configured Loader PID set.

    ``usbip_vid_pids`` in ``configs/local/config.json`` is the operations
    lever for NEW SoC Loader PIDs (they change per SoC — see
    docs/architecture/adr/0005). The firmware gates must honor it the same
    way ``manager.get_rockusb_loader_devices`` does; otherwise a config-only
    addition silently has no effect on flashing. Falls back to the built-in
    defaults when the config is unreadable. The PID set is the explicit
    recognition layer only; unknown PIDs are additionally recognized by the
    BootROM product-name markers (features/devices/rockusb.py), so a new
    SoC flashes even before its PID is configured.
    """
    try:
        config = runtime.config_manager.load_config()
    except Exception:
        return None
    return rockusb_loader_vid_pids(config)


def schedule_usbip_mode_reconnect(device: str, target_protocol: str) -> bool:
    """Rebind a USB/IP device after its USB identity changes."""
    try:
        device_host = usbip_source_host_for_device(device)
        if not device_host:
            return False
        return schedule_usbip_reconnect(
            device_host,
            reason=f"USB/IP {device} switching to {target_protocol}",
            expected_devices=[device],
            accept_transport_only=True,
        )
    except Exception as exc:
        logger.warning("USB/IP mode reconnect schedule failed for %s: %s", device, exc)
        return False


def _probe_rockusb_loader_serials(ssh) -> tuple[bool, list[str], str]:
    """Single sysfs+adb snapshot of RockUSB loaders.

    Returns ``(probes_ok, loaders, detail)``. ``probes_ok`` is False when the
    sysfs or adb probe failed on the Worker: the loader verdict is then
    unusable (an empty exclusion set would let a healthy marker-matching
    device pass the flash gate), so callers must treat it as "cannot
    determine" instead of "no loaders". This mirrors the fail-closed
    re-verification of ``release_usbip_devices_to_source``.
    """
    probe = probe_rockusb_sysfs(runtime.ssh_manager, ssh, timeout=8)
    adb_result = runtime.ssh_manager.execute_command(ssh, "adb devices", timeout=8)
    detail = (probe.stdout or probe.stderr or "").strip()
    probes_ok = probe.code == 0 and adb_result.code == 0
    adb_states = parse_adb_device_states(adb_result.stdout)
    loaders = rockusb_loader_serials(
        detail,
        exclude_serials=set(adb_states),
        loader_pids=_configured_loader_pids(),
    )
    return probes_ok, loaders, detail


USB_ACCESS_PENDING = "目标 Loader 的 USB 节点尚不可读写，请检查烧写主机的 udev 规则和执行用户权限"


def _loader_node_accessible(ssh, serial: str) -> bool:
    """sysfs can expose the serial before udev grants access to usbfs."""
    command = (
        f"target={shlex.quote(serial)}; "
        'for d in /sys/bus/usb/devices/*; do '
        '[ -f "$d/serial" ] || continue; '
        '[ "$(cat "$d/idVendor")" = 2207 ] || continue; '
        '[ "$(cat "$d/serial")" = "$target" ] || continue; '
        'bus=$(cat "$d/busnum") && dev=$(cat "$d/devnum") || exit 1; '
        'node=$(printf "/dev/bus/usb/%03d/%03d" "$bus" "$dev") || exit 1; '
        '[ -c "$node" ] && [ -r "$node" ] && [ -w "$node" ] || exit 1; '
        'echo ready; done'
    )
    result = runtime.ssh_manager.execute_command(ssh, command, timeout=8)
    return result.ok and (result.stdout or "").strip() == "ready"


async def wait_for_single_rockusb_loader(
    ssh, target_serial: str, *, timeout: float = 120, interval: float = 2,
) -> tuple[bool, str]:
    """Wait until exactly ``target_serial`` is the only RockUSB loader.

    ``upgrade_tool uf`` has no serial argument and always operates on its
    selected loader.  Requiring one, and only one, loader before invoking it
    prevents a multi-device request from silently flashing the wrong board.
    Callers therefore enter Loader one device at a time on a shared Worker.
    A failed Worker probe is never treated as "no loaders": it keeps the
    gate closed so a transient adb/SSH failure cannot open the burn path.
    """
    async def _probe() -> tuple[bool, str]:
        probes_ok, loaders, detail = await asyncio.to_thread(
            _probe_rockusb_loader_serials, ssh
        )
        if probes_ok and loaders == [target_serial]:
            if await asyncio.to_thread(_loader_node_accessible, ssh, target_serial):
                return True, detail
            return False, USB_ACCESS_PENDING
        return False, detail

    ok, detail = await poll_until_async(
        _probe, timeout=max(1, timeout), interval=max(0.1, interval)
    )
    return ok, str(detail or "")


async def wait_for_rockusb_loader_exit(
    ssh, target_serial: str, *, timeout: float = 180, interval: float = 2,
) -> tuple[bool, str]:
    """Wait until a flashed device is no longer in RockUSB Loader.

    A freshly flashed user build may have USB debugging disabled and therefore
    never return to ``adb devices`` until the setup wizard is completed.  USB
    Loader disappearance is the transport-level success signal that works for
    both user and eng builds; ADB availability remains informational only.
    A failed Worker probe is never treated as "loader left" (that would turn
    a transient SSH/adb failure into a fake success): the verification keeps
    waiting until the deadline.
    """
    async def _probe() -> tuple[bool, str]:
        probes_ok, loaders, detail = await asyncio.to_thread(
            _probe_rockusb_loader_serials, ssh
        )
        return (probes_ok and target_serial not in loaders), detail

    ok, detail = await poll_until_async(
        _probe, timeout=max(1, timeout), interval=max(0.1, interval)
    )
    return ok, str(detail or "")


async def wait_for_adb_devices(
    ssh, expected_devices: list[str], *,
    timeout: float = 120, interval: float = 2,
) -> tuple[bool, list[str]]:
    expected = set(expected_devices)

    async def _probe() -> tuple[bool, list[str]]:
        adb_result = await asyncio.to_thread(
            runtime.ssh_manager.execute_command, ssh, "adb devices", timeout=8
        )
        states = parse_adb_device_states(adb_result.stdout)
        observed = sorted(
            serial for serial, state in states.items() if state == "device"
        )
        return expected.issubset(observed), observed

    ok, observed = await poll_until_async(
        _probe, timeout=max(1, timeout), interval=max(0.1, interval)
    )
    return ok, list(observed or [])



async def prepare_usbip_firmware_routes(
    devices: list[str],
) -> tuple[list[dict], str]:
    """Resolve immutable physical routes for a complete firmware burn.

    每条 route 显式携带 ``source_os``（windows|linux|""，探测失败时为
    空字符串）。烧写 backend 必须按 source_os 分流，禁止默默把 Linux
    source 送进 Windows-only backend。
    """
    from features.devices import (
        lookup_usbip_source_os,
        record_usbip_source_os,
    )

    usbip_devices = [
        device for device in devices
        if usbip_source_host_for_device(device)
    ]
    if not usbip_devices:
        return [], ""
    routes = resolve_usbip_flash_routes(usbip_devices)
    routed = {
        str(device or "") for route in routes
        for device in route.get("device_ids") or []
    }
    unresolved = [device for device in usbip_devices if device not in routed]
    if unresolved:
        return [], (
            "USB/IP固件烧写缺少设备到物理BUSID的持久分配记录: "
            + ", ".join(unresolved)
            + "。请断开后从设备管理页重新选择该USB设备并连接。"
        )

    def _route_source_os(device_host: str) -> str:
        # 缓存优先（TTL 内可信）；未命中时以 AutoBind 流程的探测结果
        # 为准回填，避免每次烧写都加一次 SSH 探测往返。
        cached = lookup_usbip_source_os(device_host)
        return {"linux": "linux", "windows": "windows"}.get(cached, "")

    for route in routes:
        device_host = str(route.get("device_host") or "").strip()
        result = await asyncio.to_thread(
            ensure_usbip_auto_bind_policies,
            device_host, route["busids"],
        )
        if not result.get("success"):
            return [], str(result.get("error") or "USB/IP AutoBind策略配置失败")
        probed = str(result.get("source_os") or "").strip()
        if not probed:
            probed = _route_source_os(device_host)
        if probed == "ubuntu":
            probed = "linux"
        if probed:
            route["source_os"] = probed
            with contextlib.suppress(Exception):
                record_usbip_source_os(device_host, probed)
        else:
            route["source_os"] = ""
    return routes, ""


async def release_usbip_devices_to_source(
    ssh, routes: list[dict],
) -> tuple[bool, str]:
    """Ownership handoff: target worker releases the USB/IP device so the
    physical source host owns it again before a source-side flash.

    状态机 PREPARE 段（见 ADR-0005）：
    1. suspend reconnect watchdog（固件 claim 期间禁止通用重连）；
    2. target 侧 vhci detach（worker 不再持有设备）；
    3. 确认 target 侧端口已消失（fail closed：查询失败视为未释放）。
    返回 (released, error)。调用方在 SOURCE_OWNED 状态后才允许下发烧写。
    """
    from features.devices import (
        detach_attached_usbip_port,
        list_attached_usbip_ports,
    )

    if not routes:
        return True, ""
    all_busids: list[str] = []
    for route in routes:
        all_busids.extend(str(b) for b in route.get("busids") or [])
        device_host = str(route.get("device_host") or "").strip()
        if device_host:
            pause_usbip_reconnect(
                device_host=device_host,
                device_ids=[str(d) for d in route.get("device_ids") or []],
            )
    if not all_busids:
        return True, ""

    # 1) target 侧 detach：按 host/busid 结构化匹配，只拆本次路由的端口。
    # host 也必须相等：两个源主机可导出相同的远端 busid，仅按 busid
    # 匹配会连坐 detach 其他 assignment 的端口（parse 契约：host 未知
    # 条目按不匹配处理，宁可漏 detach，verify 的 fail-closed 兜底）。
    route_targets = {
        (_normalize_usbip_host(route.get("device_host")), str(busid))
        for route in routes
        for busid in route.get("busids") or []
        if _normalize_usbip_host(route.get("device_host"))
    }
    listed, entries, detail = await asyncio.to_thread(
        list_attached_usbip_ports, runtime.ssh_manager, ssh,
    )
    if not listed:
        return False, (
            "无法确认目标主机 USB/IP 端口状态，拒绝进入源端烧写: " + detail
        )
    ports_to_detach = [
        entry for entry in entries
        if (_normalize_usbip_host(entry["host"]), entry["busid"])
        in route_targets
    ]
    for entry in ports_to_detach:
        try:
            await asyncio.to_thread(
                detach_attached_usbip_port,
                runtime.ssh_manager, ssh, entry["port"],
            )
        except ValueError:
            return False, f"USB/IP 端口号异常，拒绝 detach: {entry['port']!r}"

    # 2) fail-closed 复核：目标端口必须已消失；列表不可解析时按未释放
    # 处理（假 detach 教训），由调用方中止烧写。
    verified, verified_entries, _detail = await asyncio.to_thread(
        list_attached_usbip_ports, runtime.ssh_manager, ssh,
    )
    if not verified:
        return False, "USB/IP 释放后无法复核目标主机端口状态，拒绝继续烧写"
    remaining = [
        entry["port"] for entry in verified_entries
        if (_normalize_usbip_host(entry["host"]), entry["busid"])
        in route_targets
    ]
    if remaining:
        return False, (
            "目标主机仍持有 USB/IP 端口: " + ", ".join(remaining)
            + "；设备所有权未交还源主机，已中止烧写"
        )
    if ports_to_detach:
        # 等待源主机侧 PnP 重新认领设备（Windows 重新枚举约 1-2s）。
        await asyncio.sleep(2)
    return True, ""


def device_flash_protocols(ssh, devices: list[str]) -> dict[str, str]:
    from foundation.devices.usb_classification import (
        PROTOCOL_STATE_ROCKUSB_MASKROM,
        is_maskrom_synthetic_id,
        probe_sysfs_usb_devices,
    )

    adb_result = runtime.ssh_manager.execute_command(ssh, "adb devices", timeout=8)
    fastboot_result = runtime.ssh_manager.execute_command(
        ssh, "fastboot devices", timeout=8
    )
    if adb_result.code != 0 or fastboot_result.code != 0:
        # 远端 Worker 探测失败映射 502（基础设施故障），不得落回 500，
        # 也不能继续——空排除集会把健康 marker 命中设备暴露成 Loader。
        raise ApiError.upstream_failure(
            "无法在测试主机上探测 ADB/Fastboot（设备协议识别失败）",
            details={"adb_exit_code": adb_result.code,
                     "fastboot_exit_code": fastboot_result.code},
        )
    adb_states = parse_adb_device_states(adb_result.stdout)
    fastboot_devices = set(
        DeviceUtils.parse_fastboot_devices(
            fastboot_result.stdout or fastboot_result.stderr
        )
    )
    try:
        loader_probe = probe_rockusb_sysfs(runtime.ssh_manager, ssh, timeout=15)
        loader_devices = set(
            rockusb_loader_serials(
                loader_probe.stdout or "",
                exclude_serials=set(adb_states) | fastboot_devices,
                loader_pids=_configured_loader_pids(),
            )
        )
    except Exception:
        logger.warning("rockusb loader probe failed", exc_info=True)
        loader_devices = set()

    maskrom_devices: set[str] = set()
    requested_maskrom = [s for s in devices if is_maskrom_synthetic_id(s)]
    if requested_maskrom:
        try:
            sysfs_entries = probe_sysfs_usb_devices(
                known_serials=set(adb_states) | fastboot_devices | loader_devices,
                include_maskrom_without_serial=True,
            )
            maskrom_devices = {
                str(entry.get("serial") or "").strip()
                for entry in sysfs_entries
                if entry.get("state") == PROTOCOL_STATE_ROCKUSB_MASKROM
            }
        except Exception:
            logger.warning("rockusb maskrom probe failed", exc_info=True)

    return {
        serial: (
            "adb" if adb_states.get(serial) == "device"
            else "fastboot" if serial in fastboot_devices
            else "rockusb-loader" if serial in loader_devices
            else PROTOCOL_STATE_ROCKUSB_MASKROM if serial in maskrom_devices
            else ""
        )
        for serial in devices
    }


def partition_devices_by_flash_state(
    ssh, devices: list[str],
) -> tuple[list[str], list[str]]:
    protocols = device_flash_protocols(ssh, devices)
    # GSI 直刷只支持从 ADB/Fastboot 起步；rockusb-loader 仅属于
    # update.img 固件烧写链路（firmware_api 直接探测 protocols）。
    flash_ready = {"adb", "fastboot"}
    ready = [serial for serial in devices if protocols.get(serial) in flash_ready]
    return ready, [serial for serial in devices if protocols.get(serial) not in flash_ready]


async def notify_skipped_devices(client_id: str, offline: list[str]) -> None:
    if not offline or not has_notification_target(runtime.global_state, client_id):
        return
    with contextlib.suppress(Exception):
        await runtime.safe_websocket_send(client_id, {
            "type": "log_update",
            "log": (
                "跳过不可烧写设备（未在 ADB/Fastboot 中或状态异常）: "
                + ", ".join(offline)
            ),
            "log_type": "warning",
        })
