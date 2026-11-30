"""Device-facing worker actions: probing, USB/IP, allow-listed ops, flashing, metrics."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path
from typing import Any

from foundation.device_action_spec import WAKE_SCREEN_SHELL_COMMAND, wake_screen_result
from foundation.fastboot_workflow import FastbootPreparer, subprocess_runner, vendor_partition
from foundation.host_metrics import collect_host_metrics
from foundation.native_tools import resolve_native_tool
from foundation.security import has_control_chars, quote_device_shell_arg
from foundation.transport_contract import execute_external_transport

from .adb_suppression import adb_daemon_suppressed as _adb_daemon_suppressed
from .config import WorkerConfig


logger = logging.getLogger(__name__)


def _run(
    argv: list[str],
    timeout: int = 10,
    env: dict[str, str] | None = None,
) -> str:
    try:
        return subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=env,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _adb_environment(adb_server_socket: str | None) -> dict[str, str] | None:
    if not adb_server_socket:
        return None
    env = dict(os.environ)
    env["ADB_SERVER_SOCKET"] = adb_server_socket
    return env


def _adb_transport_alive(serial: str, adb_env: dict[str, str] | None = None) -> bool:
    """Bounded adb round trip proving the transport can actually do I/O.

    ``adb devices`` 的 device 态来自 adb server 缓存：设备烧写后重枚举
    （loader 2207:0006）或 adbd 挂死时条目仍残留，任何 shell 往返都
    ``error: closed``（实机 66df75a34ebde4a4 回归：清单仍标 available，
    Web 徽标「ADB 已连接」误导选机与烧写流程）。``get-state`` 同样只读
    server 缓存，无法识别这种半死传输，必须做一次真实往返；
    ``shell true`` 是最轻的探测，正常设备毫秒级返回，超时 2s 封顶。
    """
    try:
        completed = subprocess.run(
            ["adb", "-s", serial, "shell", "true"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
            env=adb_env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0


def _adb_reconnect(serial: str) -> bool:
    """非破坏性重建 adb 传输：adbd 握手可用但 I/O 关闭（unresponsive）。

    烧写后 Android 可能长时间停在半死态：``adb devices`` 显示 device、
    设备侧接口枚举正常，但任何 shell 往返都 ``error: closed``（实机
    66df75a34ebde4a4，2026-11-09：e.0.00 镜像烧写后 16 分钟 I/O 始终
    不通）。``adb reconnect`` 让 server 重建 transport，对正在启动的
    设备无副作用。是否调用、频率与次数由 firmware_recovery.wait_for_boot
    限流（非就绪满 30s 首踢，间隔 45s，最多 3 次）。
    """
    try:
        completed = subprocess.run(
            ["adb", "-s", serial, "reconnect"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0


def _post_flash_boot_kick() -> Callable[[str], bool] | None:
    """烧写后等待循环的 adbd 踢腿。AOA 会话抑制 adb daemon 时禁用：
    ``adb reconnect`` 会拉起被压制的 server，与 accessory 模式抢设备。"""
    return None if _adb_daemon_suppressed() else _adb_reconnect


# 设备详情缓存：heartbeat 高频调用 probe_devices，但每台设备的详情探测
# 是一次串行 ADB 往返（超时 3s）。多设备 + ADB 卡顿时会拖过 Controller 的
# offline 阈值造成假离线。详情（model/Android 版本/电量/SoC）变化缓慢，
# 因此 heartbeat 与详情探测彻底解耦：
# - 后台 enrichment 线程按有界并发（4）逐台刷新，每台设备有独立的
#   next_refresh_at（错峰，避免 cache stampede 同时过期）；
# - heartbeat/probe_devices 只读缓存快照，永远不做同步 ADB 往返；
#   缓存未就绪时对应字段为空，最坏情况是详情晚到一轮 heartbeat。
_DEVICE_DETAILS_CACHE: dict[str, tuple[float, dict[str, str]]] = {}
_DEVICE_DETAILS_TTL_SECONDS = 60.0
_DEVICE_DETAILS_ENRICH_CONCURRENCY = 4
# 设备从清单消失后超过该时长即从缓存/刷新计划中淘汰：
# 不淘汰会让后台线程对大量历史 serial 持续做无效 ADB 探测
# （每台最坏 3s timeout），逐渐占满 enrichment 线程。
_DEVICE_DETAILS_EVICTION_SECONDS = 180.0
_ENRICH_MIN_INTERVAL_SECONDS = 15.0
_details_enrich_lock = threading.Lock()
_details_refresh_at: dict[str, float] = {}
_details_last_seen_at: dict[str, float] = {}
_details_enrich_thread: threading.Thread | None = None
_details_enrich_stop = threading.Event()
_adb_socket_for_enrich: list[str | None] = [None]


def _probe_device_details_uncached(
    serial: str, adb_server_socket: str | None = None
) -> dict[str, Any]:
    output = _run([
        "adb", "-s", serial, "shell",
        "echo __MODEL__; getprop ro.product.model; "
        "echo __ANDROID__; getprop ro.build.version.release; "
        "echo __VARIANT__; getprop ro.product.device; "
        "echo __BUILD_ID__; getprop ro.build.id; "
        "echo __BOARD__; getprop ro.product.board; "
        "echo __BATTERY__; dumpsys battery | grep '^  level:' | head -n 1; "
        "echo __SOC__; getprop ro.soc.model; "
        "echo __FINGERPRINT__; getprop ro.build.fingerprint; "
        "echo __WM_SIZE__; wm size; echo __WM_DENSITY__; wm density; "
        "echo __KERNEL__; uname -r; echo __HARDWARE__; getprop ro.hardware; "
        "echo __LOCALE__; getprop persist.sys.locale; echo __INPUT__; dumpsys input",
    ], timeout=3, env=_adb_environment(adb_server_socket))
    markers = {
        "__MODEL__": "model",
        "__ANDROID__": "android_version",
        "__VARIANT__": "variant",
        "__BUILD_ID__": "build_id",
        "__BOARD__": "board",
        "__BATTERY__": "battery_level",
        "__SOC__": "soc_model",
    }
    details: dict[str, Any] = {}
    current = ""
    for line in output.splitlines():
        value = line.strip()
        if value in markers:
            current = markers[value]
            continue
        if re.fullmatch(r"__[A-Z_]+__", value):
            current = ""
            continue
        if not current or not value or current in details:
            continue
        if current == "battery_level":
            value = value.partition(":")[2].strip() if ":" in value else value
        details[current] = value
    from .aoa_calibration import enrich_display_densities, inventory_context

    context = inventory_context(output, details)
    if context:
        enrich_display_densities(context, lambda display_id: _run(
            ["adb", "-s", serial, "shell", "wm", "density", "-d", str(display_id)],
            timeout=2, env=_adb_environment(adb_server_socket)))
        details["aoa_context"] = context
    return details


def _enrich_details_worker() -> None:
    """后台刷新详情：有界并发（4）+ 每台独立错峰刷新周期 + stale 淘汰。"""
    from concurrent.futures import ThreadPoolExecutor

    while not _details_enrich_stop.is_set():
        if _adb_daemon_suppressed():
            # AOA 会话期不跑 adb 详情探测（守护进程被抑制，见
            # adb_suppression）；缓存保持原值，会话结束自动恢复刷新。
            _details_enrich_stop.wait(2.0)
            continue
        now = time.monotonic()
        # 淘汰长期未出现在 probe_devices 清单中的设备。
        for serial in [
            serial for serial, last_seen in list(_details_last_seen_at.items())
            if now - last_seen > _DEVICE_DETAILS_EVICTION_SECONDS
        ]:
            _DEVICE_DETAILS_CACHE.pop(serial, None)
            _details_refresh_at.pop(serial, None)
            _details_last_seen_at.pop(serial, None)
        due = [
            serial
            for serial, (_, _) in list(_DEVICE_DETAILS_CACHE.items())
            if _details_refresh_at.get(serial, 0.0) <= now
        ]
        if not due:
            _details_enrich_stop.wait(2.0)
            continue
        # 错峰：把 next_refresh_at 展开到 TTL 区间内，避免所有设备
        # 同一时刻集体过期（cache stampede）。探测本身以并发 4 执行。
        stagger = _DEVICE_DETAILS_TTL_SECONDS / max(len(due), 1)

        def _refresh(serial: str, index: int, stagger_step: float = stagger) -> None:
            details = _probe_device_details_uncached(
                serial, _adb_socket_for_enrich[0])
            _DEVICE_DETAILS_CACHE[serial] = (time.monotonic(), details)
            _details_refresh_at[serial] = (
                time.monotonic()
                + min(_DEVICE_DETAILS_TTL_SECONDS,
                      _ENRICH_MIN_INTERVAL_SECONDS + index * stagger_step)
            )

        with ThreadPoolExecutor(
            max_workers=_DEVICE_DETAILS_ENRICH_CONCURRENCY,
            thread_name_prefix="device-details",
        ) as executor:
            futures = [
                executor.submit(_refresh, serial, index)
                for index, serial in enumerate(due)
            ]
            # 不设整体死线：设备多时排在其后的 future 等待时间 =
            # (N/并发-1) × 3s，固定 timeout 会让最后一台必然超时并
            # 杀死 enrichment 线程（且设备集不变时不会重启）。
            # 单次探测自身有 3s timeout，不会永久卡住。
            for future in futures:
                try:
                    future.result()
                except Exception:
                    logger.warning(
                        "device detail enrichment failed for a batch",
                        exc_info=True,
                    )
        _details_enrich_stop.wait(0.5)


def ensure_details_enrichment_started(adb_server_socket: str | None = None) -> None:
    """启动（幂等）后台详情探测线程。"""
    global _details_enrich_thread
    with _details_enrich_lock:
        _adb_socket_for_enrich[0] = adb_server_socket
        if _details_enrich_thread is None or not _details_enrich_thread.is_alive():
            _details_enrich_stop.clear()
            _details_enrich_thread = threading.Thread(
                target=_enrich_details_worker,
                name="device-details-enrich", daemon=True)
            _details_enrich_thread.start()


def seed_device_details(serial: str) -> None:
    """设备出现时注册/续期：纳入刷新计划并记录 last_seen（供淘汰）。"""
    _details_last_seen_at[serial] = time.monotonic()
    if serial not in _DEVICE_DETAILS_CACHE:
        _DEVICE_DETAILS_CACHE[serial] = (0.0, {})
        _details_refresh_at[serial] = 0.0
    ensure_details_enrichment_started(_adb_socket_for_enrich[0])


def _probe_device_details(
    serial: str,
    adb_server_socket: str | None = None,
) -> dict[str, str]:
    """只读缓存快照（探测由后台线程完成，绝不同步阻塞调用方）。"""
    _adb_socket_for_enrich[0] = adb_server_socket or _adb_socket_for_enrich[0]
    cached = _DEVICE_DETAILS_CACHE.get(serial)
    if cached and cached[1]:
        return cached[1]
    seed_device_details(serial)
    return {}


# 已知 USB-UART 桥接芯片厂商（FTDI/Prolific/SiLabs/WCH）。它们的接口类
# 也是 vendor-specific(ff)（如 FT232R 串口调试小板），会被 class-ff 兜底
# 误收成 AOA 恢复候选；烧写/AOA 流程一旦选中它们还会 reset 正在使用的
# 串口会话，必须在 usb_only 探测里显式排除。
_USB_UART_BRIDGE_VENDORS = frozenset({
    "0403",  # FTDI FT232R/FT2232 等
    "067b",  # Prolific PL2303
    "10c4",  # SiLabs CP210x
    "1a86",  # WCH CH340/CH341
})


def _probe_usb_only_devices(
    known_serials: set[str],
    sysfs_root: Path = Path("/sys/bus/usb/devices"),
) -> list[dict[str, Any]]:
    """Discover Android-class USB devices that are not currently in ADB.

    AOA exists specifically for the USB-debugging-off state, so an ADB-only
    inventory would make the target disappear before recovery can start.
    Limit discovery to devices with a serial and a vendor-specific interface;
    ordinary hubs, keyboards and storage devices are not exposed.  Known
    USB-UART bridge vendors (FTDI, Prolific, SiLabs, WCH) are excluded: their
    vendor-specific interfaces would otherwise pass the class-ff fallback
    even though they are debug dongles rather than Android targets.
    """
    discovered: list[dict[str, Any]] = []
    try:
        candidates = list(sysfs_root.iterdir())
    except OSError:
        return discovered
    for device_path in candidates:
        if ":" in device_path.name or "-" not in device_path.name:
            continue
        try:
            serial = (device_path / "serial").read_text().strip()
            vendor = (device_path / "idVendor").read_text().strip().lower()
            product = (device_path / "idProduct").read_text().strip().lower()
        except OSError:
            continue
        if not serial or serial in known_serials:
            continue
        if vendor in _USB_UART_BRIDGE_VENDORS:
            continue
        try:
            vendor_specific = any(
                (interface / "bInterfaceClass").read_text().strip().lower() == "ff"
                for interface in sysfs_root.glob(f"{device_path.name}:*")
                if (interface / "bInterfaceClass").is_file()
            )
        except OSError:
            vendor_specific = False
        if not vendor_specific and vendor not in {"18d1", "2207"}:
            continue
        discovered.append({
            "serial": serial,
            "transport": "local_usb",
            "state": "usb_only",
            "properties": {
                "usb": device_path.name,
                "usb_vendor_id": vendor,
                "usb_product_id": product,
                "aoa_recovery_candidate": "true",
            },
        })
    return discovered


def probe_devices(
    include_details: bool = False,
    adb_server_socket: str | None = None,
) -> list[dict[str, Any]]:
    proxy_imports = {}
    if not adb_server_socket:
        try:
            from .adb_proxy import imported_devices, sync_source_policy

            sync_source_policy()
            proxy_imports = imported_devices()
        except (OSError, RuntimeError, ValueError):
            proxy_imports = {}
    adb_suppressed = _adb_daemon_suppressed()
    devices = []
    adb_env = _adb_environment(adb_server_socket)
    # AOA 会话独占主机 adb 守护进程（见 adb_suppression）：此窗口内跳过
    # adb 枚举，fastboot / usb_only 清单照常探测——否则 adb daemon 会与
    # accessory 模式下的 pyusb 抢设备（reset 风暴打死回放中的设备）。
    if adb_suppressed and not adb_server_socket:
        lines: list[str] = []
    else:
        lines = _run(
            ["adb", "devices", "-l"],
            env=adb_env,
        ).splitlines()[1:]
    for line in lines:
        parts = line.split()
        if len(parts) < 2 or parts[1] not in {"device", "offline", "unauthorized"}:
            continue
        serial, adb_state = parts[0], parts[1]
        proxy_source = next(
            (
                metadata
                for imported, metadata in proxy_imports.items()
                if serial == imported or serial.endswith(f":{imported}")
            ),
            None,
        )
        # Skip localhost:<port> devices that are NOT ADB Proxy imports.
        # These are Microdroid/vsock virtual machines created by GTS/VTS
        # virtualization tests.  ADB Proxy imported devices also use
        # localhost:<port> serials and must be preserved.
        if serial.startswith("localhost:") and not proxy_source:
            continue
        properties = {}
        for item in parts[2:]:
            key, separator, value = item.partition(":")
            if separator:
                properties[key] = value
            elif re.fullmatch(r"\d+-[\d.]+", item):
                # platform-tools 35 的 `adb devices -l` 把物理端口打印为
                # 裸位置字段（`1-6`），不再带 `usb:` 前缀。缺端口会让烧写
                # 后 AOA 恢复冻结报 409（无法确认物理端口），必须归一化。
                properties["usb"] = item
        if proxy_source:
            properties.update({
                "adb_proxy_source_worker_id": proxy_source["source_worker_id"],
                "adb_proxy_source_address": proxy_source["source_address"],
                "adb_proxy_source_serial": proxy_source["source_serial"],
            })
        if adb_state == "device" and not proxy_source and not _adb_transport_alive(serial, adb_env):
            # adb server 缓存的幽灵传输（设备已重枚举进 loader 或 adbd
            # 已死）：不得标 available 进清单，否则 Web「ADB 已连接」徽标
            # 与选机、烧写前置检查全部被误导。serial 保留（仍占位 known，
            # 避免同物理口的 usb_only 探测重复列出）。
            adb_state = "unresponsive"
        if include_details and adb_state == "device":
            seed_device_details(serial)
            properties.update(
                _probe_device_details(serial, adb_server_socket)
            )
        devices.append({
            "serial": serial,
            "transport": "adb_proxy" if proxy_source else "local_usb",
            "state": "available" if adb_state == "device" else adb_state,
            "properties": properties,
        })
    # Fastboot-only devices must remain visible to the controller.
    known = {item["serial"] for item in devices}
    for line in _run(["fastboot", "devices"]).splitlines():
        serial = line.split()[0] if line.split() else ""
        if serial and serial not in known:
            devices.append({"serial": serial, "transport": "local_usb",
                            "state": "fastboot", "properties": {}})
            known.add(serial)
    # USB 调试关闭的 Android 设备不会出现在 ``adb devices``，但必须继续
    # 出现在 Worker 心跳里，才能从 Web 选择它并发起无 ADB 的 AOA 回放。
    devices.extend(_probe_usb_only_devices(known))
    return devices


def execute_usbip_action(
    action: str,
    source_host: str,
    busids: list[str],
    adb_server_socket: str | None = None,
    generation: int = 0,
) -> dict[str, Any]:
    """Execute USB/IP exclusively through the required Rust executor."""
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,255}", source_host or ""):
        raise ValueError("invalid USB/IP source host")
    selected = []
    for raw in busids or []:
        busid = str(raw).strip()
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", busid):
            raise ValueError(f"invalid USB/IP busid: {busid}")
        selected.append(busid)
    if not selected:
        raise ValueError("at least one USB/IP busid is required")
    command = resolve_native_tool("GMS_USBIP_CONTROL_BIN", "gms-usbip-control")
    return execute_external_transport(
        command,
        transport="usbip",
        action=action,
        payload={
            "source_host": source_host,
            "busids": selected,
            "adb_server_socket": adb_server_socket or "",
            "generation": max(0, int(generation or 0)),
        },
        timeout=180 if action == "attach" else 60,
    )

def aoa_capabilities() -> dict[str, Any]:
    """Advertise the same AOA runtime contract on Workers and the local bridge."""
    try:
        has_pyusb = importlib.util.find_spec("usb.core") is not None
    except (ModuleNotFoundError, ValueError):
        has_pyusb = False
    from .aoa_observation import capture_capabilities

    return {**capture_capabilities(), "aoa_record_input_v1": shutil.which("adb") is not None,
            "aoa_usb_hid_v1": has_pyusb, "aoa_identity_fencing_v1": True,
            "aoa_playback_control_v1": True, "firmware_aoa_recovery_v1": True,
            "aoa_hid_modes_v1": True, "aoa_per_command_v1": True,
            "aoa_affine_mapping_v2": True, "aoa_calibration_focus_v1": True, "aoa_semantic_v1": True}


# 恢复出厂（fastboot 路径）专用超时：等设备进 bootloader / fastbootd
# 各可达数分钟；format userdata 视分区大小可达数分钟，必须比通用 30s 长。
FACTORY_RESET_FASTBOOT_WAIT_SECONDS = 120
FACTORY_RESET_FASTBOOTD_WAIT_SECONDS = 90
FACTORY_RESET_FORMAT_TIMEOUT_SECONDS = 420


def _fastboot_lists_serial(listing: subprocess.CompletedProcess[str], serial: str) -> bool:
    """Match a fastboot devices row, not a substring of another serial or the word fastboot."""
    if listing.returncode != 0:
        return False
    for line in (listing.stdout or "").splitlines():
        tokens = line.split()
        if tokens and tokens[0] == serial:
            return True
    return False


def _wait_fastboot_serial(serial: str, wait_seconds: int) -> bool:
    """轮询 fastboot devices 直到目标序列号出现（bootloader/fastbootd 通用）。"""
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        try:
            listing = subprocess.run(
                ["fastboot", "devices"], capture_output=True, text=True,
                timeout=10, check=False)
            if _fastboot_lists_serial(listing, serial):
                return True
        except (OSError, subprocess.TimeoutExpired):
            pass
        time.sleep(2)
    return False


def _wait_fastbootd(serial: str, wait_seconds: int) -> bool:
    """轮询 getvar is-userspace 确认已进入 userspace fastboot（fastbootd）。

    RK 等厂商的 bootloader fastboot 对 erase/format 是静默 no-op（实测
    OKAY 但分区原封不动），真正擦除必须进 fastbootd。
    """
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        try:
            completed = subprocess.run(
                ["fastboot", "-s", serial, "getvar", "is-userspace"],
                capture_output=True, text=True, timeout=10, check=False)
            if "is-userspace: yes" in ((completed.stdout or "") + (completed.stderr or "")):
                return True
        except (OSError, subprocess.TimeoutExpired):
            pass
        time.sleep(2)
    return False


def _factory_reset_via_fastboot(serial: str) -> dict[str, Any]:
    """擦除 userdata 恢复出厂（fastbootd format 路径）。

    实测两条死路：user build 静默丢弃 MASTER_CLEAR 广播；RK bootloader
    fastboot 的 erase/format OKAY 但不落盘。唯一可靠序列：reboot
    bootloader → reboot fastboot（fastbootd）→ format:f2fs userdata
    （format 失败按 ext4 → erase 兜底，非 RK 平台 erase 本身有效）→
    fastboot reboot 并复验离开 fastboot（bootloader 可能吞掉首次 reboot，
    最多重发 3 次）。
    """
    output: list[str] = []

    def run(argv: list[str], timeout: int) -> tuple[bool, str]:
        try:
            completed = subprocess.run(
                argv, capture_output=True, text=True, timeout=timeout, check=False)
            text = (completed.stdout or completed.stderr or "").strip()
            output.append(text)
            return completed.returncode == 0, text
        except (OSError, subprocess.TimeoutExpired) as exc:
            output.append(str(exc))
            return False, str(exc)

    def fail(reason: str) -> dict[str, Any]:
        output.append(reason)
        return {"device": serial, "success": False, "output": "\n".join(output)}

    if not run(["adb", "-s", serial, "reboot", "bootloader"], 30)[0]:
        return fail("进入 bootloader 失败")
    if not _wait_fastboot_serial(serial, FACTORY_RESET_FASTBOOT_WAIT_SECONDS):
        return fail("设备未进入 fastboot 模式，无法执行擦除")
    # 切入 fastbootd：bootloader 模式的擦除命令不落盘（RK 实测）。
    run(["fastboot", "-s", serial, "reboot", "fastboot"], 60)
    if not _wait_fastbootd(serial, FACTORY_RESET_FASTBOOTD_WAIT_SECONDS):
        return fail("设备未进入 fastbootd（userspace fastboot），无法可靠擦除")
    wiped = False
    for fs_args in (["format:f2fs", "userdata"], ["format:ext4", "userdata"],
                    ["erase", "userdata"]):
        ok, _ = run(["fastboot", "-s", serial, *fs_args],
                    FACTORY_RESET_FORMAT_TIMEOUT_SECONDS)
        if ok:
            wiped = True
            break
    if not wiped:
        return fail("userdata 擦除失败（format/erase 均被设备拒绝）")
    # cache 可能不存在（super 动态分区板型），失败不阻断。
    run(["fastboot", "-s", serial, "erase", "cache"], 120)
    # RK bootloader 可能吞掉 fastboot reboot：复验离开 fastboot，最多重发 3 次。
    for _ in range(3):
        run(["fastboot", "-s", serial, "reboot"], 30)
        for _ in range(6):
            try:
                listing = subprocess.run(
                    ["fastboot", "devices"], capture_output=True, text=True,
                    timeout=10, check=False)
                # 命令失败或超时不能当成“设备已经离开 fastboot”。
                if listing.returncode == 0 and not _fastboot_lists_serial(listing, serial):
                    return {"device": serial, "success": True,
                            "output": "\n".join(output)}
            except (OSError, subprocess.TimeoutExpired):
                pass
            time.sleep(3)
    return fail("擦除完成，但设备多次 reboot 请求后仍停留在 fastboot，请手动重启")


def execute_device_action(
    action: str,
    device_ids: list[str],
    options: dict[str, Any] | None = None,
    *,
    progress_callback: Callable[[int, int, str], None] | None = None,
    progress_event_callback: Callable[[dict], None] | None = None,
) -> dict[str, Any]:
    """Execute one strictly allow-listed Android device operation.

    ``progress_callback(index, total, command_text)`` 仅 aoa_sequence
    支持：长旅程回放时逐条上报进度，Worker 侧转成 command events。
    """
    from foundation.device_action_spec import (
        adb_proxy_forbidden_device_actions as _proxy_forbidden_builder,
    )
    from foundation.device_action_spec import (
        inspection_device_actions as _inspection_builder,
    )
    _proxy_forbidden = _proxy_forbidden_builder()
    _inspection_actions = _inspection_builder()

    options = options or {}
    if action == "aoa_sequence" and options.get("post_flash_recovery"):
        from .firmware_recovery import recovery_options, wait_for_boot

        options = {**options, **recovery_options(options["post_flash_recovery"])}
        wait_for_boot(options["post_flash_recovery"], device_ids,
                      options.get("_validate_fencing"), probe_devices, progress_event_callback,
                      kick=_post_flash_boot_kick())
    attached = {item["serial"]: item for item in probe_devices()}
    if action == "wake_screen":
        results = []
        for device_id in device_ids:
            serial = str(device_id).split(":", 1)[-1]
            if serial not in attached:
                results.append(wake_screen_result(serial, False, "device is not attached to this worker"))
                continue
            if callable(options.get("_validate_fencing")):
                options["_validate_fencing"]()
            try:
                completed = subprocess.run(
                    ["adb", "-s", serial, "shell", WAKE_SCREEN_SHELL_COMMAND],
                    capture_output=True, text=True, timeout=25, check=False,
                )
                results.append(wake_screen_result(serial, completed.returncode == 0,
                                                  (completed.stdout or completed.stderr or "").strip()))
            except (OSError, subprocess.TimeoutExpired) as exc:
                results.append(wake_screen_result(serial, False, str(exc)))
        return {"results": results, "summary": {"total": len(results),
                "success": sum(bool(item["success"]) for item in results),
                "failed": sum(not item["success"] for item in results)}}
    serials = []
    for device_id in device_ids:
        serial = str(device_id).split(":", 1)[-1]
        if serial not in attached:
            raise ValueError(f"device is not attached to this worker: {serial}")
        if (
            attached[serial].get("transport") == "adb_proxy"
            and action in _proxy_forbidden
        ):
            raise ValueError(
                f"ADB Proxy remote device has no local USB/Fastboot channel: {serial}"
            )
        serials.append(serial)
    if callable(options.get("_validate_fencing")):
        options["_validate_fencing"]()
    expected_port = str(options.get("usb_port_path") or "")
    if expected_port and any((attached[s].get("properties") or {}).get("usb") != expected_port for s in serials):
        raise ValueError("physical USB identity differs from the reserved device")
    if action in _inspection_actions:
        if len(serials) != 1:
            raise ValueError(f"{action} requires exactly one device")
        from .android_inspection import execute_inspection_action

        return execute_inspection_action(action, serials[0], options)
    if action == "scrcpy_start":
        bundled_scrcpy = Path(__file__).resolve().parent.parent / "tools" / "scrcpy-linux-x86_64-v3.3.4" / "scrcpy"
        executable = os.getenv("GMS_WORKER_SCRCPY_PATH") or shutil.which("scrcpy")
        if not executable and bundled_scrcpy.is_file() and os.access(bundled_scrcpy, os.X_OK):
            executable = str(bundled_scrcpy)
        if not executable:
            raise RuntimeError("scrcpy is not installed on this Worker")
        display = str(options.get("display") or os.getenv("DISPLAY") or ":0")
        # 与 Controller 使用相同的 scrcpy 窗口布局。
        screen_width = 1920
        screen_height = 1080
        max_window_width = 350
        gap = 20
        total = len(serials)
        window_width = (
            min(max_window_width, (screen_width - gap * (total + 1)) // total)
            if total
            else max_window_width
        )
        window_height = int(window_width * 16 / 9)
        max_height = int(screen_height * 0.7)
        if window_height > max_height:
            window_height = max_height
            window_width = int(window_height * 9 / 16)
        total_width = total * window_width + max(total - 1, 0) * gap
        start_x = max(gap, (screen_width - total_width) // 2)
        start_y = max(50, (screen_height - window_height) // 2)
        results = []
        for index, serial in enumerate(serials):
            # 精确匹配参数，避免影响其他设备的镜像进程。
            already_running = False
            for proc in Path("/proc").iterdir():
                if not proc.name.isdigit():
                    continue
                try:
                    argv = (proc / "cmdline").read_bytes().split(b"\0")
                except (OSError, PermissionError):
                    continue
                decoded = [item.decode(errors="replace") for item in argv if item]
                if decoded and Path(decoded[0]).name == "scrcpy" and "-s" in decoded:
                    position = decoded.index("-s")
                    if position + 1 < len(decoded) and decoded[position + 1] == serial:
                        already_running = True
                        break
            if already_running:
                results.append({"device": serial, "success": True, "already_running": True})
                continue
            env = dict(os.environ)
            env["DISPLAY"] = display
            x_offset = start_x + index * (window_width + gap)
            process = subprocess.Popen(
                # argv 列表启动 Worker 本机解析出的 scrcpy 可执行文件，
                # 无 shell；serial 来自主机侧已登记设备清单。
                [executable, "-s", serial, "--window-title", f"GMS {serial}",  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-tainted-env-args.dangerous-subprocess-use-tainted-env-args
                 "--window-x", str(x_offset), "--window-y", str(start_y),
                 "--window-width", str(window_width), "--window-height", str(window_height),
                 "--max-size", "800", "--no-audio"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True, env=env,
            )
            results.append({"device": serial, "success": True, "pid": process.pid,
                            "already_running": False, "display": display})
        return {"results": results, "summary": {"total": len(results),
                "success": sum(bool(item["success"]) for item in results), "failed": 0}}
    if action == "screenshot":
        if len(serials) != 1:
            raise ValueError("screenshot requires exactly one device")
        completed = subprocess.run(["adb", "-s", serials[0], "exec-out", "screencap", "-p"],
                                   capture_output=True, timeout=30, check=False)
        if completed.returncode != 0 or not completed.stdout:
            raise RuntimeError((completed.stderr or b"screenshot failed").decode(errors="replace"))
        return {"serial": serials[0], "image": "data:image/png;base64," +
                base64.b64encode(completed.stdout).decode("ascii")}
    if action == "layout":
        if len(serials) != 1:
            raise ValueError("layout requires exactly one device")
        serial = serials[0]
        remote = f"/data/local/tmp/gms-layout-{os.getpid()}.xml"
        dump = subprocess.run(["adb", "-s", serial, "shell", "uiautomator", "dump", remote],
                              capture_output=True, text=True, timeout=30, check=False)
        read = subprocess.run(["adb", "-s", serial, "exec-out", "cat", remote],
                              capture_output=True, text=True, timeout=30, check=False)
        subprocess.run(["adb", "-s", serial, "shell", "rm", "-f", remote],
                       capture_output=True, timeout=10, check=False)
        if dump.returncode != 0 or read.returncode != 0 or not read.stdout.strip():
            raise RuntimeError((dump.stderr or read.stderr or "layout failed").strip())
        elements = []
        for node in ET.fromstring(read.stdout).iter("node"):
            attrs = node.attrib
            nums = [int(value) for value in re.findall(r"-?\d+", attrs.get("bounds", ""))[:4]]
            center = [(nums[0] + nums[2]) // 2, (nums[1] + nums[3]) // 2] if len(nums) == 4 else None
            interactions = [name for key, name in (("clickable", "clickable"),
                ("long-clickable", "long_clickable"), ("scrollable", "scrollable"),
                ("checkable", "checkable"), ("focusable", "focusable")) if attrs.get(key) == "true"]
            if attrs.get("text") or attrs.get("content-desc") or attrs.get("resource-id") or interactions:
                elements.append({"text": attrs.get("text", ""),
                    "content_desc": attrs.get("content-desc", ""),
                    "resource_id": attrs.get("resource-id", ""), "class_name": attrs.get("class", ""),
                    "package": attrs.get("package", ""), "center": center,
                    "bounds": attrs.get("bounds", ""), "interactions": interactions,
                    "enabled": attrs.get("enabled", "true") == "true"})
        return {"serial": serial, "source": "worker-uiautomator", "elements": elements}
    if action in ("aoa_probe", "aoa_sequence", "aoa_record", "aoa_record_input"):
        # AOA 走 Worker 本地 USB（libusb），无需 ADB：user build 烧写后
        # ADB 关闭时的 UI 注入通道。命令序列白名单校验在 aoa_profile。
        # aoa_record 例外：在 userdebug 设备（ADB 可用）上经 ADB 录制。
        if len(serials) != 1:
            raise ValueError(f"{action} requires exactly one device")
        from .aoa_actions import (
            AoaError,
            probe_aoa,
            record_aoa_input,
            record_aoa_profile,
            run_aoa_sequence,
        )
        from .aoa_usb import bind_usb

        try:
            with bind_usb(expected_port or str((attached[serials[0]].get("properties") or {}).get("usb") or ""),
                          options.get("_validate_fencing")):
                if action == "aoa_probe":
                    return probe_aoa(serials[0])
                if action == "aoa_record":
                    options_payload = options.get("aoa_record") or {}
                    return record_aoa_profile(
                        serials[0],
                        list(options_payload.get("steps") or []),
                        setup_wizard=bool(options_payload.get("setup_wizard")),
                        tv=bool(options_payload.get("tv")),
                        calibrate_touch=options_payload.get("calibrate_touch", False),
                        touch_mode=options_payload.get("hid_touch_mode", "pointer"),
                    )
                if action == "aoa_record_input":
                    return record_aoa_input(
                        serials[0], dict(options.get("aoa_record") or {}))
                if options.get("skip_if_adb_online"):
                    from .aoa_actions import _wait_adb_state

                    online = _wait_adb_state(serials[0], 0)
                    if online.get("adb_recovered") is True:
                        return {"success": True, "skipped": True, **online}

                try:
                    if options.get("aoa_semantic_plan") is not None:
                        from .aoa_semantics import run_semantic_sequence

                        return run_semantic_sequence(serials[0], list(options.get("aoa_commands") or []), options,
                            on_event=progress_event_callback, on_progress=progress_callback if progress_event_callback is None else None)
                    return run_aoa_sequence(
                        serials[0],
                        [str(item) for item in options.get("aoa_commands") or []],
                        int(options.get("wait_adb_seconds") or 0),
                        on_progress=progress_callback if progress_event_callback is None else None,
                        on_event=progress_event_callback,
                        control_id=str(options.get("playback_control_id") or ""),
                        control_source=options.get("_aoa_control_source"),
                        debug_command_source=options.get("_aoa_debug_source"),
                        suppress_adb_daemon=bool(options.get("suppress_adb_daemon")),
                        suppress_adb_daemon_gate=options.get("suppress_adb_daemon_gate"),
                        touch_mode=options.get("aoa_hid_touch_mode", "pointer"),
                        hid_settle_seconds=options.get("aoa_hid_settle_seconds", 2),
                        session_mode=options.get("aoa_hid_session_mode", "continuous"),
                        touch_mapping=options.get("aoa_touch_mapping"),
                        source_touch_mapping=options.get("aoa_source_touch_mapping"),
                        mapping_policy=str(options.get("aoa_mapping_policy") or ""),
                    )
                except AoaError as exc:
                    if int(options.get("wait_adb_seconds") or 0) > 0:
                        from .adb_suppression import adb_daemon_suppressed
                        from .aoa_actions import _wait_adb_state
                        from .aoa_diagnostics import inspect_failed_adb
                        from .aoa_usb import validate_binding

                        inspect_failed_adb(exc, observe=lambda: _wait_adb_state(serials[0], 0),
                            suppressed=adb_daemon_suppressed, validate=validate_binding)
                    raise
        except AoaError as exc:
            from .aoa_diagnostics import failure_detail

            details = getattr(exc, "cleanup_errors", [])
            receipt = getattr(exc, "aoa_result", {})
            context = failure_detail(receipt)
            message = str(exc) + (f"; {context}" if context else "")
            message += f"; cleanup diagnostics: {details}" if details else ""
            error = RuntimeError(message)
            error.cancelled = getattr(exc, "cancelled", False)
            error.cleanup_errors = details
            error.aoa_result = receipt
            raise error from exc
    if action == "tap":
        if len(serials) != 1 or options.get("x") is None or options.get("y") is None:
            raise ValueError("tap requires one device and coordinates")
        x, y = int(options["x"]), int(options["y"])
        if not 0 <= x <= 10000 or not 0 <= y <= 10000:
            raise ValueError("tap coordinates out of range")
        completed = subprocess.run(["adb", "-s", serials[0], "shell", "input", "tap", str(x), str(y)],
                                   capture_output=True, text=True, timeout=15, check=False)
        return {"serial": serials[0], "x": x, "y": y, "success": completed.returncode == 0,
                "output": (completed.stdout or completed.stderr).strip()}
    if action == "wifi":
        ssid = str(options.get("ssid") or "")
        password = str(options.get("password") or "")
        if not ssid:
            raise ValueError("wifi action requires an SSID")
        if has_control_chars(ssid) or has_control_chars(password):
            raise ValueError("wifi ssid/password must not contain control characters")
        results = []
        for serial in serials:
            enabled = subprocess.run(
                ["adb", "-s", serial, "shell", "cmd", "wifi", "set-wifi-enabled", "enabled"],
                capture_output=True, text=True, timeout=20, check=False,
            )
            # `adb shell` 会把后续参数拼成一行交给设备端 shell 二次解析，
            # 因此对 SSID/密码逐个单引号包裹，杜绝元字符注入设备 shell。
            remote_cmd = "cmd wifi connect-network " + quote_device_shell_arg(ssid)
            if password:
                remote_cmd += " wpa2 " + quote_device_shell_arg(password)
            else:
                remote_cmd += " open"
            connected = subprocess.run(
                ["adb", "-s", serial, "shell"], input=remote_cmd + "\n",
                capture_output=True, text=True, timeout=30, check=False,
            )
            results.append({"device": serial,
                "success": enabled.returncode == 0 and connected.returncode == 0,
                "output": "\n".join(filter(None, [enabled.stdout, enabled.stderr,
                                                    connected.stdout, connected.stderr])).strip()})
        return {"results": results, "summary": {"total": len(results),
                "success": sum(bool(item["success"]) for item in results),
                "failed": sum(not item["success"] for item in results)}}
    if action == "factory_reset":
        results = [_factory_reset_via_fastboot(serial) for serial in serials]
        return {"results": results, "summary": {"total": len(results),
                "success": sum(bool(item["success"]) for item in results),
                "failed": sum(not item["success"] for item in results)}}
    results = []
    for serial in serials:
        commands: list[list[str]]
        if action == "reboot":
            commands = [["adb", "-s", serial, "reboot"]]
        elif action == "reboot_bootloader":
            commands = [["adb", "-s", serial, "reboot", "bootloader"]]
        elif action == "remount":
            commands = [["adb", "-s", serial, "root"], ["adb", "-s", serial, "remount"]]
        elif action == "get_properties":
            commands = [["adb", "-s", serial, "shell", "getprop"]]
        elif action == "bootloader_status":
            commands = [["adb", "-s", serial, "shell", "getprop", "ro.boot.verifiedbootstate"]]
        elif action in {"bootloader_lock", "bootloader_unlock"}:
            # ADB 到 Fastboot 的整个过程始终锁定指定序列号。
            subprocess.run(["adb", "-s", serial, "reboot", "bootloader"],
                           capture_output=True, text=True, timeout=30, check=False)
            verb = "lock" if action == "bootloader_lock" else "unlock"
            commands = [["fastboot", "-s", serial, "flashing", verb]]
        else:
            raise ValueError(f"unsupported device action: {action}")
        output = []
        success = True
        for argv in commands:
            try:
                completed = subprocess.run(argv, capture_output=True, text=True,
                                           timeout=30, check=False)
                output.append((completed.stdout or completed.stderr).strip())
                if completed.returncode != 0:
                    success = False
                    break
            except (OSError, subprocess.TimeoutExpired) as exc:
                output.append(str(exc))
                success = False
                break
        results.append({"device": serial, "success": success, "output": "\n".join(output)})
    return {"results": results, "summary": {"total": len(results),
            "success": sum(bool(item["success"]) for item in results),
            "failed": sum(not item["success"] for item in results)}}


def _run_with_output_stream(
    argv: list[str],
    timeout: int = 1800,
    on_output=None,
) -> dict[str, Any]:
    """运行长命令并逐行流式回调输出（实时日志通道）。

    ``on_output(line, is_stderr)`` 由调用方提供（可为 None，退化为
    subprocess.run 行为）。返回 stdout/stderr/returncode 与既有
    subprocess.run 兼容的结构，便于 flash_* 继续复用解析逻辑。
    """
    if on_output is None:
        completed = subprocess.run(argv, capture_output=True, text=True,
                                   timeout=timeout, check=False)
        return {"stdout": completed.stdout or "", "stderr": completed.stderr or "",
                "returncode": completed.returncode}
    process = subprocess.Popen(
        argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    lines: list[str] = []
    try:
        deadline = time.monotonic() + timeout
        import select
        fd = process.stdout.fileno()
        # 行缓冲在用户态维护：select 就绪后用 os.read 取"当前可用"字节，
        # 绝不使用文本流 readline()——缓冲里只有不完整行（无换行符）时
        # readline 会阻塞等待剩余数据，select 的超时保护被击穿，烧写
        # 卡死时超时杀进程不再生效。
        pending = b""
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                # Popen 用 start_new_session=True 建立独立进程组；超时必须
                # 杀整个进程组，否则 fastboot/升级工具等孙进程残留并继续
                # 占用 stdout 管道与 USB 设备。
                os.killpg(process.pid, signal.SIGKILL)
                raise subprocess.TimeoutExpired(argv, timeout)
            ready, _f, _e = select.select([fd], [], [], min(remaining, 1.0))
            if not ready:
                if process.poll() is not None:
                    break
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                if process.poll() is not None:
                    break
                continue
            pending += chunk
            while True:
                newline = pending.find(b"\n")
                if newline < 0:
                    break
                raw, pending = pending[:newline], pending[newline + 1:]
                line = raw.decode("utf-8", errors="replace")
                lines.append(line)
                try:
                    on_output(line.rstrip("\r"), False)
                except Exception:
                    pass
        if pending:
            line = pending.decode("utf-8", errors="replace")
            lines.append(line)
            try:
                on_output(line.rstrip("\r"), False)
            except Exception:
                pass
        process.wait(timeout=30)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=10)
    return {"stdout": "\n".join(lines), "stderr": "",
            "returncode": process.returncode}


def flash_firmware(config: WorkerConfig, firmware: Path, device_ids: list[str],
                   on_output=None) -> dict[str, Any]:
    """Flash exactly one locally attached device using a Worker-local image."""
    if len(device_ids) != 1:
        raise ValueError("firmware flashing requires exactly one device")
    serial = str(device_ids[0]).split(":", 1)[-1]
    attached = {item["serial"]: item for item in probe_devices()}
    if serial not in attached:
        raise ValueError("device is not attached to this Worker")
    if attached[serial].get("transport") == "adb_proxy":
        raise ValueError("firmware flashing requires a device attached by local USB")
    firmware = firmware.resolve()
    allowed_root = (config.data_root / "firmware").resolve()
    if not firmware.is_file() or not firmware.is_relative_to(allowed_root):
        raise ValueError("firmware is outside the Worker staging root")
    bundled = Path(__file__).resolve().parent.parent / "tools" / "upgrade_tool"
    tool = Path(os.getenv("GMS_WORKER_UPGRADE_TOOL", str(bundled))).resolve()
    if not tool.is_file() or not os.access(tool, os.X_OK):
        raise RuntimeError("upgrade_tool is not installed on this Worker")
    if attached[serial].get("state") == "fastboot":
        subprocess.run(
            ["fastboot", "-s", serial, "reboot"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        deadline = time.monotonic() + 120
        while True:
            adb_devices = subprocess.run(
                ["adb", "devices"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            states = {
                parts[0]: parts[1]
                for line in (adb_devices.stdout or "").splitlines()[1:]
                if len(parts := line.split()) >= 2
            }
            if states.get(serial) == "device":
                break
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    "Fastboot device did not return to ADB; enter Loader/MaskROM manually"
                )
            time.sleep(2)
    reboot = subprocess.run(["adb", "-s", serial, "reboot", "loader"], capture_output=True,
                            text=True, timeout=30, check=False)
    if reboot.returncode != 0:
        raise RuntimeError((reboot.stderr or reboot.stdout or "failed to enter loader").strip())
    time.sleep(8)
    # 固定 argv 调用 Worker 本机 rkdeveloptool，无 shell；tool 为服务端
    # 解析的本地工具路径，非用户自由输入。
    listed = subprocess.run([str(tool), "ld"], capture_output=True, text=True, timeout=20, check=False)  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-tainted-env-args.dangerous-subprocess-use-tainted-env-args
    match = re.search(r"List of rockusb connected\((\d+)\)", listed.stdout or "")
    if listed.returncode != 0 or not match or int(match.group(1)) != 1:
        raise RuntimeError("expected exactly one RockUSB loader device on Worker")
    completed = _run_with_output_stream([str(tool), "uf", str(firmware)], timeout=1800,
                                        on_output=on_output)
    output = "\n".join(filter(None, [completed["stdout"], completed["stderr"]])).strip()
    return {"device": serial, "success": completed["returncode"] == 0,
            "exit_code": completed["returncode"], "output": output[-20000:]}


def flash_gsi(config: WorkerConfig, system_img: Path | None, vendor_img: Path | None,
              device_ids: list[str], on_output=None) -> dict[str, Any]:
    if len(device_ids) != 1:
        raise ValueError("GSI flashing requires exactly one device")
    if system_img is None and vendor_img is None:
        raise ValueError("GSI flashing requires a system or vendor image")
    serial = str(device_ids[0]).split(":", 1)[-1]
    attached = {item["serial"]: item for item in probe_devices()}
    if serial not in attached:
        raise ValueError("device is not attached to this Worker")
    if attached[serial].get("transport") == "adb_proxy":
        raise ValueError("GSI flashing requires a device attached by local USB")
    allowed = (config.data_root / "firmware").resolve()
    for image in (system_img, vendor_img):
        if image and (not image.resolve().is_relative_to(allowed) or not image.is_file()):
            raise ValueError("GSI image is outside Worker staging root")
    install_root = Path(os.environ.get("GMS_PROJECT_ROOT") or Path(__file__).resolve().parent.parent)
    script = install_root / "scripts/execution" / "run_GSI_Burn.sh"
    if not script.is_file():
        raise RuntimeError("GSI burn script is not installed on Worker")
    misc_img = install_root / "tools" / "misc.img"
    if not misc_img.is_file():
        raise RuntimeError("misc.img is not installed on Worker")
    prepared = FastbootPreparer(subprocess_runner).prepare_gsi_fastbootd(serial)
    argv = [
        str(script),
        serial,
        prepared.oem_argument("unlock"),
        str(system_img) if system_img else "",
        str(misc_img),
    ]
    if vendor_img:
        argv.extend([vendor_partition(str(vendor_img)), str(vendor_img)])
    completed = _run_with_output_stream(argv, timeout=1800, on_output=on_output)
    output = "\n".join(filter(None, [completed["stdout"], completed["stderr"]])).strip()
    return {"device": serial, "success": completed["returncode"] == 0,
            "exit_code": completed["returncode"], "output": output[-20000:]}


def host_metrics(config: WorkerConfig) -> dict[str, float | int | None]:
    return collect_host_metrics(config.data_root)


def _resolved_within_roots(candidate: Path, allowed_roots: list[Path]) -> bool:
    """True when the resolved candidate is one allowed root or lies beneath it."""
    resolved = candidate.expanduser().resolve()
    for root in allowed_roots:
        bound = Path(root).expanduser().resolve()
        if resolved == bound or bound in resolved.parents:
            return True
    return False


def browse_directory(
    path: str = "",
    default_path: Path | None = None,
    allowed_roots: list[Path] | None = None,
) -> dict[str, Any]:
    """List one directory on the Worker host for the remote file browser.

    空路径时打开 default_path（通常为套件根目录 GMS-Suite），未配置则回落主目录。
    传入 allowed_roots（套件根/数据根等）时，浏览被限制在这些根之内；
    远程文件浏览命令必须始终传入，防止半可信 Controller 探测任意主机路径。
    """
    if str(path or "").strip():
        target = Path(path).expanduser()
    else:
        target = Path(default_path).expanduser() if default_path else Path.home()
    target = target.resolve()
    roots = [root for root in (allowed_roots or [])]
    if roots and not _resolved_within_roots(target, roots):
        raise ValueError("path is outside Worker-allowed browse roots")
    if not target.is_dir():
        raise ValueError("path is not a directory on Worker")
    files = []
    with os.scandir(target) as entries:
        for entry in entries:
            try:
                entry_stat = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            is_dir = entry.is_dir(follow_symlinks=True)
            files.append({
                "name": entry.name,
                "type": "directory" if is_dir else "file",
                "size": 0 if is_dir else entry_stat.st_size,
                "permissions": stat.filemode(entry_stat.st_mode),
                "modified": int(entry_stat.st_mtime),
            })
    files.sort(key=lambda item: (item["type"] != "directory", item["name"].lower()))
    return {"path": str(target), "files": files}


def copy_image_into(
    source: Path,
    target: Path,
    max_bytes: int,
    allowed_roots: list[Path] | None = None,
) -> dict[str, Any]:
    """Copy one GSI image into Worker staging, returning size and SHA-256.

    传入 allowed_roots（Worker 数据根/套件根）时，来源必须位于其中之一，
    与 file_transfer 的外传白名单同一信任边界，防止借 local_sources
    读取 staging 之外的任意本地文件。
    """
    source = Path(source).expanduser().resolve()
    if not source.is_file():
        raise ValueError("GSI image source file not found on Worker")
    if allowed_roots and not _resolved_within_roots(source, allowed_roots):
        raise ValueError("GSI image source is outside Worker-allowed roots")
    digest = hashlib.sha256()
    total = 0
    with source.open("rb") as reader, Path(target).open("wb") as writer:
        while block := reader.read(4 * 1024 * 1024):
            total += len(block)
            if total > max_bytes:
                raise ValueError("GSI image exceeds Worker staging limit")
            digest.update(block)
            writer.write(block)
    if not total:
        raise ValueError("GSI image is empty")
    return {"size_bytes": total, "sha256": digest.hexdigest()}
