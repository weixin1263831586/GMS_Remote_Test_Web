"""Unified USB protocol & RockUSB Loader/MaskROM classification.

Single source of truth shared by Controller (``features/devices/``) and
Worker (``worker/``) for:
- Android / Rockchip USB VID:PID configuration and normalization
- RockUSB Loader / MaskROM identification (PID + BootROM product markers
  + healthy-function PID exclusion)
- Sysfs USB device probing (Loader, serial-less MaskROM, and AOA USB-only)
"""

from __future__ import annotations

import logging
import re
import shutil
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from foundation.devices.firmware_flash_policy import parse_rockusb_ld_devices
from foundation.proc.processes import run_local_command
from foundation.storage.cache import TTLCache


logger = logging.getLogger(__name__)

# Rockchip devices re-enumerate with different USB identities while crossing
# ADB, bootloader Fastboot and Loader modes. Each mode has its own VID:PID:
# Loader PID varies per SoC (see docs/architecture/adr/0005), so the default
# list carries every known Loader PID — RK3576 enumerates as 2207:350e
# ("USB download gadget"), RK3572 as 2207:351a.
ROCKCHIP_USB_VENDOR_ID = "2207"
GOOGLE_USB_VENDOR_ID = "18d1"

DEFAULT_ANDROID_USBIP_VID_PID_ADB = "2207:0006"            # ADB mode
DEFAULT_ANDROID_USBIP_VID_PID_FASTBOOT = "18d1:4d00"       # Fastboot / download mode
DEFAULT_ANDROID_USBIP_VID_PID_LOADER = "2207:351a"         # RockUSB Loader/MaskROM (RK3572)
DEFAULT_ANDROID_USBIP_VID_PID_LOADER_RK3576 = "2207:350e"  # RockUSB Loader/MaskROM (RK3576)
DEFAULT_ANDROID_USBIP_VID_PID_LOADER_RK3588 = "2207:350b"  # RockUSB Loader/MaskROM (RK3588)
DEFAULT_ANDROID_USBIP_VID_PID_LOADER_RK3568 = "2207:350a"  # RockUSB Loader/MaskROM (RK3568/RK3566)
DEFAULT_ANDROID_USBIP_VID_PID_LOADER_RK3562 = "2207:350c"  # RockUSB Loader/MaskROM (RK3562)
DEFAULT_ANDROID_USBIP_VID_PID_LOADER_RK3528 = "2207:350d"  # RockUSB Loader/MaskROM (RK3528)
DEFAULT_ANDROID_USBIP_VID_PID_LOADER_RK3399 = "2207:330c"  # RockUSB Loader/MaskROM (RK3399)
DEFAULT_ANDROID_USBIP_VID_PID_LOADER_RK3368 = "2207:330a"  # RockUSB Loader/MaskROM (RK3368)
DEFAULT_ANDROID_USBIP_VID_PID_LOADER_RK3326 = "2207:320c"  # RockUSB Loader/MaskROM (RK3326/RK3328)
DEFAULT_ANDROID_USBIP_VID_PID_LOADER_RK3288 = "2207:320a"  # RockUSB Loader/MaskROM (RK3288)
DEFAULT_ANDROID_USBIP_VID_PID_LOADER_RK3229 = "2207:320b"  # RockUSB Loader/MaskROM (RK3229)
DEFAULT_ANDROID_USBIP_VID_PID_LOADER_RK3506 = "2207:350f"  # RockUSB Loader/MaskROM (RK3506)
DEFAULT_ANDROID_USBIP_VID_PIDS = (
    DEFAULT_ANDROID_USBIP_VID_PID_ADB,
    DEFAULT_ANDROID_USBIP_VID_PID_FASTBOOT,
    DEFAULT_ANDROID_USBIP_VID_PID_LOADER,
    DEFAULT_ANDROID_USBIP_VID_PID_LOADER_RK3576,
    DEFAULT_ANDROID_USBIP_VID_PID_LOADER_RK3588,
    DEFAULT_ANDROID_USBIP_VID_PID_LOADER_RK3568,
    DEFAULT_ANDROID_USBIP_VID_PID_LOADER_RK3562,
    DEFAULT_ANDROID_USBIP_VID_PID_LOADER_RK3528,
    DEFAULT_ANDROID_USBIP_VID_PID_LOADER_RK3506,
    DEFAULT_ANDROID_USBIP_VID_PID_LOADER_RK3399,
    DEFAULT_ANDROID_USBIP_VID_PID_LOADER_RK3368,
    DEFAULT_ANDROID_USBIP_VID_PID_LOADER_RK3326,
    DEFAULT_ANDROID_USBIP_VID_PID_LOADER_RK3288,
    DEFAULT_ANDROID_USBIP_VID_PID_LOADER_RK3229,
)

