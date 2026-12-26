"""Domain service for USB/IP assignment reservation and cross-transport checks.

Mirrors ``ADBProxyService`` by centralizing USB/IP assignment state mutations
and cross-transport conflict validation under the shared
``transport_assignment_lock`` so ``connection_api.py`` stays focused on HTTP
and transport orchestration.
"""

from __future__ import annotations

import os
import shutil
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from foundation.config.runtime_env import env_get
from foundation.net.transport_contract import execute_external_transport

from ..transport import store as transport_store
from ..transport.state import PENDING_USBIP_STATES
from .assignments import (
    load_usbip_assignments,
    next_transport_generation,
    save_usbip_assignments,
    usbip_assignment_key,
)
from .persistence import usbip_assignment_lock


@dataclass(frozen=True)
class AttachReservation:
    """Result of atomically reserving USB/IP busids for a Worker attach."""

    generation: int
    operation_id: str
    adb_proxy_routes: list[dict[str, Any]]
    proxy_serials: set[str]


class USBIPService:
    """Coordinate USB/IP assignment reservations under the shared transport lock."""

    def __init__(self) -> None:
        self._lock = usbip_assignment_lock

    def _current_adb_proxy_assignments(self) -> dict[str, dict[str, Any]]:
        from ..adb.proxy_service import adb_proxy_service

        return adb_proxy_service.assignments()

    def reserve_remote_attach(
        self,
        *,
        device_host: str,
        worker_id: str,
        busids: list[str],
        network_quality: dict[str, Any] | None,
        stale_seconds: float,
        candidate_serials: list[str] | set[str] = (),
        load_assignments: Callable[[], dict[str, dict[str, Any]]] | None = None,
        save_assignments: Callable[[dict[str, dict[str, Any]]], Any] | None = None,
        load_adb_proxy_routes: Callable[[str], list[dict[str, Any]]] | None = None,
    ) -> tuple[AttachReservation | None, str | None]:
        """Atomically validate conflicts and persist ``attaching`` placeholders.

        Runs both USB/IP busid conflict checks and ADB Proxy cross-transport
        route checks under ``transport_assignment_lock`` so concurrent USB/IP
        attach and ADB Proxy connect operations cannot race.
        """
        reader = load_assignments or load_usbip_assignments
        writer = save_assignments or save_usbip_assignments
        with self._lock:
            assignments = reader()
            now = time.time()
            assignments = {
                key: value
                for key, value in assignments.items()
                if not (
                    value.get("status") == "attaching"
                    and now - float(value.get("timestamp") or 0) > stale_seconds
                )
            }
            conflicts = [
                busid
                for busid in busids
                if (
                    assignments.get(
                        usbip_assignment_key(device_host, busid), {}
                    ).get("worker_id")
                    not in {None, "", worker_id}
                )
                or assignments.get(
                    usbip_assignment_key(device_host, busid), {}
                ).get("status")
                in ({"attaching"} | PENDING_USBIP_STATES)
            ]
            if conflicts:
                conflict_targets = sorted({
                    str(
                        assignments.get(
                            usbip_assignment_key(device_host, busid), {}
                        ).get("worker_id")
                        or ""
                    )
                    for busid in conflicts
                } - {""})
                suffix = (
                    f" → {', '.join(conflict_targets)}"
                    if conflict_targets
                    else ""
                )
                return None, f"USB设备已接入其他主机: {', '.join(conflicts)}{suffix}"

            if load_adb_proxy_routes is not None:
                adb_proxy_routes = load_adb_proxy_routes(worker_id)
                proxy_serials = {
                    str(serial or "").strip()
                    for route in adb_proxy_routes
                    for serial in route.get("devices") or []
                    if str(serial or "").strip()
                }
                serial_conflicts = sorted(
                    {str(s or "").strip() for s in candidate_serials if str(s or "").strip()}
                    & proxy_serials
                )
            else:
                adb_proxy_routes, proxy_serials, serial_conflicts = (
                    transport_store.inspect_adb_proxy_target_routes(
                        self._current_adb_proxy_assignments(),
                        target_worker_id=worker_id,
                        candidate_serials=candidate_serials,
                    )
                )
            if serial_conflicts:
                return (
                    None,
                    "所选USB/IP设备与当前ADB Proxy设备序列号冲突: "
                    + ", ".join(serial_conflicts),
                )

            operation_generation = next_transport_generation(assignments)
            operation_id = f"usbip-attach-{uuid.uuid4().hex}"
            for busid in busids:
                assignments[usbip_assignment_key(device_host, busid)] = {
                    "device_host": device_host,
                    "source_host": "",
                    "worker_id": worker_id,
                    "busid": busid,
                    "status": "attaching",
                    "generation": operation_generation,
                    "operation_id": operation_id,
                    "network_quality": network_quality,
                    "timestamp": time.time(),
                }
            writer(assignments)
            return (
                AttachReservation(
                    generation=operation_generation,
                    operation_id=operation_id,
                    adb_proxy_routes=adb_proxy_routes,
                    proxy_serials=proxy_serials,
                ),
                None,
            )

    def check_local_attach_conflicts(
        self,
        *,
        device_host: str,
        worker_id: str,
        busids: list[str],
        candidate_serials: list[str] | set[str] = (),
        load_assignments: Callable[[], dict[str, dict[str, Any]]] | None = None,
        load_adb_proxy_routes: Callable[[str], list[dict[str, Any]]] | None = None,
    ) -> tuple[list[dict[str, Any]], set[str], str | None]:
        """Validate Controller-local USB/IP attach under the shared lock."""
        reader = load_assignments or load_usbip_assignments
        with self._lock:
            assignments = reader()
            conflicts = [
                busid
                for busid in busids
                if assignments.get(
                    usbip_assignment_key(device_host, busid), {}
                ).get("worker_id")
                not in {None, "", worker_id}
            ]
            if conflicts:
                conflict_targets = sorted({
                    str(
                        assignments.get(
                            usbip_assignment_key(device_host, busid), {}
                        ).get("worker_id")
                        or ""
                    )
                    for busid in conflicts
                } - {""})
                suffix = (
                    f" → {', '.join(conflict_targets)}"
                    if conflict_targets
                    else ""
                )
                return [], set(), f"USB设备已接入其他主机: {', '.join(conflicts)}{suffix}"

            if load_adb_proxy_routes is not None:
                adb_proxy_routes = load_adb_proxy_routes(worker_id)
                proxy_serials = {
                    str(serial or "").strip()
                    for route in adb_proxy_routes
                    for serial in route.get("devices") or []
                    if str(serial or "").strip()
                }
                serial_conflicts = sorted(
                    {str(s or "").strip() for s in candidate_serials if str(s or "").strip()}
                    & proxy_serials
                )
            else:
                adb_proxy_routes, proxy_serials, serial_conflicts = (
                    transport_store.inspect_adb_proxy_target_routes(
                        self._current_adb_proxy_assignments(),
                        target_worker_id=worker_id,
                        candidate_serials=candidate_serials,
                    )
                )
            if serial_conflicts:
                return (
                    adb_proxy_routes,
                    proxy_serials,
                    "所选USB/IP设备与当前ADB Proxy设备序列号冲突: "
                    + ", ".join(serial_conflicts),
                )
            return adb_proxy_routes, proxy_serials, None

    @staticmethod
    def native_executor_path() -> str:
        """Resolve installed ``gms-usbip-control`` binary path for local execution."""
        explicit = str(env_get("GMS_USBIP_CONTROL_BIN", "") or "").strip()
        if explicit and os.path.isfile(explicit) and os.access(explicit, os.X_OK):
            return explicit
        return shutil.which("gms-usbip-control") or ""

    def execute_local_native(
        self,
        action: str,
        payload: dict[str, Any],
        *,
        timeout: int = 90,
    ) -> dict[str, Any] | None:
        """Execute a Controller-local USB/IP action via ``gms-usbip-control`` if present.

        Returns ``None`` when the native Rust binary is not installed on the
        Controller host so callers can safely fall back to the legacy path.
        """
        binary = self.native_executor_path()
        if not binary:
            return None
        return execute_external_transport(
            [binary],
            "usbip",
            action,
            payload,
            timeout=timeout,
        )

    def commit_remote_attach(
        self,
        *,
        device_host: str,
        worker_id: str,
        requested_busids: list[str],
        prepared: dict[str, Any],
        source_devices: dict[str, str],
        attached_serials: list[str],
        operation_generation: int,
        operation_id: str,
        load_assignments: Callable[[], dict[str, dict[str, Any]]] | None = None,
        save_assignments: Callable[[dict[str, dict[str, Any]]], Any] | None = None,
    ) -> None:
        """Atomically persist final ``attached`` state under the shared lock."""
        reader = load_assignments or load_usbip_assignments
        writer = save_assignments or save_usbip_assignments
        prepared_busids = list(prepared.get("busids") or [])
        prepared_set = set(prepared_busids)
        with self._lock:
            assignments = reader()
            for requested_busid in requested_busids:
                if requested_busid not in prepared_set:
                    assignments.pop(
                        usbip_assignment_key(device_host, requested_busid),
                        None,
                    )
            for busid in prepared_busids:
                busid_serials = (
                    [source_devices[busid]]
                    if source_devices.get(busid)
                    else attached_serials
                    if len(prepared_busids) == 1
                    else []
                )
                assignments[usbip_assignment_key(device_host, busid)] = {
                    "device_host": device_host,
                    "source_host": prepared["source_host"],
                    "source_os": prepared.get("source_os") or "windows",
                    "worker_id": worker_id,
                    "busid": busid,
                    "device_serials": busid_serials,
                    "status": "attached",
                    "generation": operation_generation,
                    "operation_id": operation_id,
                    "timestamp": time.time(),
                }
            writer(assignments)


usbip_service = USBIPService()
