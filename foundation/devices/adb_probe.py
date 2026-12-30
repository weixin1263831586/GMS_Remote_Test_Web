"""Unified local ADB probe helpers shared by Controller and Worker.

Provides a single source of truth for:
1. Detecting hung one-shot local ``adb devices`` processes (ignoring healthy
   resident daemons/logcat/track-devices clients).
2. Remembering the last successful ADB enumeration snapshot so AOA replay
   suppression windows do not cause Controller and Worker to maintain
   divergent in-memory device caches.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

from foundation.adb import suppression as adb_suppression
from foundation.proc.processes import run_local_command


logger = logging.getLogger(__name__)

# Resident adb daemon / long-lived client subcommands that must never be
# misclassified as a hung one-shot ``adb devices`` probe.
ADB_RESIDENT_TOKENS = frozenset({
    "fork-server",
    "server",
    "start-server",
    "kill-server",
    "track-devices",
    "logcat",
    "wait-for-device",
    "wait-for-any-device",
})
STUCK_ADB_SECONDS = 10
BLOCKED_ADB_CACHE_SECONDS = 1.0

_blocked_adb_cache: tuple[float, bool] = (0.0, False)
_blocked_adb_cache_lock = threading.Lock()

# Unified snapshot of the most recent successful ADB enumeration.
# Worker stores rich probe dicts; Controller stores/reads serial lists.
_ADB_SNAPSHOT_LOCK = threading.Lock()
_LAST_ADB_PROBES: dict[str, dict[str, Any]] = {}
_LAST_LOCAL_ADB_SERIALS: list[str] | None = None

_ADB_LIVE_STATES = frozenset({"available", "offline", "unauthorized", "unresponsive"})


def blocked_adb_from_ps(ps_output: str) -> bool:
    """Classify ``ps -eo stat,etimes,args`` output for hung local adb probes.

    Returns True only when an adb process is in uninterruptible kernel wait
    (``D`` state) or at least two one-shot ``adb devices`` probes have been
    running for ``STUCK_ADB_SECONDS`` or longer.
    """
    slow_oneshot = 0
    for line in ps_output.splitlines():
        fields = line.strip().split(None, 2)
        if len(fields) < 3:
            continue
        stat, elapsed_raw, args = fields
        argv = args.split()
        if not argv or (argv[0] != "adb" and not argv[0].endswith("/adb")):
            continue
        if stat.startswith("D"):
            return True
        tokens = set(argv[1:])
        if tokens & ADB_RESIDENT_TOKENS:
            continue
        if "devices" not in tokens or "-s" in tokens:
            continue
        try:
            elapsed = int(elapsed_raw)
        except ValueError:
            continue
        if elapsed >= STUCK_ADB_SECONDS:
            slow_oneshot += 1
    return slow_oneshot >= 2


def has_blocked_adb_process(*, force_refresh: bool = False) -> bool:
    """Short-TTL cached check for hung local ``adb`` processes."""
    global _blocked_adb_cache
    now = time.monotonic()
    with _blocked_adb_cache_lock:
        checked_at, cached = _blocked_adb_cache
        if not force_refresh and (now - checked_at) < BLOCKED_ADB_CACHE_SECONDS:
            return cached
    blocked = False
    result = run_local_command(["ps", "-eo", "stat,etimes,args"], timeout=1)
    if result.ok and blocked_adb_from_ps(result.stdout):
        logger.warning("[Device] Detected hung local adb process; skipping local adb scan")
        blocked = True
    with _blocked_adb_cache_lock:
        _blocked_adb_cache = (now, blocked)
    return blocked


def local_adb_suppressed() -> bool:
    """Return True while an AOA session on this host suppresses the adb daemon."""
    return adb_suppression.suppressed()


def remember_adb_probes(devices: list[dict[str, Any]]) -> None:
    """Record the latest successful Worker ADB probe snapshot."""
    global _LAST_LOCAL_ADB_SERIALS
    with _ADB_SNAPSHOT_LOCK:
        _LAST_ADB_PROBES.clear()
        serials: list[str] = []
        for item in devices:
            transport = item.get("transport") or "local_usb"
            if transport == "adb_proxy" or item.get("state") in _ADB_LIVE_STATES:
                serial = str(item["serial"])
                _LAST_ADB_PROBES[serial] = {
                    "serial": serial,
                    "transport": transport,
                    "state": item.get("state") or "available",
                    "properties": dict(item.get("properties") or {}),
                }
                if transport != "adb_proxy" and item.get("state") == "available":
                    serials.append(serial)
        _LAST_LOCAL_ADB_SERIALS = serials


def remembered_adb_probes() -> list[dict[str, Any]]:
    """Return a shallow copy of the last successful Worker ADB probe snapshot."""
    with _ADB_SNAPSHOT_LOCK:
        return [
            {
                **item,
                "properties": dict(item.get("properties") or {}),
            }
            for item in _LAST_ADB_PROBES.values()
        ]


def remember_local_adb_serials(serials: list[str]) -> None:
    """Record the latest successful local ``adb devices`` serial list."""
    global _LAST_LOCAL_ADB_SERIALS
    with _ADB_SNAPSHOT_LOCK:
        _LAST_LOCAL_ADB_SERIALS = list(serials)


def remembered_local_adb_serials() -> list[str]:
    """Return the last successful local ``adb devices`` serial list."""
    with _ADB_SNAPSHOT_LOCK:
        if _LAST_LOCAL_ADB_SERIALS is not None:
            return list(_LAST_LOCAL_ADB_SERIALS)
        return [
            serial
            for serial, item in _LAST_ADB_PROBES.items()
            if item.get("transport") != "adb_proxy" and item.get("state") == "available"
        ]


def reset_adb_probe_state() -> None:
    """Reset in-memory probe caches (intended for unit tests)."""
    global _blocked_adb_cache, _LAST_LOCAL_ADB_SERIALS
    with _blocked_adb_cache_lock:
        _blocked_adb_cache = (0.0, False)
    with _ADB_SNAPSHOT_LOCK:
        _LAST_ADB_PROBES.clear()
        _LAST_LOCAL_ADB_SERIALS = None