# Rockchip BootROM 烧写模式的 USB 产品名标记（iProduct），跨 SoC 世代稳定。
ROCKUSB_LOADER_PRODUCT_MARKERS = (
    "usb download gadget",
    "maskrom",
    "rockusb device",
)

# Rockchip 健康运行态的 USB 功能 PID（VID 2207）。0006=ADB，0007=其他健康功能；
# PID 是 USB 功能身份的硬约束，不得被产品名标记或误配置判为烧写模式。
ROCKUSB_HEALTHY_FUNCTION_PIDS = frozenset({"0006", "0007"})

# 已知 USB-UART 桥接芯片厂商（FTDI/Prolific/SiLabs/WCH）。它们的接口类也是
# vendor-specific(ff)，必须在 usb_only 探测中显式排除，避免误收为 AOA 恢复候选。
USB_UART_BRIDGE_VENDORS = frozenset({
    "0403",  # FTDI FT232R/FT2232 等
    "067b",  # Prolific PL2303
    "10c4",  # SiLabs CP210x
    "1a86",  # WCH CH340/CH341
})

VID_PID_RE = re.compile(r"^[0-9a-fA-F]{4}:[0-9a-fA-F]{4}$")
ROCKUSB_MASKROM_PREFIX = "maskrom:"

# 统一底层 USB 协议态字面量，供 Controller / Worker / Cluster Diff 共同使用。
PROTOCOL_STATE_ADB = "adb"
PROTOCOL_STATE_FASTBOOT = "fastboot"
PROTOCOL_STATE_ROCKUSB_LOADER = "rockusb-loader"
PROTOCOL_STATE_ROCKUSB_MASKROM = "rockusb-maskrom"
PROTOCOL_STATE_USB_ONLY = "usb_only"
PROTOCOL_STATE_OFFLINE = "offline"
PROTOCOL_STATE_UNAUTHORIZED = "unauthorized"
PROTOCOL_STATE_UNRESPONSIVE = "unresponsive"
PROTOCOL_STATE_DISCONNECTED = "disconnected"

_PROTOCOL_STATE_ALIASES: dict[str, str] = {
    "adb": PROTOCOL_STATE_ADB,
    "device": PROTOCOL_STATE_ADB,
    "online": PROTOCOL_STATE_ADB,
    "available": PROTOCOL_STATE_ADB,
    "allocated": PROTOCOL_STATE_ADB,
    "busy": PROTOCOL_STATE_ADB,
    "fastboot": PROTOCOL_STATE_FASTBOOT,
    "bootloader": PROTOCOL_STATE_FASTBOOT,
    "loader": PROTOCOL_STATE_ROCKUSB_LOADER,
    "rockusb": PROTOCOL_STATE_ROCKUSB_LOADER,
    "rockusb-loader": PROTOCOL_STATE_ROCKUSB_LOADER,
    "maskrom": PROTOCOL_STATE_ROCKUSB_MASKROM,
    "rockusb-maskrom": PROTOCOL_STATE_ROCKUSB_MASKROM,
    "usb_only": PROTOCOL_STATE_USB_ONLY,
    "usb-only": PROTOCOL_STATE_USB_ONLY,
    "usb": PROTOCOL_STATE_USB_ONLY,
    "offline": PROTOCOL_STATE_OFFLINE,
    "unauthorized": PROTOCOL_STATE_UNAUTHORIZED,
    "unresponsive": PROTOCOL_STATE_UNRESPONSIVE,
    "disconnected": PROTOCOL_STATE_DISCONNECTED,
}

_MASKROM_CACHE_TTL_SECONDS = 10.0
_MASKROM_CACHE: TTLCache[str, list[dict[str, str]]] = TTLCache(
    3600.0, max_entries=1, retain_expired=True
)
_ROCKUSB_FLASH_LOCK = threading.Lock()
_ACTIVE_ROCKUSB_FLASH_COUNT = 0


