"""Read-only port for attaching bound device serial console tail logs across features."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any


SerialTailProvider = Callable[[str, int], dict[str, Any] | None]

_LOCK = threading.Lock()
_PROVIDER: SerialTailProvider | None = None


def register_serial_tail_provider(provider: SerialTailProvider | None) -> None:
    """Register the active serial console tail-log reader (owned by features.devices.serial)."""
    global _PROVIDER
    with _LOCK:
        _PROVIDER = provider


def read_device_serial_tail(device_id: str, *, tail: int = 80) -> dict[str, Any] | None:
    """Return recent serial console output for ``device_id`` when a provider is registered."""
    with _LOCK:
        provider = _PROVIDER
    if provider is None:
        return None
    target = str(device_id or "").strip()
    if not target:
        return None
    try:
        return provider(target, max(1, min(int(tail), 1000)))
    except Exception:
        return None


__all__ = [
    "SerialTailProvider",
    "read_device_serial_tail",
    "register_serial_tail_provider",
]
