"""Physical USB topology binding for one lease-protected AOA operation."""
from __future__ import annotations

import re
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


_USB_PORT_PATH_RE = re.compile(r"^(\d+)-(\d+(?:\.\d+)*)$")
_SYSFS_USB_DEVICES = Path("/sys/bus/usb/devices")
# Serialize pyusb/libusb C calls in-process so concurrent threads cannot race
# on backend initialization, device list enumeration, or libusb_unref_device.
PYUSB_LOCK = threading.RLock()


def dispose_quietly(device: Any, usb_util: Any = None) -> None:
    if device is None:
        return
    try:
        if usb_util is None:
            import usb.util as usb_util
        with PYUSB_LOCK:
            usb_util.dispose_resources(device)
    except Exception:
        pass


def _parse_usb_port_path(raw: str) -> tuple[str, tuple[str, ...]] | None:
    text = str(raw or "").strip()
    if text.startswith("usb:"):
        text = text[4:].strip()
    match = _USB_PORT_PATH_RE.fullmatch(text)
    if not match:
        return None
    return match.group(1), tuple(match.group(2).split("."))


def _companion_root_ports(bus_a: str, port_a: str, bus_b: str, port_b: str,
                          sysfs_root: Path) -> bool:
    """Return True if Linux sysfs confirms two xHCI root ports share one physical receptacle."""
    peer_a = sysfs_root / f"usb{bus_a}" / f"{bus_a}-0:1.0" / f"usb{bus_a}-port{port_a}" / "peer"
    peer_b = sysfs_root / f"usb{bus_b}" / f"{bus_b}-0:1.0" / f"usb{bus_b}-port{port_b}" / "peer"
    expected_b = f"usb{bus_b}-port{port_b}"
    expected_a = f"usb{bus_a}-port{port_a}"
    saw_peer = False
    for peer_link, expected_name in ((peer_a, expected_b), (peer_b, expected_a)):
        try:
            if peer_link.exists() or peer_link.is_symlink():
                saw_peer = True
                if peer_link.resolve().name == expected_name:
                    return True
        except OSError:
            continue
    if saw_peer:
        return False
    # Older kernels or restricted sysfs without port peer symlinks: only accept
    # identical port numbers on two root hubs sharing the exact same PCI controller.
    if port_a != port_b:
        return False
    hub_a = sysfs_root / f"usb{bus_a}"
    hub_b = sysfs_root / f"usb{bus_b}"
    try:
        if hub_a.exists() and hub_b.exists():
            return hub_a.resolve().parent == hub_b.resolve().parent
    except OSError:
        return False
    return False


def same_physical_usb_port(expected_port: str, actual_port: str, *,
                           sysfs_root: Path | None = None) -> bool:
    """Match exact USB port paths or Linux xHCI USB 2.0/3.0 companion root-hub peers.

    During Rockchip fastboot/GSI reboot or AOA re-enumeration, a single physical
    port can switch between its SuperSpeed (e.g. ``2-7``) and High-Speed
    companion (e.g. ``1-7``) root hub. Same-bus different ports (``1-6`` vs
    ``1-7``) and non-companion ports are always rejected.
    """
    parsed_expected = _parse_usb_port_path(expected_port)
    parsed_actual = _parse_usb_port_path(actual_port)
    if parsed_expected is None or parsed_actual is None:
        exp = str(expected_port or "").strip().removeprefix("usb:")
        act = str(actual_port or "").strip().removeprefix("usb:")
        return bool(exp) and exp == act
    bus_a, chain_a = parsed_expected
    bus_b, chain_b = parsed_actual
    if bus_a == bus_b:
        return chain_a == chain_b
    if chain_a[1:] != chain_b[1:]:
        return False
    return _companion_root_ports(bus_a, chain_a[0], bus_b, chain_b[0],
                                 sysfs_root or _SYSFS_USB_DEVICES)


@dataclass
class UsbBinding:
    port: str = ""
    validate: Callable[[], None] | None = None
    cleanup_errors: list[dict[str, str]] = field(default_factory=list)
    # 串号跨 accessory/native 重枚举保持；句柄失效时按它重新解析。
    serial: str = ""


_binding: ContextVar[UsbBinding | None] = ContextVar("aoa_usb_binding", default=None)


def port_path(device) -> str:
    bus = getattr(device, "bus", None)
    ports = getattr(device, "port_numbers", None)
    return f"{bus}-" + ".".join(map(str, ports)) if bus is not None and ports else ""


@contextmanager
def bind_usb(port: str = "", validate: Callable[[], None] | None = None,
             serial: str = "") -> Iterator[None]:
    token = _binding.set(UsbBinding(port, validate, serial=serial))
    try:
        yield
    finally:
        _binding.reset(token)


def bound_port() -> str:
    binding = _binding.get()
    return binding.port if binding else ""


def bound_serial() -> str:
    binding = _binding.get()
    return binding.serial if binding else ""


def cleanup_diagnostics() -> list[dict[str, str]]:
    binding = _binding.get()
    return binding.cleanup_errors if binding else []


def validate_binding() -> None:
    binding = _binding.get()
    if binding and binding.validate:
        binding.validate()


def find_bound_device(usb_core, serial: str, serial_finder):
    binding = _binding.get()
    if binding is None:
        return serial_finder()
    validate_binding()
    if not binding.port:
        device = serial_finder()
        if device is None:
            return None
        binding.port = port_path(device)
        if not binding.port:
            raise RuntimeError("USB physical port is unavailable; refusing AOA input")
        return device
    with PYUSB_LOCK:
        candidates = list(usb_core.find(
            find_all=True,
            custom_match=lambda d: same_physical_usb_port(binding.port, port_path(d)),
        ))
        # Test doubles and older backends may ignore custom_match.
        matched = []
        for candidate in candidates:
            if same_physical_usb_port(binding.port, port_path(candidate)):
                matched.append(candidate)
            else:
                dispose_quietly(candidate)
        candidates = matched
    if len(candidates) > 1:
        for candidate in candidates:
            dispose_quietly(candidate)
        raise RuntimeError("ambiguous USB physical port; refusing AOA input")
    if not candidates:
        return None
    device = candidates[0]
    accessory = device.idVendor == 0x18D1 and 0x2D00 <= device.idProduct <= 0x2D05
    if not accessory and device.serial_number != serial:
        dispose_quietly(device)
        raise RuntimeError("USB identity changed on the reserved port; refusing AOA input")
    return device


def cleanup_steps(
    steps: Iterable[tuple[str, Callable[[], object]]], errors: list[dict[str, str]],
) -> None:
    """Keep every cleanup independent and retain diagnostics."""
    for name, cleanup in steps:
        try:
            result = cleanup()
            if result is False or (isinstance(result, int) and result < 0):
                raise RuntimeError(f"{name} did not complete")
        except Exception as exc:
            errors.append({"step": name, "error": str(exc)})