def normalize_protocol_state(state: str | None) -> str:
    """Normalize heterogeneous device/worker states into a canonical USB protocol state.

    Business occupancy states (``available``, ``allocated``, ``busy``, ``online``)
    collapse to ``adb`` so allocation transitions never look like USB protocol
    changes.
    """
    raw = str(state or "").strip().lower()
    if not raw:
        return "unknown"
    return _PROTOCOL_STATE_ALIASES.get(raw, raw)


def is_rockusb_flash_active() -> bool:
    """Return True while any in-process RockUSB ``upgrade_tool`` flash is active."""
    with _ROCKUSB_FLASH_LOCK:
        return _ACTIVE_ROCKUSB_FLASH_COUNT > 0


@contextmanager
def rockusb_flash_guard() -> Iterator[None]:
    """Suppress periodic ``upgrade_tool ld`` MaskROM probing while flashing."""
    global _ACTIVE_ROCKUSB_FLASH_COUNT
    with _ROCKUSB_FLASH_LOCK:
        _ACTIVE_ROCKUSB_FLASH_COUNT += 1
    try:
        yield
    finally:
        with _ROCKUSB_FLASH_LOCK:
            _ACTIVE_ROCKUSB_FLASH_COUNT = max(0, _ACTIVE_ROCKUSB_FLASH_COUNT - 1)


def normalize_usbip_vid_pids(value: str | Iterable[str] | None) -> tuple[str, ...]:
    """Normalize one or more configured USB VID:PID values."""
    if value is None:
        return ()
    raw_items = re.split(r"[,;\s]+", value) if isinstance(value, str) else value
    normalized: list[str] = []
    for item in raw_items:
        candidate = str(item or "").strip().lower()
        if VID_PID_RE.fullmatch(candidate) and candidate not in normalized:
            normalized.append(candidate)
    return tuple(normalized)


def configured_usbip_vid_pids(config: dict[str, Any] | None = None) -> tuple[str, ...]:
    """Resolve configured Android USB modes or fall back to built-in defaults."""
    cfg = config or {}
    if "usbip_vid_pids" in cfg:
        return normalize_usbip_vid_pids(cfg["usbip_vid_pids"]) or DEFAULT_ANDROID_USBIP_VID_PIDS
    return DEFAULT_ANDROID_USBIP_VID_PIDS


def rockusb_loader_vid_pids(config: dict[str, Any] | None = None) -> set[str]:
    """Return lowercase 4-hex Loader/MaskROM PIDs under VID 2207.

    Always includes the built-in Rockchip BootROM/Loader PIDs alongside any
    custom entries in ``config["usbip_vid_pids"]`` so deployments with older
    saved config files never lose newly supported SoC PIDs (e.g. RK3588 350b).
    """
    non_loader = {
        DEFAULT_ANDROID_USBIP_VID_PID_ADB,
        DEFAULT_ANDROID_USBIP_VID_PID_FASTBOOT,
    }
    loader_pids: set[str] = set()
    for vid_pid in (*DEFAULT_ANDROID_USBIP_VID_PIDS, *configured_usbip_vid_pids(config)):
        candidate = str(vid_pid).strip().lower()
        if candidate in non_loader:
            continue
        vid, _, pid = candidate.partition(":")
        if vid == ROCKCHIP_USB_VENDOR_ID and pid and pid not in ROCKUSB_HEALTHY_FUNCTION_PIDS:
            loader_pids.add(pid)
    return loader_pids


def is_rockusb_loader_product(product: str) -> bool:
    """Return whether sysfs ``product`` matches a Rockchip BootROM marker."""
    normalized = str(product or "").strip().lower()
    return any(marker in normalized for marker in ROCKUSB_LOADER_PRODUCT_MARKERS)


def is_rockusb_loader_usb(
    vendor: str,
    product_id: str,
    product_name: str = "",
    loader_pids: Iterable[str] | None = None,
) -> bool:
    """Classify a USB (vid, pid, product) tuple as Rockchip Loader/MaskROM."""
    vid = str(vendor or "").strip().lower()
    pid = str(product_id or "").strip().lower()
    if vid != ROCKCHIP_USB_VENDOR_ID or not pid or pid in ROCKUSB_HEALTHY_FUNCTION_PIDS:
        return False
    resolved_pids = (
        {str(item).strip().lower() for item in loader_pids if str(item).strip()}
        if loader_pids is not None
        else rockusb_loader_vid_pids()
    )
    return pid in resolved_pids or is_rockusb_loader_product(product_name)


