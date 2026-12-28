"""Unified assignment store and cross-transport mutex for USB/IP and adb-proxy.

Both remote device transport adapters persist into ``config_runtime.json`` under
their own keys (``usbip_cluster_assignments`` and ``adb_proxy_assignments``)
for backward compatibility, while sharing a single process-wide lock
(``transport_assignment_lock``) and cross-transport conflict validation helpers
so concurrent USB/IP attach and ADB Proxy connect operations cannot race
(TOCTOU-free).
"""

from __future__ import annotations

import threading
import time
from typing import Any

from foundation.web.error_model import ApiError

from .state import ACTIVE_USBIP_STATES, PENDING_USBIP_STATES


# Single cross-transport reentrant lock guarding assignment reads/writes and
# cross-transport conflict checks across USB/IP and ADB Proxy.
transport_assignment_lock = threading.RLock()

USBIP_ASSIGNMENTS_KEY = "usbip_cluster_assignments"
ADB_PROXY_ASSIGNMENTS_KEY = "adb_proxy_assignments"
USBIP_LEGACY_SOURCES_KEY = "usbip_devices_source"


def _read_runtime_dict(config_manager: Any, key: str) -> dict[str, dict[str, Any]]:
    if config_manager is None:
        return {}
    getter = getattr(config_manager, "get_runtime_config", None)
    runtime_config = getter() if callable(getter) else {}
    values = (runtime_config or {}).get(key) or {}
    return dict(values) if isinstance(values, dict) else {}


def load_usbip_assignments(config_manager: Any) -> dict[str, dict[str, Any]]:
    """Return a shallow copy of persisted USB/IP cluster assignments."""
    return _read_runtime_dict(config_manager, USBIP_ASSIGNMENTS_KEY)


def save_usbip_assignments(
    config_manager: Any,
    assignments: dict[str, dict[str, Any]],
) -> bool:
    """Persist USB/IP cluster assignments and prune stale legacy source keys.

    Keeps ``usbip_cluster_assignments`` as the single source of truth: any
    serial in legacy ``usbip_devices_source`` that is no longer present in an
    active assignment is removed atomically in the same config update so
    detached/expired devices cannot resurrect from stale legacy keys.
    """
    if config_manager is None:
        raise RuntimeError("USB/IP config manager is not configured")
    payload: dict[str, Any] = {
        USBIP_ASSIGNMENTS_KEY: assignments,
    }
    legacy = _read_runtime_dict(config_manager, USBIP_LEGACY_SOURCES_KEY)
    if legacy:
        active_serials = {
            str(serial or "").strip()
            for item in (assignments or {}).values()
            if isinstance(item, dict)
            and str(item.get("status") or "") in ACTIVE_USBIP_STATES
            for serial in item.get("device_serials") or []
            if str(serial or "").strip()
        }
        cleaned = {
            serial: record
            for serial, record in legacy.items()
            if serial in active_serials
        }
        if cleaned != legacy:
            payload[USBIP_LEGACY_SOURCES_KEY] = cleaned
    saved = config_manager.update_runtime_config(payload)
    if not saved:
        raise RuntimeError("无法保存USB/IP集群分配状态")
    return True


def load_adb_proxy_assignments(config_manager: Any) -> dict[str, dict[str, Any]]:
    """Return a shallow copy of persisted ADB Proxy assignments."""
    return _read_runtime_dict(config_manager, ADB_PROXY_ASSIGNMENTS_KEY)


def save_adb_proxy_assignments(
    config_manager: Any,
    assignments: dict[str, dict[str, Any]],
) -> bool:
    """Persist ADB Proxy assignments; raise RuntimeError on failure."""
    if config_manager is None:
        raise RuntimeError("ADB Proxy service is not configured")
    saved = config_manager.update_runtime_config({
        ADB_PROXY_ASSIGNMENTS_KEY: assignments,
    })
    if not saved:
        raise RuntimeError("无法保存ADB Proxy接入状态")
    return True


def next_transport_generation(
    assignments: dict[str, dict[str, Any]],
    *,
    previous_generation: int = 0,
) -> int:
    """Return a monotonically increasing generation (ms timestamp vs max+1)."""
    existing_max = max(
        (
            int(item.get("generation") or 0)
            for item in (assignments or {}).values()
            if isinstance(item, dict)
        ),
        default=0,
    )
    floor = max(existing_max, int(previous_generation or 0)) + 1
    return max(int(time.time() * 1000), floor)


