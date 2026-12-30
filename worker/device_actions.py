"""Device-facing worker actions: probing, USB/IP, allow-listed ops, flashing, metrics."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import logging
import os
import re
import shutil
import stat
import subprocess
import tarfile
import threading
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from foundation.config.runtime_env import env_get
from foundation.devices.action_spec import (
    WAKE_SCREEN_SHELL_COMMAND,
    WIFI_ENABLE_SHELL_COMMAND,
    wake_screen_result,
    wifi_connect_shell_command,
    wifi_connection_verified,
)
from foundation.devices.adb_probe import (
    remember_adb_probes as _remember_adb_probes,
)
from foundation.devices.adb_probe import (
    remembered_adb_probes as _remembered_adb_probes,
)
from foundation.devices.fastboot_workflow import (
    FastbootPreparationError,
    FastbootPreparer,
    build_gsi_burn_argv,
    diagnose_gsi_burn_failure,
    factory_reset_with_runner,
    fastboot_failure_detail,
    subprocess_runner,
    vendor_partition,
    verify_bootloader_reboot,
)
from foundation.devices.firmware_flash_policy import (
    format_rockusb_loader_listing_error,
    parse_rockusb_ld_count,
    resolve_rockusb_target_location,
)
from foundation.devices.usb_classification import probe_sysfs_usb_devices
from foundation.media.native_tools import resolve_native_tool
from foundation.net.transport_contract import execute_external_transport
from foundation.proc.command_result import CommandResult, remote_work_unconfirmed
from foundation.proc.host_metrics import collect_host_metrics
from foundation.proc.processes import run_checked_command, run_local_command, run_local_stream, start_detached_process
from foundation.storage.cache import TTLCache
from foundation.task_runtime.tasks import poll_until, run_periodic_sync

from .adb_suppression import adb_daemon_suppressed as _adb_daemon_suppressed
from .config import WorkerConfig


logger = logging.getLogger(__name__)


def _run(
    argv: list[str],
    timeout: int = 10,
    env: dict[str, str] | None = None,
) -> str:
    return run_local_command(argv, timeout=timeout, env=env).stdout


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
    return run_local_command(["adb", "-s", serial, "shell", "true"], timeout=2, env=adb_env).ok


def _adb_reconnect(serial: str) -> bool:
    """非破坏性重建 adb 传输：adbd 握手可用但 I/O 关闭（unresponsive）。

    烧写后 Android 可能长时间停在半死态：``adb devices`` 显示 device、
    设备侧接口枚举正常，但任何 shell 往返都 ``error: closed``（实机
    66df75a34ebde4a4，2026-11-09：e.0.00 镜像烧写后 16 分钟 I/O 始终
    不通）。``adb reconnect`` 让 server 重建 transport，对正在启动的
    设备无副作用。是否调用、频率与次数由 firmware_recovery.wait_for_boot
    限流（非就绪满 30s 首踢，间隔 45s，最多 3 次）。
    """
    return run_local_command(["adb", "-s", serial, "reconnect"], timeout=5).ok


def _post_flash_boot_kick() -> Callable[[str], bool] | None:
    """烧写后等待循环的 adbd 踢腿。AOA 会话抑制 adb daemon 时禁用：
    ``adb reconnect`` 会拉起被压制的 server，与 accessory 模式抢设备。"""
    return None if _adb_daemon_suppressed() else _adb_reconnect


def _adb_boot_completed(serial: str) -> bool:
    """ADB 可用态下检查 Android 是否已完成启动（sys.boot_completed=1）。"""
    result = run_local_command(
        ["adb", "-s", serial, "shell", "getprop", "sys.boot_completed"],
        timeout=5,
    )
    return result.ok and result.stdout.strip() == "1"


def _post_flash_boot_completed() -> Callable[[str], bool] | None:
    """烧写后等待循环的启动完成探测；抑制 adb daemon 时禁用。"""
    return None if _adb_daemon_suppressed() else _adb_boot_completed


# 设备详情缓存：heartbeat 高频调用 probe_devices，但每台设备的详情探测
# 是一次串行 ADB 往返（超时 3s）。多设备 + ADB 卡顿时会拖过 Controller 的
# offline 阈值造成假离线。详情（model/Android 版本/电量/SoC）变化缓慢，
# 因此 heartbeat 与详情探测彻底解耦：
# - 后台 enrichment 线程按有界并发（4）逐台刷新，每台设备有独立的
#   next_refresh_at（错峰，避免 cache stampede 同时过期）；
# - heartbeat/probe_devices 只读缓存快照，永远不做同步 ADB 往返；
#   缓存未就绪时对应字段为空，最坏情况是详情晚到一轮 heartbeat。
_DEVICE_DETAILS_TTL_SECONDS = 60.0
_DeviceDetailsKey = tuple[str | None, str]
_DEVICE_DETAILS_CACHE = TTLCache[_DeviceDetailsKey, dict[str, Any]](
    _DEVICE_DETAILS_TTL_SECONDS, max_entries=1024, retain_expired=True,
)
_DEVICE_DETAILS_ENRICH_CONCURRENCY = 4
# 设备从清单消失后超过该时长即从缓存/刷新计划中淘汰：
# 不淘汰会让后台线程对大量历史 serial 持续做无效 ADB 探测
# （每台最坏 3s timeout），逐渐占满 enrichment 线程。
_DEVICE_DETAILS_EVICTION_SECONDS = 180.0
_ENRICH_MIN_INTERVAL_SECONDS = 15.0
_details_enrich_lock = threading.Lock()
_details_refresh_at: dict[_DeviceDetailsKey, float] = {}
_details_last_seen_at: dict[_DeviceDetailsKey, float] = {}
_details_enrich_thread: threading.Thread | None = None
_details_enrich_stop = threading.Event()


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

    def tick() -> float:
        if _adb_daemon_suppressed():
            # AOA 会话期不跑 adb 详情探测（守护进程被抑制，见
            # adb_suppression）；缓存保持原值，会话结束自动恢复刷新。
            return 2.0
        now = time.monotonic()
        # 探测调度跟随当前设备清单，缓存只持有探测结果。
        with _details_enrich_lock:
            expired = [
                key for key, last_seen in _details_last_seen_at.items()
                if now - last_seen > _DEVICE_DETAILS_EVICTION_SECONDS
            ]
            for key in expired:
                _DEVICE_DETAILS_CACHE.invalidate(key)
                _details_refresh_at.pop(key, None)
                del _details_last_seen_at[key]
            due = [key for key in _details_last_seen_at if _details_refresh_at.get(key, 0) <= now]
        if not due:
            return 2.0
        # 错峰：把 next_refresh_at 展开到 TTL 区间内，避免所有设备
        # 同一时刻集体过期（cache stampede）。探测本身以并发 4 执行。
        stagger = _DEVICE_DETAILS_TTL_SECONDS / max(len(due), 1)

        def _refresh(key: _DeviceDetailsKey, index: int, stagger_step: float = stagger) -> None:
            socket, serial = key
            details = _probe_device_details_uncached(serial, socket)
            with _details_enrich_lock:
                _DEVICE_DETAILS_CACHE.set(key, details)
                _details_refresh_at[key] = time.monotonic() + min(
                    _DEVICE_DETAILS_TTL_SECONDS,
                    _ENRICH_MIN_INTERVAL_SECONDS + index * stagger_step,
                )

        with ThreadPoolExecutor(
            max_workers=_DEVICE_DETAILS_ENRICH_CONCURRENCY,
            thread_name_prefix="device-details",
        ) as executor:
            futures = [
                executor.submit(_refresh, key, index)
                for index, key in enumerate(due)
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
        return 0.5

    run_periodic_sync(tick, interval=2.0, stop_event=_details_enrich_stop,
                      logger=logger, name='Device detail enrichment')


def _cached_device_details(serial: str, adb_server_socket: str | None) -> dict[str, Any]:
    """Track inventory and return the last background observation for this ADB server."""
    global _details_enrich_thread
    key = (adb_server_socket, serial)
    with _details_enrich_lock:
        _details_last_seen_at[key] = time.monotonic()
        if _details_enrich_thread is None or not _details_enrich_thread.is_alive():
            _details_enrich_stop.clear()
            _details_enrich_thread = threading.Thread(
                target=_enrich_details_worker,
                name="device-details-enrich", daemon=True)
            _details_enrich_thread.start()
    return _DEVICE_DETAILS_CACHE.get(key, allow_expired=True) or {}


def _probe_usb_only_devices(
    known_serials: set[str],
    sysfs_root: Path = Path("/sys/bus/usb/devices"),
) -> list[dict[str, Any]]:
    """Discover non-ADB/Fastboot Android & Rockchip USB devices via unified classifier.

    Delegates to ``foundation.devices.usb_classification.probe_sysfs_usb_devices``
    so Controller and Worker share the exact same RockUSB Loader PIDs (including
    351a + 350e), BootROM markers, healthy-PID exclusions, serial-less MaskROM
    detection, and USB-UART bridge exclusions.
    """
    return probe_sysfs_usb_devices(
        known_serials=known_serials,
        sysfs_root=sysfs_root,
        include_maskrom_without_serial=True,
    )


# 抑制窗口内的“上一次成功 ADB 枚举”快照已统一收口至 foundation.devices.adb_probe
# （Controller 与 Worker 共用同一状态源，避免 AOA 回放期间双份缓存漂移）。


def _replay_serials() -> set[str]:
    """Serials held in accessory mode right now (cross-process)."""
    try:
        from .adb_suppression import active_replay_serials
    except ImportError:  # pragma: no cover - defensive bundle boundary
        return set()
    try:
        return active_replay_serials()
    except (OSError, RuntimeError, ValueError):
        return set()


def probe_devices(
    include_details: bool = False,
    adb_server_socket: str | None = None,
    *,
    check_liveness: bool = True,
) -> list[dict[str, Any]]:
    proxy_imports = {}
    if not adb_server_socket:
        try:
            from foundation.adb.proxy import imported_devices, sync_source_policy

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
    suppressed = adb_suppressed and not adb_server_socket
    if suppressed:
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
        if (
            check_liveness
            and adb_state == "device"
            and not proxy_source
            and not _adb_transport_alive(serial, adb_env)
        ):
            # adb server 缓存的幽灵传输（设备已重枚举进 loader 或 adbd
            # 已死）：不得标 available 进清单，否则 Web「ADB 已连接」徽标
            # 与选机、烧写前置检查全部被误导。serial 保留（仍占位 known，
            # 避免同物理口的 usb_only 探测重复列出）。
            adb_state = "unresponsive"
        if include_details and adb_state == "device":
            properties.update(_cached_device_details(serial, adb_server_socket))
        devices.append({
            "serial": serial,
            "transport": "adb_proxy" if proxy_source else "local_usb",
            "state": "available" if adb_state == "device" else adb_state,
            "properties": properties,
        })
    # 正在 accessory 模式回放的 serial：它确实已不在 ADB 上，必须由下面的
    # usb_only 探测按真实枚举上报，不得沿用旧 ADB 观测，也不得占位 known。
    replay: set[str] = _replay_serials() if suppressed else set()
    if suppressed:
        # 抑制窗口沿用抑制前最后一次 ADB 观测：其余设备的 ADB 状态并没有
        # 变化，把它们降级成 usb_only 只会让整机清单在 Web 上一起「待验证」
        # 并禁用选机。
        for remembered in _remembered_adb_probes():
            serial = remembered["serial"]
            if serial in replay:
                continue
            properties = dict(remembered.get("properties") or {})
            properties.pop("aoa_context", None)
            properties["adb_observation"] = "last_known"
            devices.append({
                "serial": serial,
                "transport": remembered.get("transport") or "local_usb",
                "state": remembered.get("state") or "available",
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
    # 物理按键进入 RockUSB Loader/MaskROM 时，adb server 可能短暂残留幽灵
    # 条目（尤其在 USBMonitor 传 check_liveness=False 时）：sysfs 明确识别的
    # rockusb-loader / rockusb-maskrom 直接覆写同序列号条目；普通 usb_only
    # 仍跳过 known - replay。
    active_known = known - replay
    index_by_serial = {item["serial"]: idx for idx, item in enumerate(devices)}
    for entry in _probe_usb_only_devices(set()):
        serial = str(entry.get("serial") or "").strip()
        entry_state = str(entry.get("state") or "").strip().lower()
        if not serial:
            continue
        if entry_state in {"rockusb-loader", "rockusb-maskrom"}:
            if serial in index_by_serial:
                devices[index_by_serial[serial]] = entry
            else:
                index_by_serial[serial] = len(devices)
                devices.append(entry)
            active_known.add(serial)
        elif serial not in active_known:
            index_by_serial[serial] = len(devices)
            devices.append(entry)
            active_known.add(serial)
    if not suppressed:
        _remember_adb_probes(devices)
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
            "aoa_stage_recovery_v1": True, "gsi_execution_evidence_v1": True,
            "aoa_hid_modes_v1": True, "aoa_per_command_v1": True,
            "aoa_affine_mapping_v2": True, "aoa_calibration_focus_v1": True, "aoa_semantic_v1": True}


def _unconfirmed_exit(*commands: CommandResult) -> dict[str, bool]:
    if any(remote_work_unconfirmed(command) for command in commands):
        return {"remote_exit_confirmed": False, "timed_out": any(command.timed_out for command in commands)}
    return {}


# Bootloader 锁定/解锁：进入 bootloader Fastboot 复用 FastbootPreparer
# 默认预算（120s）；OEM/flashing/reboot 各 30s；OEM 生效后等 Android
# 恢复 ADB 的窗口——fastboot 消失不能证明 Android 已启动。
BOOTLOADER_ANDROID_WAIT_SECONDS = 90
BOOTLOADER_ANDROID_POLL_SECONDS = 3


class _BootloaderFlowStoppedError(RuntimeError):
    """本地流程终止信号：一条命令退出未确认，禁止一切后续命令。

    在 FastbootPreparer 看到不可信结果之前抛出，不参与成功或兜底判定。
    """

    def __init__(self, result: CommandResult, stage: str):
        super().__init__(f"{stage} 退出未确认，停止后续命令")
        self.result = result
        self.stage = stage


def _rockchip_bootloader_identity(identity: str) -> bool:
    """可观测信号（serial/board/product）判定 Rockchip：RKxxxx / rockchip。"""
    return bool(re.search(r"rk\d{4}|rockchip", identity or "", re.IGNORECASE))


def _bootloader_side_effect_argv(argv: list[str]) -> bool:
    """副作用命令：fastboot oem/flashing/reboot 与 adb reboot bootloader。"""
    return (
        (len(argv) >= 4 and argv[3] in {"oem", "flashing", "reboot"})
        or (argv[0] == "adb" and argv[3:] == ["reboot", "bootloader"])
    )


BOOTLOADER_FASTBOOTD_WAIT_SECONDS = 60


def _bootloader_lock_unlock_via_fastboot(
    serial: str,
    verb: str,
    validate_fencing: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """锁定/解锁 bootloader：进入 bootloader Fastboot 后按平台下发命令。

    复用 ``FastbootPreparer`` 的模式切换、OEM 命令选择与 uboot 拒绝处理
    （仅明确 unrecognized 才按 profile 换备选命令）。identity（serial +
    ro.board.platform + getvar product）观测到 RKxxxx/rockchip → ``oem``
    命令后单次 reboot 回系统；其他平台保留标准 ``fastboot flashing``。

    安全约束（副作用不可逆）：副作用命令执行前立即 revalidate fencing；
    任何一条命令退出未确认（超时/通道关闭，即使 code=0、即使输出含
    unrecognized）就地截断——不重发、不兜底、不重启，结果带
    ``remote_exit_confirmed: False`` 与 ``retain_lock`` 上报（OEM 已生效
    时附 ``applied_pending_boot``）；OEM 生效但未确认重启回 Android 同样
    按 ``applied_pending_boot`` 报告，绝不重发 reboot。
    """
    output: list[str] = []

    def runner(argv: list[str], timeout: int) -> CommandResult:
        # 探测与副作用共用同一 wrapper：副作用执行前 revalidate；
        # 退出未确认就在 FastbootPreparer 看到之前截断。
        if _bootloader_side_effect_argv(argv) and callable(validate_fencing):
            validate_fencing()
        result = subprocess_runner(argv, timeout)
        if remote_work_unconfirmed(result):
            raise _BootloaderFlowStoppedError(result, " ".join(argv[3:]) or argv[0])
        return result

    def failure_item(**fields: Any) -> dict[str, Any]:
        return {"device": serial, "success": False,
                "output": "\n".join(part for part in output if part), **fields}

    def stopped_item(exc: _BootloaderFlowStoppedError, *, applied: bool = False) -> dict[str, Any]:
        output.append(str(exc))
        return failure_item(**_unconfirmed_exit(exc.result), retain_lock=True,
                            **({"applied_pending_boot": True} if applied else {}))

    def wait_android_started(*, is_user_build: bool = False) -> dict[str, Any]:
        verification = verify_bootloader_reboot(
            serial,
            lambda argv, timeout: run_local_command(argv, timeout=timeout),
            is_user_build=is_user_build,
            android_wait_seconds=BOOTLOADER_ANDROID_WAIT_SECONDS,
            android_poll_seconds=BOOTLOADER_ANDROID_POLL_SECONDS,
            sleep=time.sleep,
            monotonic=time.monotonic,
            adb_ready_check=lambda: _adb_transport_alive(serial),
        )
        output.append(verification.detail)
        if verification.booted:
            return {
                "device": serial,
                "success": True,
                "output": "\n".join(part for part in output if part),
            }
        return failure_item(applied_pending_boot=True)

    preparer = FastbootPreparer(runner, sleep=time.sleep, monotonic=time.monotonic)
    try:
        prepared = preparer.prepare_bootloader(serial)
        if not _rockchip_bootloader_identity(prepared.identity):
            # 非识别平台保留标准 flashing；设备自行完成后续流程，不附加重启。
            completed = runner(["fastboot", "-s", serial, "flashing", verb], 30)
            output.append(completed.output)
            if fastboot_failure_detail(completed) is not None:
                return failure_item()
            return {"device": serial, "success": True,
                    "output": "\n".join(part for part in output if part)}
        output.append(preparer.apply_oem_action(prepared, verb))
    except _BootloaderFlowStoppedError as exc:
        return stopped_item(exc)
    except FastbootPreparationError as exc:
        output.append(str(exc))
        return failure_item()

    # OEM 已生效：委托 FastbootPreparer 完成 fastbootd 衔接与重启（不擦除 userdata）。
    try:
        settled, settle_outputs, settle_error = preparer.settle_fastbootd_and_reboot(
            serial, fastbootd_wait_seconds=BOOTLOADER_FASTBOOTD_WAIT_SECONDS,
        )
    except _BootloaderFlowStoppedError as exc:
        return stopped_item(exc, applied=True)
    output.extend(settle_outputs)
    if not settled:
        output.append(settle_error)
        return failure_item(applied_pending_boot=True)
    return wait_android_started(is_user_build=prepared.is_user_build)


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
    from foundation.devices.action_spec import (
        adb_proxy_forbidden_device_actions as _proxy_forbidden_builder,
    )
    from foundation.devices.action_spec import (
        inspection_device_actions as _inspection_builder,
    )
    _proxy_forbidden = _proxy_forbidden_builder()
    _inspection_actions = _inspection_builder()

    options = options or {}
    batch_boot_errors: dict[str, str] = {}
    if action == "aoa_sequence" and options.get("post_flash_recovery"):
        from .firmware_recovery import is_batch_snapshot, recovery_options, wait_for_boot, wait_for_boot_batch

        if len(device_ids) > 1 or is_batch_snapshot(options["post_flash_recovery"]):
            batch_boot_errors = wait_for_boot_batch(
                options["post_flash_recovery"], device_ids,
                options.get("_validate_fencing"), probe_devices, progress_event_callback,
                kick=_post_flash_boot_kick(),
                boot_completed=_post_flash_boot_completed(),
            )
        else:
            options = {**options, **recovery_options(options["post_flash_recovery"])}
            wait_for_boot(options["post_flash_recovery"], device_ids,
                          options.get("_validate_fencing"), probe_devices, progress_event_callback,
                          kick=_post_flash_boot_kick(),
                          boot_completed=_post_flash_boot_completed())
    elif action == "aoa_sequence" and (
        options.get("automation_recovery_stage")
        or options.get("automation_run_id")
        or options.get("automation_boot_wait")
    ):
        # 自动化主 AOA 恢复与分阶段恢复面对同样的烧写后枚举竞态：设备正在
        # 重启时按串号探测会缺席，一次缺席不应直接判 aoa_failed。统一共用
        # wait_for_boot_identity：等设备回到冻结的物理端口再回放（物理身份变化
        # 仍然拦截）。手动 AOA 排查不带这些字段，不受影响。
        from .firmware_recovery import wait_for_boot_identity

        wait_for_boot_identity(device_ids, str(options.get("usb_port_path") or ""), 60,
                               len(options.get("aoa_commands") or []), options.get("_validate_fencing"),
                               probe_devices, progress_event_callback, kick=_post_flash_boot_kick(),
                               boot_completed=_post_flash_boot_completed())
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
            completed = run_local_command(
                ["adb", "-s", serial, "shell", WAKE_SCREEN_SHELL_COMMAND], timeout=25)
            results.append({
                **wake_screen_result(serial, completed.ok, (completed.stdout or completed.stderr or "").strip()),
                **_unconfirmed_exit(completed),
            })
        return {"results": results, "summary": {"total": len(results),
                "success": sum(bool(item["success"]) for item in results),
                "failed": sum(not item["success"] for item in results)}}
    serials = []
    for device_id in device_ids:
        serial = str(device_id).split(":", 1)[-1]
        if serial in batch_boot_errors:
            serials.append(serial)
            continue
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
    if expected_port:
        from .aoa_usb import same_physical_usb_port

        if any(not same_physical_usb_port(expected_port, str((attached[s].get("properties") or {}).get("usb") or ""))
               for s in serials):
            raise ValueError("physical USB identity differs from the reserved device")
    if action in _inspection_actions:
        if len(serials) != 1:
            raise ValueError(f"{action} requires exactly one device")
        from .android_inspection import execute_inspection_action

        return execute_inspection_action(action, serials[0], options)
    if action == "scrcpy_start":
        executable = env_get("GMS_WORKER_SCRCPY_PATH") or shutil.which("scrcpy")
        if not executable:
            from foundation.media.scrcpy_runtime import ensure_scrcpy_binary

            tools_dir = Path(env_get("GMS_PROJECT_ROOT") or Path(__file__).resolve().parent.parent) / "tools"
            try:
                executable = str(ensure_scrcpy_binary(tools_dir))
            except (OSError, RuntimeError, tarfile.TarError) as error:
                raise RuntimeError(f"scrcpy first-use download/install failed: {error}") from error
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
            process = start_detached_process(
                # argv 列表启动 Worker 本机解析出的 scrcpy 可执行文件，
                # 无 shell；serial 来自主机侧已登记设备清单。
                [executable, "-s", serial, "--window-title", f"GMS {serial}",  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-tainted-env-args.dangerous-subprocess-use-tainted-env-args
                 "--window-x", str(x_offset), "--window-y", str(start_y),
                 "--window-width", str(window_width), "--window-height", str(window_height),
                 "--max-size", "800", "--no-audio"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env=env,
            )
            results.append({"device": serial, "success": True, "pid": process.pid,
                            "already_running": False, "display": display})
        return {"results": results, "summary": {"total": len(results),
                "success": sum(bool(item["success"]) for item in results), "failed": 0}}
    if action == "screenshot":
        if len(serials) != 1:
            raise ValueError("screenshot requires exactly one device")
        # PNG bytes must stay byte-exact for the data URL.
        completed = run_checked_command(
            ["adb", "-s", serials[0], "exec-out", "screencap", "-p"], timeout=30, text=False)
        if completed.code != 0 or not completed.stdout_bytes:
            raise RuntimeError((completed.stderr_bytes or b"screenshot failed").decode(errors="replace"))
        return {"serial": serials[0], "image": "data:image/png;base64," +
                base64.b64encode(completed.stdout_bytes).decode("ascii")}
    if action == "layout":
        if len(serials) != 1:
            raise ValueError("layout requires exactly one device")
        serial = serials[0]
        remote = f"/data/local/tmp/gms-layout-{os.getpid()}.xml"
        dump = run_local_command(["adb", "-s", serial, "shell", "uiautomator", "dump", remote], timeout=30)
        read = run_local_command(["adb", "-s", serial, "exec-out", "cat", remote], timeout=30)
        run_local_command(["adb", "-s", serial, "shell", "rm", "-f", remote], timeout=10)
        if not dump.ok or not read.ok or not read.stdout.strip():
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
        if action == "aoa_sequence" and (len(serials) > 1 or bool(options.get("per_device_options"))):
            return _execute_parallel_aoa_sequence(
                device_ids, serials, attached, options,
                progress_event_callback=progress_event_callback,
                boot_errors=batch_boot_errors,
            )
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
                          options.get("_validate_fencing"), serial=serials[0]):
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
        completed = run_local_command(["adb", "-s", serials[0], "shell", "input", "tap", str(x), str(y)], timeout=15)
        return {"serial": serials[0], "x": x, "y": y, "success": completed.ok,
                "output": (completed.stdout or completed.stderr).strip(), **_unconfirmed_exit(completed)}
    if action == "wifi":
        ssid = str(options.get("ssid") or "")
        password = str(options.get("password") or "")
        remote_cmd = wifi_connect_shell_command(ssid, password)
        verified_mode = options.get("verify_wifi") is True
        if verified_mode and len(serials) != 1:
            raise ValueError("Verified Wi-Fi requires one target device")
        validate_fencing = options.get("_validate_fencing")
        if verified_mode and not callable(validate_fencing):
            raise ValueError("Verified Wi-Fi requires active device fencing")
        results = []
        for serial in serials:
            if callable(validate_fencing):
                validate_fencing()
            enabled = run_local_command(
                ["adb", "-s", serial, "shell", *WIFI_ENABLE_SHELL_COMMAND.split()], timeout=20)
            if callable(validate_fencing):
                validate_fencing()
            if verified_mode and (not enabled.ok or remote_work_unconfirmed(enabled)):
                detail = (enabled.stderr or enabled.stdout or "set-wifi-enabled failed").strip()
                results.append({"device": serial, "success": False, "verified": False,
                                "ssid": ssid, "reason": "wifi_enable_failed",
                                "output": detail[:400], **_unconfirmed_exit(enabled)})
                continue
            connected = run_local_command(
                ["adb", "-s", serial, "shell"], input_text=remote_cmd + "\n", timeout=30,
            )
            if verified_mode:
                verified = False
                last_status = ""
                reason = ""
                if connected.ok and not remote_work_unconfirmed(connected):
                    deadline = time.monotonic() + 45
                    while time.monotonic() < deadline:
                        validate_fencing()
                        observed = run_local_command(["adb", "-s", serial, "shell", "cmd", "wifi", "status"], timeout=5)
                        connectivity = run_local_command(["adb", "-s", serial, "shell", "dumpsys", "connectivity"], timeout=5)
                        if observed.ok and connectivity.ok and wifi_connection_verified(ssid, observed.stdout, connectivity.stdout):
                            verified = True
                            break
                        if observed.ok:
                            headline = next((line.strip() for line in observed.stdout.splitlines() if line.strip()), "")
                            last_status = headline[:200]
                        time.sleep(2)
                    if not verified:
                        reason = (
                            f"timed out waiting for validated Wi-Fi on '{ssid}'"
                            + (f" (last status: {last_status})" if last_status else "")
                        )
                else:
                    detail = (connected.stderr or connected.stdout or "connect-network command failed").strip()
                    reason = f"connect-network failed: {detail[:200]}"
                results.append({"device": serial, "success": verified, "verified": verified,
                                "ssid": ssid,
                                **({} if verified else {"reason": reason, "output": reason}),
                                **_unconfirmed_exit(enabled, connected)})
                continue
            results.append({"device": serial,
                "success": enabled.ok and connected.ok,
                "output": "\n".join(filter(None, [enabled.stdout, enabled.stderr,
                                                    connected.stdout, connected.stderr])).strip(),
                **_unconfirmed_exit(enabled, connected)})
        return {"results": results, "summary": {"total": len(results),
                "success": sum(bool(item["success"]) for item in results),
                "failed": sum(not item["success"] for item in results)}}
    if action == "factory_reset":
        validate_fencing = options.get("_validate_fencing")

        def run_reset_command(argv: list[str], timeout: int) -> CommandResult:
            return run_local_command(argv, timeout=timeout)

        results = []
        for serial in serials:
            reset = factory_reset_with_runner(
                serial, run_reset_command,
                validate_fencing=validate_fencing if callable(validate_fencing) else None,
            )
            results.append({
                "device": serial, "success": reset.success, "output": reset.output,
                **({"retain_lock": True, "remote_exit_confirmed": False,
                    "timed_out": reset.timed_out} if reset.unconfirmed else {}),
            })
        return {"results": results, "summary": {"total": len(results),
                "success": sum(bool(item["success"]) for item in results),
                "failed": sum(not item["success"] for item in results)}}
    if action in {"bootloader_lock", "bootloader_unlock"}:
        # 手动锁定/解锁走完整 FastbootPreparer 流程（进入等待、平台 OEM
        # 路由、退出未确认即停），不再盲目直发 flashing 命令。
        verb = "lock" if action == "bootloader_lock" else "unlock"
        results = [
            _bootloader_lock_unlock_via_fastboot(
                serial, verb, options.get("_validate_fencing"))
            for serial in serials
        ]
        return {"results": results, "summary": {"total": len(results),
                "success": sum(bool(item["success"]) for item in results),
                "failed": sum(not item["success"] for item in results)}}
    results = []
    for serial in serials:
        commands: list[list[str]]
        if action in {"reboot", "reboot_bootloader", "reboot_recovery", "reboot_fastbootd"}:
            target = {"reboot": "", "reboot_bootloader": "bootloader",
                      "reboot_recovery": "recovery", "reboot_fastbootd": "fastboot"}[action]
            state = attached[serial].get("state")
            if state in {"rockusb-loader", "loader", "maskrom"}:
                if action != "reboot":
                    results.append({"device": serial, "success": False,
                                    "output": "requested reboot mode requires an ADB or Fastboot connection"})
                    continue
                results.append(_reboot_rockusb_loader(serial, options.get("_validate_fencing")))
                continue
            if state == "fastboot":
                if action not in {"reboot", "reboot_fastbootd"}:
                    results.append({"device": serial, "success": False,
                                    "output": "requested reboot mode requires an ADB connection"})
                    continue
                commands = [["fastboot", "-s", serial, "reboot"] + ([target] if target else [])]
            else:
                commands = [["adb", "-s", serial, "reboot"] + ([target] if target else [])]
        elif action == "remount":
            commands = [["adb", "-s", serial, "root"], ["adb", "-s", serial, "remount"]]
        elif action == "get_properties":
            commands = [["adb", "-s", serial, "shell", "getprop"]]
        elif action == "bootloader_status":
            commands = [["adb", "-s", serial, "shell", "getprop", "ro.boot.verifiedbootstate"]]
        else:
            raise ValueError(f"unsupported device action: {action}")
        output = []
        success = True
        for argv in commands:
            if callable(options.get("_validate_fencing")):
                options["_validate_fencing"]()
            completed = run_local_command(argv, timeout=30)
            output.append((completed.stdout or completed.stderr).strip())
            if not completed.ok:
                success = False
                break
        results.append({"device": serial, "success": success, "output": "\n".join(output),
                        **_unconfirmed_exit(completed)})
    return {"results": results, "summary": {"total": len(results),
            "success": sum(bool(item["success"]) for item in results),
            "failed": sum(not item["success"] for item in results)}}


def _run_with_output_stream(
    argv: list[str], *, timeout: int, on_output: Callable[[str, bool], None] | None,
    use_pty: bool = False,
) -> CommandResult:
    if on_output is None:
        return run_local_command(argv, timeout=timeout)
    return run_local_stream(
        argv,
        timeout=timeout,
        on_line=lambda line: on_output(line, False),
        use_pty=use_pty,
    )


def _loader_listing_error(listed: CommandResult, count: int | None) -> str:
    """Preserve the raw rkdeveloptool listing in loader-count failures."""
    return format_rockusb_loader_listing_error(
        listed.stdout or listed.stderr or "",
        ok=listed.ok,
        count=count,
    )


def _resolve_upgrade_tool() -> Path:
    bundled = Path(__file__).resolve().parent.parent / "tools" / "upgrade_tool"
    tool = Path(env_get("GMS_WORKER_UPGRADE_TOOL", str(bundled))).resolve()
    if not tool.is_file() or not os.access(tool, os.X_OK):
        raise RuntimeError("upgrade_tool is not installed on this Worker")
    return tool


def _reboot_rockusb_loader(
    serial: str,
    validate_fencing: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Reset a target RockUSB Loader device via ``upgrade_tool [-s <LocationID>] rd``."""
    try:
        tool = _resolve_upgrade_tool()
    except RuntimeError as exc:
        return {"device": serial, "success": False, "output": str(exc)}
    listed = run_local_command([str(tool), "ld"], timeout=20)
    count = parse_rockusb_ld_count(listed.stdout or "")
    ready, location_id, _ = resolve_rockusb_target_location(listed.stdout or "", serial=serial)
    if not listed.ok or not ready:
        return {"device": serial, "success": False, "output": _loader_listing_error(listed, count)}
    if callable(validate_fencing):
        validate_fencing()
    argv = [str(tool), "-s", location_id, "rd"] if location_id else [str(tool), "rd"]
    completed = run_local_command(argv, timeout=30)
    return {
        "device": serial,
        "success": completed.ok,
        "output": (completed.stdout or completed.stderr or "").strip(),
        **_unconfirmed_exit(completed),
    }


