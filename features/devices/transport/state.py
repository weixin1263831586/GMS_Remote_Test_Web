"""Unified transport state vocabulary and reconciler contract.

Both USB/IP and adb-proxy keep their own protocol adapters and adapter-native
status values for backward compatibility, while mapping onto one canonical
lifecycle state and readiness model for scheduling, UI and diagnostics.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


TRANSPORT_LOCAL_USB = "local_usb"
TRANSPORT_USBIP = "usbip"
TRANSPORT_ADB_PROXY = "adb_proxy"

ACTIVE_USBIP_STATES: frozenset[str] = frozenset({
    "attaching",
    "attached",
    "unknown",
    "cleanup_required",
})
PENDING_USBIP_STATES: frozenset[str] = frozenset({
    "unknown",
    "cleanup_required",
})
ACTIVE_ADB_PROXY_STATES: frozenset[str] = frozenset({
    "connecting",
    "connected",
    "recovering",
    "degraded_source",
    "degraded_target",
    "device_missing",
    "host_offline",
})

READY_TRANSPORT_STATES: frozenset[str] = frozenset({"connected", "attached"})
PENDING_TRANSPORT_STATES: frozenset[str] = frozenset({
    "connecting",
    "attaching",
    "recovering",
})
DEGRADED_TRANSPORT_STATES: frozenset[str] = frozenset({
    "degraded_source",
    "degraded_target",
    "device_missing",
    "unknown",
    "cleanup_required",
})
DISCONNECTING_TRANSPORT_STATES: frozenset[str] = frozenset({
    "detaching",
    "disconnecting",
})
FAILED_TRANSPORT_STATES: frozenset[str] = frozenset({
    "connect_failed",
    "disconnect_failed",
    "host_offline",
})
ONLINE_PROTOCOL_STATES: frozenset[str] = frozenset({
    "adb",
    "fastboot",
    "recovery",
})


def normalize_transport_state(raw_state: str) -> str:
    """Map adapter-specific status strings onto a single canonical lifecycle phase."""
    state = str(raw_state or "unknown").strip().lower()
    if state in READY_TRANSPORT_STATES:
        return "connected"
    if state in PENDING_TRANSPORT_STATES:
        return "connecting"
    if state in DISCONNECTING_TRANSPORT_STATES:
        return "disconnecting"
    if state in DEGRADED_TRANSPORT_STATES:
        return "degraded"
    if state in FAILED_TRANSPORT_STATES:
        return "failed"
    if state in {"disconnected", "detached", "idle"}:
        return "disconnected"
    return "degraded"


def readiness_for_state(state: str, protocol_state: str = "unknown") -> str:
    """Compute unified scheduling readiness from transport + protocol state."""
    normalized_state = str(state or "unknown").strip().lower()
    normalized_protocol = str(protocol_state or "unknown").strip().lower()
    if normalized_state in READY_TRANSPORT_STATES:
        return (
            "test_ready"
            if normalized_protocol in ONLINE_PROTOCOL_STATES
            else "transport_ready"
        )
    if normalized_state in PENDING_TRANSPORT_STATES:
        return "transport_pending"
    if normalized_state in DEGRADED_TRANSPORT_STATES:
        return "degraded"
    return "not_ready"


@runtime_checkable
class TransportReconciler(Protocol):
    """Shared reconciliation contract for Worker heartbeat / probe adapters."""

    def observe_worker(self, worker_id: str, status: dict[str, Any]) -> None:
        """Record latest Worker-reported transport observation."""
        ...

    def reconcile_status(self, assignment: dict[str, Any]) -> str:
        """Return effective adapter state after applying observations and grace rules."""
        ...
