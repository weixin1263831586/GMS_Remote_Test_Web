"""Access port for user-host local device inventory owned by the devices feature."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TypedDict


logger = logging.getLogger(__name__)


class HostInventory(TypedDict):
    devices: list[str]
    source_os: str
    available: bool
    error: str


HostInventoryProvider = Callable[[str], HostInventory | None]

_inventory_provider: HostInventoryProvider | None = None


def configure_host_inventory_provider(provider: HostInventoryProvider | None) -> None:
    """Register (or clear) the user-host inventory provider."""
    global _inventory_provider
    _inventory_provider = provider


def host_local_device_inventory(device_host: str) -> HostInventory | None:
    """Return ``{"devices": [...], "source_os": str, "available": bool, "error": str}``."""
    if _inventory_provider is None:
        return None
    try:
        return _inventory_provider(str(device_host or "").strip())
    except Exception:
        logger.warning(
            "host inventory provider failed for %s", device_host, exc_info=True,
        )
        return None
