"""Unified ADB proxy and device-inspection contracts in ``foundation.adb``."""

from __future__ import annotations

from . import binary, inspection, proxy, suppression
from .binary import adb_binary
from .inspection import EXPORT_PREFIXES, validate_export_path
from .proxy import (
    ADB_PROXY_PORT,
    ADB_PROXY_VERSION,
    capability_status,
    execute_adb_proxy_action,
    imported_device_for_serial,
    imported_devices,
    pair_code_from_grant,
    recover_managed_state,
    sync_source_policy,
)
from .suppression import active_serials, clear_suppressed, mark_suppressed, suppressed


__all__ = [
    "ADB_PROXY_PORT",
    "ADB_PROXY_VERSION",
    "EXPORT_PREFIXES",
    "active_serials",
    "adb_binary",
    "binary",
    "capability_status",
    "clear_suppressed",
    "execute_adb_proxy_action",
    "imported_device_for_serial",
    "imported_devices",
    "inspection",
    "mark_suppressed",
    "pair_code_from_grant",
    "proxy",
    "recover_managed_state",
    "suppressed",
    "suppression",
    "sync_source_policy",
    "validate_export_path",
]