def validate_adb_proxy_against_usbip(
    usbip_assignments: dict[str, dict[str, Any]],
    *,
    target_worker_id: str,
    additions: list[str],
) -> None:
    """Validate that target_worker_id has no conflicting USB/IP assignments.

    Callers MUST hold ``transport_assignment_lock`` when calling this right
    before committing ``adb_proxy_assignments`` so a concurrent USB/IP attach
    cannot interleave between validation and persistence.
    """
    active_for_target = [
        item
        for item in (usbip_assignments or {}).values()
        if isinstance(item, dict)
        and str(item.get("worker_id") or "") == target_worker_id
        and str(item.get("status") or "") in ACTIVE_USBIP_STATES
    ]
    usbip_statuses = {
        str(item.get("status") or "") for item in active_for_target
    }
    if usbip_statuses & PENDING_USBIP_STATES:
        raise ApiError.conflict(
            f"{target_worker_id} 存在待确认或待清理的USB/IP分配，"
            "请先在USB/IP当前接入中断开并清理",
            next_actions=(
                {
                    "action": (
                        "Disconnect and cleanup pending USB/IP assignments "
                        "on target Worker"
                    ),
                },
            ),
        )
    if "attaching" in usbip_statuses:
        raise ApiError.conflict(
            f"{target_worker_id} 正在接入USB/IP设备，请稍后重试ADB接入",
        )
    usbip_serials = {
        str(serial or "").strip()
        for item in active_for_target
        for serial in item.get("device_serials") or []
        if str(serial or "").strip()
    }
    usbip_conflicts = sorted(set(additions) & usbip_serials)
    if usbip_conflicts:
        raise ApiError.conflict(
            "接入主机已有同序列号USB/IP设备，请先断开USB/IP接入: "
            + ", ".join(usbip_conflicts),
        )


def inspect_adb_proxy_target_routes(
    adb_proxy_assignments: dict[str, dict[str, Any]],
    *,
    target_worker_id: str,
    candidate_serials: list[str] | set[str] = (),
) -> tuple[list[dict[str, Any]], set[str], list[str]]:
    """Return active ADB Proxy routes targeting worker_id and any serial clashes."""
    routes = [
        item
        for item in (adb_proxy_assignments or {}).values()
        if isinstance(item, dict)
        and str(item.get("target_worker_id") or "") == target_worker_id
    ]
    proxy_serials = {
        str(serial or "").strip()
        for route in routes
        for serial in route.get("devices") or []
        if str(serial or "").strip()
    }
    conflicts = sorted(
        {str(s or "").strip() for s in candidate_serials if str(s or "").strip()}
        & proxy_serials
    )
    return routes, proxy_serials, conflicts


def derive_local_usbip_sources(
    usbip_assignments: dict[str, dict[str, Any]],
    *,
    local_worker_id: str,
) -> dict[str, dict[str, Any]]:
    """Derive local serial -> source metadata from canonical USB/IP assignments.

    Provides a single-source-of-truth view so readers do not depend solely on
    the legacy ``usbip_devices_source`` runtime key.
    """
    derived: dict[str, dict[str, Any]] = {}
    for item in (usbip_assignments or {}).values():
        if not isinstance(item, dict):
            continue
        if str(item.get("worker_id") or "") != local_worker_id:
            continue
        if str(item.get("status") or "") not in ACTIVE_USBIP_STATES:
            continue
        host = str(item.get("device_host") or "").strip()
        if not host:
            continue
        source_os = str(item.get("source_os") or "").strip()
        timestamp = float(item.get("timestamp") or 0)
        for serial in item.get("device_serials") or []:
            clean_serial = str(serial or "").strip()
            if not clean_serial:
                continue
            record: dict[str, Any] = {"source": host, "timestamp": timestamp}
            if source_os:
                record["source_os"] = source_os
            derived[clean_serial] = record
    return derived


def prune_legacy_usbip_sources(
    config_manager: Any,
    *,
    local_worker_id: str,
) -> list[str]:
    """Remove stale entries from legacy ``usbip_devices_source`` not in active assignments.

    Returns the list of pruned serial numbers.  Runs under the shared
    ``transport_assignment_lock`` so concurrent attach/detach cannot race.
    """
    if config_manager is None:
        return []
    with transport_assignment_lock:
        legacy = _read_runtime_dict(config_manager, USBIP_LEGACY_SOURCES_KEY)
        if not legacy:
            return []
        canonical = derive_local_usbip_sources(
            load_usbip_assignments(config_manager),
            local_worker_id=local_worker_id,
        )
        stale_serials = [serial for serial in legacy if serial not in canonical]
        if not stale_serials:
            return []
        cleaned = {
            serial: record
            for serial, record in legacy.items()
            if serial in canonical
        }
        config_manager.update_runtime_config({USBIP_LEGACY_SOURCES_KEY: cleaned})
        return stale_serials