def _execute_parallel_aoa_sequence(
    device_ids: list[str],
    serials: list[str],
    attached: dict[str, dict[str, Any]],
    options: dict[str, Any],
    *,
    progress_event_callback: Callable[[dict], None] | None = None,
    boot_errors: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Run multi-device AOA replay concurrently with a host ADB suppression barrier.

    Phase 1: Hold one batch-level ADB suppression session so ``adb server`` stays
    stopped while all devices run AOAv2 HID replay + ``restore_native_mode`` in
    parallel (each bound to its own physical USB port via ``ContextVar``).
    Barrier: Wait for every device to finish Phase 1 and release suppression.
    Phase 2: Concurrently run ``verify_aoa_adb_recovery`` for all Phase-1 winners.
    """
    from .adb_suppression import begin_suppression
    from .aoa_actions import AoaError, verify_aoa_adb_recovery
    from .aoa_diagnostics import failure_detail
    from .aoa_subprocess import run_aoa_sequence_subprocess
    from .aoa_usb import bind_usb

    per_device_opts = options.get("per_device_options") or {}
    validate_fencing = options.get("_validate_fencing")
    max_workers = min(max(len(serials), 1), 4)

    def _opts_for(device_id: str, serial: str) -> dict[str, Any]:
        sub = per_device_opts.get(device_id) or per_device_opts.get(serial)
        return {**options, **sub} if isinstance(sub, dict) else options

    def _port_for(dev_opts: dict[str, Any], serial: str) -> str:
        return str(
            dev_opts.get("usb_port_path")
            or ((attached.get(serial) or {}).get("properties") or {}).get("usb")
            or ""
        )

    suppress_now = bool(options.get("suppress_adb_daemon"))
    gate = options.get("suppress_adb_daemon_gate")
    if suppress_now and callable(gate):
        try:
            suppress_now = bool(gate())
        except Exception:
            logger.warning("parallel AOA adb suppression gate raised; suppression disabled", exc_info=True)
            suppress_now = False

    phase1_results: dict[str, dict[str, Any]] = {}
    reconcile_devices: list[str] = []
    failed_boot = dict(boot_errors or {})
    for ser, err in failed_boot.items():
        phase1_results[ser] = {
            "serial": ser,
            "success": False,
            "adb_recovered": False,
            "replay_completed": False,
            "reconcile_required": False,
            "error": err,
        }
    active_pairs = [
        (dev_id, ser)
        for dev_id, ser in zip(device_ids, serials)
        if ser not in failed_boot
    ]
    batch_adb_session = begin_suppression() if (suppress_now and active_pairs) else None
    try:
        def _replay_one(device_id: str, serial: str) -> tuple[str, dict[str, Any]]:
            dev_opts = _opts_for(device_id, serial)
            if dev_opts.get("aoa_semantic_plan") is not None:
                return serial, {
                    "serial": serial,
                    "success": False,
                    "adb_recovered": False,
                    "replay_completed": False,
                    "reconcile_required": False,
                    "error": "parallel AOA sequence does not support semantic observation plans",
                }
            dev_port = _port_for(dev_opts, serial)

            def _emit(event: dict) -> None:
                if callable(progress_event_callback):
                    progress_event_callback({
                        **event,
                        "device": serial,
                        "command": f"[{serial}] {event.get('command', '')}".strip(),
                    })

            try:
                res = run_aoa_sequence_subprocess(
                    serial,
                    [str(item) for item in dev_opts.get("aoa_commands") or []],
                    int(dev_opts.get("wait_adb_seconds") or 0),
                    usb_port_path=dev_port,
                    on_event=_emit,
                    validate_fencing=validate_fencing,
                    suppress_adb_daemon=False,
                    touch_mode=dev_opts.get("aoa_hid_touch_mode", "pointer"),
                    hid_settle_seconds=dev_opts.get("aoa_hid_settle_seconds", 2),
                    session_mode=dev_opts.get("aoa_hid_session_mode", "continuous"),
                    touch_mapping=dev_opts.get("aoa_touch_mapping"),
                    source_touch_mapping=dev_opts.get("aoa_source_touch_mapping"),
                    mapping_policy=str(dev_opts.get("aoa_mapping_policy") or ""),
                    defer_adb_wait=True,
                )
                return serial, res
            except AoaError as exc:
                details = getattr(exc, "cleanup_errors", [])
                receipt = getattr(exc, "aoa_result", {})
                context = failure_detail(receipt)
                message = str(exc) + (f"; {context}" if context else "")
                message += f"; cleanup diagnostics: {details}" if details else ""
                return serial, {
                    **receipt,
                    "serial": serial,
                    "success": False,
                    "adb_recovered": False,
                    "replay_completed": False,
                    "cleanup_errors": details,
                    "reconcile_required": bool(details) or bool(receipt.get("reconcile_required")),
                    "error": message,
                }
            except Exception as exc:
                return serial, {
                    "serial": serial,
                    "success": False,
                    "adb_recovered": False,
                    "replay_completed": False,
                    "reconcile_required": True,
                    "error": str(exc),
                }

        if active_pairs:
            with ThreadPoolExecutor(max_workers=min(len(active_pairs), max_workers)) as pool:
                futures = [pool.submit(_replay_one, dev_id, ser) for dev_id, ser in active_pairs]
                for future in as_completed(futures):
                    ser, res = future.result()
                    phase1_results[ser] = res
    finally:
        if batch_adb_session is not None:
            batch_adb_session.end()

    # Phase 2: All devices have exited accessory mode and global ADB suppression
    # is released. Now concurrently verify authorized ADB + native USB restoration.
    verify_targets = [
        (dev_id, ser, _opts_for(dev_id, ser))
        for dev_id, ser in zip(device_ids, serials)
        if phase1_results.get(ser, {}).get("replay_completed") is True
        and int(_opts_for(dev_id, ser).get("wait_adb_seconds") or 0) > 0
    ]

    def _verify_one(device_id: str, serial: str, dev_opts: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        dev_port = _port_for(dev_opts, serial)
        res = dict(phase1_results[serial])
        try:
            with bind_usb(dev_port, validate_fencing, serial=serial):
                verify_aoa_adb_recovery(serial, int(dev_opts.get("wait_adb_seconds") or 0), res)
            return serial, res
        except Exception as exc:
            res["success"] = False
            res["adb_recovered"] = False
            res["error"] = str(exc)
            return serial, res

    if verify_targets:
        with ThreadPoolExecutor(max_workers=min(len(verify_targets), 4)) as pool:
            futures = [pool.submit(_verify_one, dev_id, ser, dev_opts) for dev_id, ser, dev_opts in verify_targets]
            for future in as_completed(futures):
                ser, res = future.result()
                phase1_results[ser] = res

    errors: list[str] = []
    for ser in serials:
        res = phase1_results.get(ser) or {"serial": ser, "success": False, "error": "missing AOA result"}
        if res.get("reconcile_required") or res.get("cleanup_errors") or res.get("native_mode_restored") is False:
            reconcile_devices.append(ser)
        if res.get("success") is not True:
            errors.append(f"[{ser}] {res.get('error') or 'AOA recovery failed'}")

    all_ok = bool(serials) and all(phase1_results.get(ser, {}).get("success") is True for ser in serials)
    all_adb = bool(serials) and all(phase1_results.get(ser, {}).get("adb_recovered") is True for ser in serials)
    all_replayed = bool(serials) and all(phase1_results.get(ser, {}).get("replay_completed") is True for ser in serials)
    return {
        "success": all_ok,
        "adb_recovered": all_adb,
        "replay_completed": all_replayed,
        "native_mode_restored": all(phase1_results.get(ser, {}).get("native_mode_restored", True) for ser in serials),
        "reconcile_required": bool(reconcile_devices),
        "reconcile_devices": sorted(set(reconcile_devices)),
        "execution_mode": "parallel-barrier-aoa",
        "results": phase1_results,
        "error": "" if all_ok else "; ".join(errors),
    }


def _wait_until_single_loader(tool: Path, serial: str = "", *, require_location_id: bool = False) -> str | None:
    """Poll the RockUSB listing until the target loader is uniquely addressable.

    Returns ``LocationID`` when ``-s <LocationID>`` is required to disambiguate
    the target ``SerialNo`` among multiple connected RockUSB devices, or ``None``
    when only a single unambiguous RockUSB device is attached (unless
    ``require_location_id=True`` for concurrent multi-device flashing, in which
    case an explicit ``LocationID`` is mandatory). Refuses immediately when
    multiple RockUSB devices cannot be disambiguated by ``SerialNo``.
    """
    def _probe() -> tuple[bool, tuple[CommandResult, int | None, str | None]]:
        listed = run_local_command([str(tool), "ld"], timeout=20)
        count = parse_rockusb_ld_count(listed.stdout or "")
        ready, location_id, fatal_ambiguity = resolve_rockusb_target_location(
            listed.stdout or "",
            serial=serial,
            require_explicit_identity=require_location_id,
        )
        if listed.ok and ready:
            return True, (listed, count, location_id)
        if fatal_ambiguity:
            raise RuntimeError(_loader_listing_error(listed, count))
        return False, (listed, count, None)

    ready, (listed, count, location_id) = poll_until(
        _probe, timeout=60, interval=3, monotonic=time.monotonic, sleep=time.sleep,
    )
    if not ready:
        raise RuntimeError(_loader_listing_error(listed, count))
    return location_id


def _wait_for_worker_loader_exit(tool: Path, serial: str, *, timeout: float = 30.0) -> tuple[bool, str]:
    """Verify that the flashed serial has left RockUSB Loader mode."""
    from foundation.devices.firmware_flash_policy import parse_rockusb_ld_devices

    def _probe() -> tuple[bool, str]:
        listed = run_local_command([str(tool), "ld"], timeout=15)
        if not listed.ok:
            return False, (listed.stderr or listed.stdout or "upgrade_tool ld failed").strip()
        loaders = parse_rockusb_ld_devices(listed.stdout or "")
        if not loaders:
            return True, ""
        # When SerialNo is reported, only check the flashed serial (concurrent-safe).
        if any(entry.get("serial") for entry in loaders):
            if any(entry.get("serial") == serial for entry in loaders):
                return False, f"device {serial} still present in RockUSB Loader"
            return True, ""
        return False, f"RockUSB Loader still active ({len(loaders)} device(s))"

    exited, detail = poll_until(
        _probe, timeout=timeout, interval=2, monotonic=time.monotonic, sleep=time.sleep,
    )
    return exited, detail


def flash_firmware(config: WorkerConfig, firmware: Path, device_ids: list[str],
                   on_output=None) -> dict[str, Any]:
    """Flash exactly one locally attached device using a Worker-local image."""
    from foundation.devices.usb_classification import (
        PROTOCOL_STATE_ROCKUSB_LOADER,
        PROTOCOL_STATE_ROCKUSB_MASKROM,
        is_maskrom_synthetic_id,
        normalize_protocol_state,
        rockusb_flash_guard,
    )

    if len(device_ids) == 0:
        raise ValueError("firmware flashing requires at least one device")
    if len(device_ids) > 1:
        return _flash_firmware_parallel(config, firmware, device_ids, on_output=on_output)
    raw_device_id = str(device_ids[0]).strip()
    serial = raw_device_id if is_maskrom_synthetic_id(raw_device_id) else raw_device_id.split(":", 1)[-1]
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
    tool = Path(env_get("GMS_WORKER_UPGRADE_TOOL", str(bundled))).resolve()
    if not tool.is_file() or not os.access(tool, os.X_OK):
        raise RuntimeError("upgrade_tool is not installed on this Worker")
    def _emit(message: str) -> None:
        if callable(on_output):
            on_output(message, False)

    device_proto = normalize_protocol_state(attached[serial].get("state"))
    already_in_rockusb = device_proto in {
        PROTOCOL_STATE_ROCKUSB_LOADER,
        PROTOCOL_STATE_ROCKUSB_MASKROM,
    }
    if not already_in_rockusb:
        _emit(f"[{serial}] 正在预检固件镜像...")
        sfi = run_local_command([str(tool), "SFI", str(firmware)], timeout=60)
        if not sfi.ok:
            from foundation.tradefed.common_utils import strip_ansi_codes

            detail = strip_ansi_codes(sfi.output or "").strip()
            raise RuntimeError(
                f"firmware validation failed before reboot: {detail}" if detail else "firmware validation failed before reboot"
            )
    if device_proto == "fastboot":
        _emit(f"[{serial}] 设备处于 Fastboot 模式，正在重启回到 ADB...")
        run_local_command(["fastboot", "-s", serial, "reboot"], timeout=30)
        deadline = time.monotonic() + 120
        while True:
            adb_devices = run_local_command(["adb", "devices"], timeout=10)
            states = {
                parts[0]: parts[1]
                for line in (adb_devices.stdout or "").splitlines()[1:]
                if len(parts := line.split()) >= 2
            }
            if adb_devices.ok and states.get(serial) == "device":
                break
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    "Fastboot device did not return to ADB; enter Loader/MaskROM manually"
                )
            time.sleep(2)
    if not already_in_rockusb:
        _emit(f"[{serial}] 正在执行 adb reboot loader，切换设备进入烧写模式...")
        reboot = run_local_command(["adb", "-s", serial, "reboot", "loader"], timeout=30)
        if not reboot.ok:
            raise RuntimeError((reboot.stderr or reboot.stdout or "failed to enter loader").strip())
    # 固定 argv 调用 Worker 本机 upgrade_tool，无 shell；同时持锁屏蔽后台
    # MaskROM 周期性 upgrade_tool ld 探测，防止 libusb 并发抢占。
    with rockusb_flash_guard():
        _emit(f"[{serial}] 正在等待 RockUSB Loader/MaskROM 设备就绪...")
        location_id = _wait_until_single_loader(tool, serial=serial)
        location_note = f" (LocationID={location_id})" if location_id else ""
        _emit(f"[{serial}] Loader 设备已就绪{location_note}，开始调用 upgrade_tool 烧写固件: {firmware.name}")
        burn_argv = (
            [str(tool), "-s", location_id, "uf", str(firmware)]
            if location_id
            else [str(tool), "uf", str(firmware)]
        )
        completed = _run_with_output_stream(burn_argv, timeout=1800,
                                            on_output=on_output, use_pty=True)
    from foundation.tradefed.common_utils import strip_ansi_codes

    clean_output = strip_ansi_codes(completed.output or "")
    confirmed = completed.ok and not remote_work_unconfirmed(completed)
    return {"device": serial, "success": confirmed,
            "exit_code": completed.code, "output": clean_output[-20000:],
            **_unconfirmed_exit(completed)}


def _flash_firmware_parallel(
    config: WorkerConfig,
    firmware: Path,
    device_ids: list[str],
    on_output=None,
) -> dict[str, Any]:
    """Flash multiple locally attached devices concurrently via ``upgrade_tool -s <LocationID>``."""
    from foundation.devices.usb_classification import (
        PROTOCOL_STATE_ROCKUSB_LOADER,
        PROTOCOL_STATE_ROCKUSB_MASKROM,
        is_maskrom_synthetic_id,
        normalize_protocol_state,
        rockusb_flash_guard,
    )
    from foundation.tradefed.common_utils import strip_ansi_codes

    serials = [
        str(raw).strip() if is_maskrom_synthetic_id(str(raw).strip()) else str(raw).strip().split(":", 1)[-1]
        for raw in device_ids
    ]
    attached = {item["serial"]: item for item in probe_devices()}
    for serial in serials:
        if serial not in attached:
            raise ValueError(f"device is not attached to this Worker: {serial}")
        if attached[serial].get("transport") == "adb_proxy":
            raise ValueError(f"firmware flashing requires a device attached by local USB: {serial}")
    firmware = firmware.resolve()
    allowed_root = (config.data_root / "firmware").resolve()
    if not firmware.is_file() or not firmware.is_relative_to(allowed_root):
        raise ValueError("firmware is outside the Worker staging root")
    bundled = Path(__file__).resolve().parent.parent / "tools" / "upgrade_tool"
    tool = Path(env_get("GMS_WORKER_UPGRADE_TOOL", str(bundled))).resolve()
    if not tool.is_file() or not os.access(tool, os.X_OK):
        raise RuntimeError("upgrade_tool is not installed on this Worker")

    def _emit(message: str, is_err: bool = False) -> None:
        if callable(on_output):
            on_output(message, is_err)

    protos = {s: normalize_protocol_state(attached[s].get("state")) for s in serials}
    rockusb_states = {PROTOCOL_STATE_ROCKUSB_LOADER, PROTOCOL_STATE_ROCKUSB_MASKROM}
    if any(protos[s] not in rockusb_states for s in serials):
        _emit(f"[batch] 正在预检固件镜像 ({len(serials)} 台设备并行烧写)...")
        sfi = run_local_command([str(tool), "SFI", str(firmware)], timeout=60)
        if not sfi.ok:
            detail = strip_ansi_codes(sfi.output or "").strip()
            raise RuntimeError(
                f"firmware validation failed before reboot: {detail}" if detail else "firmware validation failed before reboot"
            )

    def _prepare_loader(serial: str) -> tuple[str, str | None]:
        proto = protos[serial]
        if proto in rockusb_states:
            return serial, None
        if proto == "fastboot":
            _emit(f"[{serial}] 设备处于 Fastboot 模式，正在重启回到 ADB...")
            run_local_command(["fastboot", "-s", serial, "reboot"], timeout=30)

            def _adb_ready() -> tuple[bool, None]:
                adb_devices = run_local_command(["adb", "devices"], timeout=10)
                states = {
                    parts[0]: parts[1]
                    for line in (adb_devices.stdout or "").splitlines()[1:]
                    if len(parts := line.split()) >= 2
                }
                return bool(adb_devices.ok and states.get(serial) == "device"), None

            ready, _ = poll_until(
                _adb_ready, timeout=120, interval=2, monotonic=time.monotonic, sleep=time.sleep,
            )
            if not ready:
                return serial, "Fastboot device did not return to ADB; enter Loader/MaskROM manually"
        _emit(f"[{serial}] 正在执行 adb reboot loader，切换设备进入烧写模式...")
        reboot = run_local_command(["adb", "-s", serial, "reboot", "loader"], timeout=30)
        if not reboot.ok:
            return serial, (reboot.stderr or reboot.stdout or "failed to enter loader").strip()
        return serial, None

    prep_errors: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=min(len(serials), 4)) as pool:
        for serial, err in pool.map(lambda s: _prepare_loader(s), serials):
            if err:
                prep_errors[serial] = err

    def _flash_one(serial: str) -> dict[str, Any]:
        if serial in prep_errors:
            return {"device": serial, "success": False, "stage": "ENTER_LOADER", "error": prep_errors[serial]}
        try:
            _emit(f"[{serial}] 正在等待 RockUSB LocationID 就绪...")
            location_id = _wait_until_single_loader(tool, serial=serial, require_location_id=True)
            assert location_id
            _emit(f"[{serial}] Loader 已就绪 (LocationID={location_id})，开始并行烧写: {firmware.name}")
            burn_argv = [str(tool), "-s", location_id, "uf", str(firmware)]
            completed = _run_with_output_stream(
                burn_argv, timeout=1800,
                on_output=lambda line, is_err, _s=serial: _emit(f"[{_s}] {line}", is_err),
                use_pty=True,
            )
            clean_output = strip_ansi_codes(completed.output or "")
            confirmed = completed.ok and not remote_work_unconfirmed(completed)
            stage = "SUCCEEDED" if confirmed else "FLASHING"
            error_text = "" if confirmed else (clean_output[-1000:] or "firmware flash failed")
            if confirmed:
                exited, exit_detail = _wait_for_worker_loader_exit(tool, serial)
                if not exited:
                    confirmed = False
                    stage = "EXIT_LOADER"
                    error_text = f"烧写后设备未退出 Loader 模式: {exit_detail}"
            return {
                "device": serial,
                "location_id": location_id,
                "success": confirmed,
                "stage": stage,
                "exit_code": completed.code,
                "output": clean_output[-20000:],
                "error": error_text,
                **_unconfirmed_exit(completed),
            }
        except Exception as exc:
            return {"device": serial, "success": False, "stage": "WAIT_LOADER", "error": str(exc)}

    results_by_serial: dict[str, dict[str, Any]] = {}
    with rockusb_flash_guard(), ThreadPoolExecutor(max_workers=min(len(serials), 4)) as pool:
        futures = {pool.submit(_flash_one, s): s for s in serials}
        for future in as_completed(futures):
            row = future.result()
            results_by_serial[row["device"]] = row

    ordered_results = [results_by_serial[s] for s in serials]
    all_ok = all(row.get("success") is True for row in ordered_results)
    reconcile_devices = [
        str(row["device"]) for row in ordered_results if row.get("remote_exit_confirmed") is False
    ]
    errors = [f"[{row['device']}] {row.get('error') or 'flash failed'}" for row in ordered_results if not row.get("success")]
    return {
        "device": ",".join(serials),
        "devices": serials,
        "success": all_ok,
        "execution_mode": "parallel-rockusb",
        "results": ordered_results,
        "reconcile_devices": reconcile_devices,
        **({"remote_exit_confirmed": False} if reconcile_devices else {}),
        "exit_code": 0 if all_ok else next((int(r.get("exit_code") or 1) for r in ordered_results if not r.get("success")), 1),
        "output": "\n".join(f"[{r['device']}] {'OK' if r.get('success') else r.get('error', 'FAILED')}" for r in ordered_results),
        "error": "" if all_ok else "; ".join(errors),
    }


def flash_gsi(config: WorkerConfig, system_img: Path | None, vendor_img: Path | None,
              device_ids: list[str], on_output=None, *, gki: bool | None = None,
              usb_port_path: str = "", expected_sha256: dict | None = None,
              validate_fencing: Callable[[], None] | None = None) -> dict[str, Any]:
    if len(device_ids) != 1:
        raise ValueError("GSI flashing requires exactly one device")
    if vendor_img:
        vendor_partition(str(vendor_img), gki=gki)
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
    install_root = Path(env_get("GMS_PROJECT_ROOT") or Path(__file__).resolve().parent.parent)
    script = install_root / "scripts/execution" / "run_GSI_Burn.sh"
    if not script.is_file():
        raise RuntimeError("GSI burn script is not installed on Worker")
    misc_img = install_root / "tools" / "misc.img"
    if not misc_img.is_file():
        raise RuntimeError("misc.img is not installed on Worker")
    hashes = {}
    targets = {}
    if expected_sha256 is not None:
        from foundation.devices.firmware_flash_policy import gsi_partition_targets
        from foundation.storage.files import sha256_file

        from .aoa_usb import same_physical_usb_port

        if not usb_port_path or not callable(validate_fencing):
            raise ValueError("ATS GSI requires a frozen USB port and active fencing")
        if not same_physical_usb_port(usb_port_path, str((attached[serial].get("properties") or {}).get("usb") or "")):
            raise ValueError("GSI device physical identity changed")
        hashes = {kind: sha256_file(image) for kind, image in
                  (("system", system_img), ("vendor", vendor_img)) if image is not None}
        if hashes != expected_sha256:
            raise ValueError("GSI Worker input differs from sealed image digest")
        targets = gsi_partition_targets(hashes, gki)

    def fenced_runner(argv, timeout):
        if callable(validate_fencing):
            validate_fencing()
        return subprocess_runner(argv, timeout)

    prepared = FastbootPreparer(
        fenced_runner if validate_fencing else subprocess_runner,
        on_status=(lambda line: on_output(line, False)) if on_output else None,
    ).prepare_gsi_fastbootd(serial)
    argv = build_gsi_burn_argv(
        str(script),
        serial,
        prepared.oem_argument("unlock"),
        system_img=str(system_img) if system_img else "",
        misc_img=str(misc_img),
        vendor_img=str(vendor_img) if vendor_img else "",
        gki=gki,
        defer_reboot=False,
    )
    if callable(validate_fencing):
        validate_fencing()
    completed = _run_with_output_stream(argv, timeout=1800, on_output=on_output)
    confirmed = completed.ok and not remote_work_unconfirmed(completed)
    result = {"device": serial, "success": confirmed,
              "exit_code": completed.code, "output": completed.output[-20000:],
              **({} if confirmed else {"error": diagnose_gsi_burn_failure(completed.output)}),
              **_unconfirmed_exit(completed)}
    if confirmed and expected_sha256 is not None:
        result["partition_execution"] = {
            "version": 1, "serial": serial, "usb_port_path": usb_port_path,
            "sha256": hashes, "targets": targets, "verification": "fastboot_exit_confirmed",
        }
    return result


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
                is_dir = entry.is_dir(follow_symlinks=True)
            except OSError:
                continue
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
