"""Controller-level singleton wrapper around ``foundation.devices.usb_monitor.USBMonitor``."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from foundation.devices.usb_monitor import (
    HAS_PYUDEV,
    DeviceSnapshot,
    RawDeviceSnapshot,
    USBMonitor,
    diff_device_snapshots,
    normalize_device_snapshot,
)


logger = logging.getLogger(__name__)


def invalidate_device_cache(state: Any) -> None:
    """Clear the Controller's cached device inventory (including retained expired entries)."""
    cache = getattr(state, "device_cache", None)
    if cache is not None:
        cache.clear()

# 全局 USB 监控器实例
_usb_monitor: USBMonitor | None = None


def get_usb_monitor() -> USBMonitor | None:
    """获取全局 USB 监控器实例。"""
    return _usb_monitor


def init_usb_monitor(
    device_getter: Callable[[], RawDeviceSnapshot],
    on_devices_changed: Callable[[list[str]], None] | None = None,
    on_snapshot_changed: Callable[[DeviceSnapshot, dict[str, Any]], None] | None = None,
    check_interval: float = 2.0,
    use_udev: bool = True,
    debounce_count: int = 2,
) -> USBMonitor:
    """初始化全局 USB 监控器。"""
    global _usb_monitor

    if _usb_monitor is not None:
        logger.warning("[USBMonitor] USB monitor already initialized, stopping old instance")
        _usb_monitor.stop()

    _usb_monitor = USBMonitor(
        device_getter=device_getter,
        on_devices_changed=on_devices_changed,
        on_snapshot_changed=on_snapshot_changed,
        check_interval=check_interval,
        use_udev=use_udev,
        debounce_count=debounce_count,
        thread_name="Controller-USBMonitor",
    )
    return _usb_monitor


def start_usb_monitor() -> None:
    """启动全局 USB 监控器。"""
    if _usb_monitor:
        _usb_monitor.start()
        logger.info("[USBMonitor] USB monitor started in %s mode", _usb_monitor.mode)
    else:
        logger.error("[USBMonitor] USB monitor not initialized, call init_usb_monitor first")


def stop_usb_monitor() -> None:
    """停止全局 USB 监控器。"""
    if _usb_monitor:
        _usb_monitor.stop()
        logger.info("[USBMonitor] USB monitor stopped")


__all__ = [
    "HAS_PYUDEV",
    "DeviceSnapshot",
    "RawDeviceSnapshot",
    "USBMonitor",
    "diff_device_snapshots",
    "get_usb_monitor",
    "init_usb_monitor",
    "invalidate_device_cache",
    "normalize_device_snapshot",
    "start_usb_monitor",
    "stop_usb_monitor",
]