def is_maskrom_synthetic_id(device_id: str) -> bool:
    """Return True if *device_id* is a synthetic serial-less MaskROM identifier."""
    return str(device_id or "").strip().lower().startswith(ROCKUSB_MASKROM_PREFIX)


def parse_maskrom_synthetic_id(device_id: str) -> str | None:
    """Extract the location_id / USB bus path from a ``maskrom:<id>`` synthetic ID."""
    raw = str(device_id or "").strip()
    if not raw.lower().startswith(ROCKUSB_MASKROM_PREFIX):
        return None
    suffix = raw[len(ROCKUSB_MASKROM_PREFIX):].strip()
    return suffix or None


def invalidate_maskrom_cache() -> None:
    """Clear cached ``upgrade_tool ld`` MaskROM entries (e.g. on udev hotplug)."""
    _MASKROM_CACHE.clear()


def _resolve_upgrade_tool_binary() -> str | None:
    """Locate bundled ``tools/upgrade_tool`` first, then fall back to PATH."""
    bundled = Path(__file__).resolve().parents[2] / "tools" / "upgrade_tool"
    if bundled.is_file():
        return str(bundled)
    return shutil.which("upgrade_tool")


def probe_maskrom_upgrade_tool(
    *,
    cache_ttl: float = _MASKROM_CACHE_TTL_SECONDS,
    timeout: float = 3.0,
) -> list[dict[str, str]]:
    """Best-effort cached ``upgrade_tool ld`` probe for serial-less MaskROM devices.

    Only intended to be called when sysfs already sees a serial-less VID 2207
    device so normal hosts pay zero subprocess overhead. Skips spawning
    ``upgrade_tool ld`` while a RockUSB flash session holds ``rockusb_flash_guard()``.
    Empty results are intentionally not cached for 10s so udev stabilization
    retries can observe newly enumerated MaskROM devices immediately.
    """
    if is_rockusb_flash_active():
        return list(_MASKROM_CACHE.get("maskrom", [], allow_expired=True) or [])
    if cache_ttl > 0.0:
        cached = _MASKROM_CACHE.get("maskrom", max_age_seconds=cache_ttl)
        if cached:
            return list(cached)

    binary = _resolve_upgrade_tool_binary()
    if not binary:
        _MASKROM_CACHE.clear()
        return []

    entries: list[dict[str, str]] = []
    completed = run_local_command([binary, "ld"], timeout=timeout)
    if completed.ok:
        entries = [
            item
            for item in parse_rockusb_ld_devices(completed.stdout or "")
            if item.get("mode") in {"maskrom", "loader"} and not item.get("serial")
        ]
    elif completed.error:
        logger.debug("upgrade_tool ld probe failed during MaskROM scan: %s", completed.error)

    if entries:
        _MASKROM_CACHE.set("maskrom", list(entries))
    else:
        _MASKROM_CACHE.clear()
    return entries


