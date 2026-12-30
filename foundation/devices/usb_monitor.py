"""Unified full-protocol USB device monitor (udev netlink + polling fallback).

Shared by Controller and Worker processes so every host observes ADB, Fastboot,
RockUSB Loader, serial-less MaskROM, and USB-only (AOA) state transitions
through the exact same event/debounce engine.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from foundation.devices.usb_classification import (
    invalidate_maskrom_cache,
    normalize_protocol_state,
)


logger = logging.getLogger(__name__)

try:
    import pyudev  # type: ignore[import-not-found]
    HAS_PYUDEV = True
except ImportError:
    pyudev = None
    HAS_PYUDEV = False


DeviceSnapshot = dict[str, str]
RawDeviceSnapshot = (
    Mapping[str, Any]
    | Iterable[str]
    | Iterable[Mapping[str, Any]]
)


def normalize_device_snapshot(raw: RawDeviceSnapshot | None) -> DeviceSnapshot:
    """Normalize a getter output into ``{device_id: protocol_state}``."""
    if raw is None:
        return {}
    if isinstance(raw, Mapping):
        snapshot: DeviceSnapshot = {}
        for key, value in raw.items():
            device_id = str(key or "").strip()
            if not device_id:
                continue
            state = normalize_protocol_state(value)
            snapshot[device_id] = state
        return snapshot

    snapshot = {}
    for item in raw:
        if isinstance(item, Mapping):
            device_id = str(item.get("serial") or item.get("device_id") or "").strip()
            if not device_id:
                continue
            state = normalize_protocol_state(
                item.get("state") or item.get("protocol") or item.get("status")
            )
            snapshot[device_id] = state
        else:
            device_id = str(item or "").strip()
            if device_id:
                snapshot[device_id] = "adb"
    return snapshot


def diff_device_snapshots(
    previous: Mapping[str, str],
    current: Mapping[str, str],
) -> dict[str, Any]:
    """Compute added, removed, and protocol-transitioned devices."""
    prev_keys = set(previous)
    curr_keys = set(current)
    connected = sorted(curr_keys - prev_keys)
    disconnected = sorted(prev_keys - curr_keys)
    state_changed = {
        device_id: {"from": previous[device_id], "to": current[device_id]}
        for device_id in sorted(prev_keys & curr_keys)
        if previous[device_id] != current[device_id]
    }
    return {
        "connected": connected,
        "disconnected": disconnected,
        "state_changed": state_changed,
        "changed": bool(connected or disconnected or state_changed),
    }


class USBMonitor:
    """Host-level USB hotplug & protocol-state monitor.

    Uses Linux ``pyudev`` netlink notifications when available and falls back
    to periodic polling otherwise. Debounces rapid USB re-enumeration bursts
    and detects connects, disconnects, and in-place protocol transitions
    (e.g. ``adb -> fastboot``, ``fastboot -> rockusb-loader``).
    """

    def __init__(
        self,
        device_getter: Callable[[], RawDeviceSnapshot],
        on_devices_changed: Callable[[list[str]], None] | None = None,
        on_snapshot_changed: Callable[[DeviceSnapshot, dict[str, Any]], None] | None = None,
        check_interval: float = 2.0,
        use_udev: bool = True,
        debounce_count: int = 2,
        min_check_interval: float = 0.5,
        stable_attempts: int = 5,
        stable_delay: float = 0.7,
        thread_name: str = "USBMonitor",
    ):
        self.device_getter = device_getter
        self.on_devices_changed = on_devices_changed
        self.on_snapshot_changed = on_snapshot_changed
        self.check_interval = check_interval
        self.use_udev = use_udev and HAS_PYUDEV
        self.debounce_count = max(1, int(debounce_count))
        self.min_check_interval = max(0.0, float(min_check_interval))
        self.stable_attempts = max(1, int(stable_attempts))
        self.stable_delay = max(0.05, float(stable_delay))
        self._thread_name = thread_name

        self._running = False
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._current_snapshot: DeviceSnapshot = {}
        self._pending_snapshot: DeviceSnapshot | None = None
        self._debounce_counter = 0
        self._last_check_time = 0.0
        self._last_udev_event_at = 0.0
        self._last_udev_action = ""
        self._mode = "udev" if self.use_udev else "polling"

        if use_udev and not HAS_PYUDEV:
            logger.warning(
                "[USBMonitor] pyudev 未安装，降级到轮询模式 (间隔 %.1fs)。"
                "建议安装 pyudev: pip install pyudev",
                check_interval,
            )

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def pyudev_available(self) -> bool:
        return HAS_PYUDEV

    @property
    def current_snapshot(self) -> DeviceSnapshot:
        return dict(self._current_snapshot)

    @property
    def _current_devices(self) -> set[str]:
        return set(self._current_snapshot)

    @_current_devices.setter
    def _current_devices(self, value: Iterable[str]) -> None:
        self._current_snapshot = normalize_device_snapshot(list(value))

    def status(self) -> dict[str, Any]:
        """Return monitor diagnostics for status endpoints."""
        return {
            "mode": self._mode,
            "running": self._running,
            "udev_available": HAS_PYUDEV,
            "check_interval": self.check_interval,
            "debounce_count": self.debounce_count,
            "device_count": len(self._current_snapshot),
            "devices": sorted(self._current_snapshot),
            "device_states": dict(self._current_snapshot),
            "last_udev_action": self._last_udev_action,
        }

    def start(self) -> None:
        if self._running:
            logger.warning("[USBMonitor] 监控器已在运行")
            return

        self._running = True
        self._stop_event.clear()

        try:
            self._current_snapshot = normalize_device_snapshot(self.device_getter())
            logger.info(
                "[USBMonitor] 初始设备快照 (%d): %s",
                len(self._current_snapshot),
                self._current_snapshot or "无",
            )
        except Exception as exc:
            logger.error("[USBMonitor] 获取初始设备列表失败: %s", exc)
            self._current_snapshot = {}

        if self.use_udev:
            self._thread = threading.Thread(
                target=self._run_udev_monitor,
                daemon=True,
                name=f"{self._thread_name}-udev",
            )
            logger.info("[USBMonitor] 启动 Linux udev 实时监控模式（全协议状态感知）")
        else:
            self._thread = threading.Thread(
                target=self._run_polling_monitor,
                daemon=True,
                name=f"{self._thread_name}-poll",
            )
            logger.info(
                "[USBMonitor] 启动定时轮询监控模式 (间隔 %.1fs)",
                self.check_interval,
            )

        self._thread.start()

    def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        logger.info("[USBMonitor] 监控器已停止")

    def _run_udev_monitor(self) -> None:
        try:
            context = pyudev.Context()
            monitor = pyudev.Monitor.from_netlink(context)
            monitor.filter_by(subsystem="usb", device_type="usb_device")
            monitor.start()

            logger.info("[USBMonitor] udev 监控已就绪，等待 USB 设备事件...")

            while self._running:
                device = monitor.poll(timeout=1.0)
                if device is None:
                    continue

                action = getattr(device, "action", None)
                if action in ("add", "remove", "change", "bind", "unbind"):
                    self._last_udev_event_at = time.monotonic()
                    self._last_udev_action = f"{action}:{getattr(device, 'sys_name', '')}"
                    logger.info(
                        "[USBMonitor] 收到 udev 事件: %s (%s)",
                        action,
                        getattr(device, "sys_name", ""),
                    )
                    # Drain queued burst events before starting stabilization check.
                    while self._running and monitor.poll(timeout=0) is not None:
                        pass
                    # 物理 USB 事件到达时清空 MaskROM 缓存，确保硬件按键进
                    # MaskROM/Loader 后的首次稳态复检不被旧缓存遮蔽。
                    invalidate_maskrom_cache()
                    self._check_until_stable(
                        attempts=self.stable_attempts,
                        delay=self.stable_delay,
                    )
        except Exception as exc:
            logger.error("[USBMonitor] udev 监控异常: %s，降级到轮询模式", exc)
            self._mode = "polling"
            if self._running:
                self._run_polling_monitor()

    def _run_polling_monitor(self) -> None:
        logger.info("[USBMonitor] 轮询监控已启动 (间隔 %.1fs)", self.check_interval)
        while self._running:
            try:
                self._check_and_notify_devices()
            except Exception as exc:
                logger.error("[USBMonitor] 轮询检查出错: %s", exc)
            self._stop_event.wait(self.check_interval)

    def _check_and_notify_devices(self, *, force: bool = False) -> bool:
        """Poll snapshot, apply debounce, and fire callbacks on confirmed diff."""
        try:
            now = time.monotonic()
            if not force and self.min_check_interval > 0:
                if now - self._last_check_time < self.min_check_interval:
                    return False

            self._last_check_time = now
            current_snapshot = normalize_device_snapshot(self.device_getter())

            if current_snapshot == self._current_snapshot:
                self._debounce_counter = 0
                self._pending_snapshot = None
                return False

            if self._pending_snapshot is None or self._pending_snapshot != current_snapshot:
                self._pending_snapshot = current_snapshot
                self._debounce_counter = 1
                if self._debounce_counter < self.debounce_count:
                    return False
            else:
                self._debounce_counter += 1
                if self._debounce_counter < self.debounce_count:
                    return False

            old_snapshot = self._current_snapshot
            self._current_snapshot = current_snapshot
            diff = diff_device_snapshots(old_snapshot, current_snapshot)

            self._debounce_counter = 0
            self._pending_snapshot = None

            logger.info(
                "[USBMonitor] 确认设备变化: 新增=%s 移除=%s 协议切换=%s | 当前=%s",
                diff["connected"] or "无",
                diff["disconnected"] or "无",
                diff["state_changed"] or "无",
                current_snapshot or "无",
            )

            if self.on_snapshot_changed:
                try:
                    self.on_snapshot_changed(dict(current_snapshot), diff)
                except Exception as exc:
                    logger.error("[USBMonitor] snapshot 回调执行错误: %s", exc)

            if self.on_devices_changed:
                try:
                    self.on_devices_changed(sorted(current_snapshot))
                except Exception as exc:
                    logger.error("[USBMonitor] devices 回调执行错误: %s", exc)

            return True
        except Exception as exc:
            logger.error("[USBMonitor] 检查设备时出错: %s", exc)
            return False

    def _check_until_stable(self, attempts: int = 5, delay: float = 0.7) -> None:
        """Probe multiple times after a udev burst so ADB/Fastboot/sysfs settle.

        Uses progressive delays when called with default parameters so fast
        RockUSB/MaskROM transitions confirm within ~1s while slower re-enums
        still get a ~4.7s settle window, and exits immediately once a confirmed
        snapshot diff has been dispatched. If a new snapshot is first observed
        late in the window (``_debounce_counter > 0``), runs the remaining
        debounce confirmations so transitions are never stranded silently.
        """
        if attempts == 5 and abs(delay - 0.7) < 1e-6:
            schedule = (0.3, 0.7, 1.0, 1.2, 1.5)
        else:
            schedule = tuple(delay for _ in range(max(1, int(attempts))))
        for wait_seconds in schedule:
            if not self._running:
                return
            if self._stop_event.wait(wait_seconds):
                return
            if self._check_and_notify_devices(force=True):
                return
        # Finish confirming a pending snapshot observed near the end of the window.
        confirm_wait = min(delay, 0.5)
        extra_checks = max(0, self.debounce_count - self._debounce_counter) if self._debounce_counter > 0 else 0
        for _ in range(extra_checks):
            if not self._running or self._debounce_counter <= 0:
                return
            if self._stop_event.wait(confirm_wait):
                return
            if self._check_and_notify_devices(force=True):
                return