def probe_sysfs_usb_devices(
    known_serials: Iterable[str] = (),
    *,
    sysfs_root: Path = Path("/sys/bus/usb/devices"),
    loader_pids: Iterable[str] | None = None,
    config: dict[str, Any] | None = None,
    include_maskrom_without_serial: bool = True,
    maskrom_probe: Callable[[], list[dict[str, str]]] | None = None,
) -> list[dict[str, Any]]:
    """Discover non-ADB/Fastboot Android & Rockchip USB devices from sysfs.

    Classifies each device into one of:
    - ``rockusb-loader``: Rockchip Loader/MaskROM device with USB serial
    - ``rockusb-maskrom``: Serial-less Rockchip MaskROM device (synthetic ID
      ``maskrom:<location_id|usb_bus_path>``)
    - ``usb_only``: Android-class USB device (vendor-specific interface or
      VID 18d1/2207) eligible for AOA recovery
    """
    known = {str(s).strip() for s in (known_serials or ()) if str(s).strip()}
    resolved_loader_pids = (
        {str(pid).strip().lower() for pid in loader_pids if str(pid).strip()}
        if loader_pids is not None
        else rockusb_loader_vid_pids(config)
    )
    discovered: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    serialless_rk_candidates: list[tuple[Path, str, str, str]] = []

    try:
        candidates = sorted(sysfs_root.iterdir(), key=lambda p: p.name)
    except OSError:
        return discovered

    for device_path in candidates:
        if ":" in device_path.name or "-" not in device_path.name:
            continue
        try:
            vendor = (device_path / "idVendor").read_text().strip().lower()
            product = (device_path / "idProduct").read_text().strip().lower()
        except OSError:
            continue
        if not vendor or not product or vendor in USB_UART_BRIDGE_VENDORS:
            continue
        try:
            serial = (device_path / "serial").read_text().strip()
        except OSError:
            serial = ""
        try:
            product_name = (device_path / "product").read_text().strip()
        except OSError:
            product_name = ""

        is_loader = is_rockusb_loader_usb(
            vendor, product, product_name, loader_pids=resolved_loader_pids,
        )

        if not serial:
            if (
                include_maskrom_without_serial
                and vendor == ROCKCHIP_USB_VENDOR_ID
                and product not in ROCKUSB_HEALTHY_FUNCTION_PIDS
            ):
                serialless_rk_candidates.append((device_path, vendor, product, product_name))
            continue

        if serial in known or serial in seen_ids:
            continue

        try:
            vendor_specific = any(
                (interface / "bInterfaceClass").read_text().strip().lower() == "ff"
                for interface in sysfs_root.glob(f"{device_path.name}:*")
                if (interface / "bInterfaceClass").is_file()
            )
        except OSError:
            vendor_specific = False

        if not is_loader and not vendor_specific and vendor not in {
            GOOGLE_USB_VENDOR_ID,
            ROCKCHIP_USB_VENDOR_ID,
        }:
            continue

        properties: dict[str, Any] = {
            "usb": device_path.name,
            "usb_vendor_id": vendor,
            "usb_product_id": product,
        }
        if is_loader:
            is_maskrom_product = "maskrom" in product_name.lower()
            state = "rockusb-maskrom" if is_maskrom_product else "rockusb-loader"
            properties["protocol"] = state
            if product_name:
                properties["usb_product"] = product_name
            if is_maskrom_product:
                properties["maskrom"] = "true"
        else:
            properties["aoa_recovery_candidate"] = "true"
            state = "usb_only"

        seen_ids.add(serial)
        discovered.append({
            "serial": serial,
            "transport": "local_usb",
            "state": state,
            "properties": properties,
        })

    if serialless_rk_candidates and include_maskrom_without_serial:
        probe_fn = maskrom_probe if maskrom_probe is not None else probe_maskrom_upgrade_tool
        tool_entries: list[dict[str, str]] = []
        try:
            tool_entries = probe_fn() or []
        except Exception:
            logger.debug("maskrom_probe raised unexpectedly", exc_info=True)

        remaining_entries = [
            entry
            for entry in tool_entries
            if str(entry.get("location_id") or "").strip()
        ]
        for device_path, vendor, product, product_name in serialless_rk_candidates:
            is_loader = is_rockusb_loader_usb(
                vendor, product, product_name, loader_pids=resolved_loader_pids,
            )
            if not is_loader and not remaining_entries:
                continue
            matched_entry = remaining_entries.pop(0) if remaining_entries else {}
            location_id = str(matched_entry.get("location_id") or "").strip()
            matched_mode = str(matched_entry.get("mode") or "").strip().lower()
            is_serialless_loader = matched_mode == "loader" or (
                not matched_mode
                and "maskrom" not in product_name.lower()
                and "usb download gadget" in product_name.lower()
            )
            target_state = "rockusb-loader" if is_serialless_loader else "rockusb-maskrom"
            synthetic_id = f"{ROCKUSB_MASKROM_PREFIX}{location_id or device_path.name}"
            if synthetic_id in known or synthetic_id in seen_ids:
                continue
            properties = {
                "usb": device_path.name,
                "usb_vendor_id": vendor,
                "usb_product_id": product,
                "protocol": target_state,
                "serial_missing": "true",
            }
            if target_state == "rockusb-maskrom":
                properties["maskrom"] = "true"
            if product_name:
                properties["usb_product"] = product_name
            if location_id:
                properties["location_id"] = location_id
            seen_ids.add(synthetic_id)
            discovered.append({
                "serial": synthetic_id,
                "transport": "local_usb",
                "state": target_state,
                "properties": properties,
            })

    return discovered
