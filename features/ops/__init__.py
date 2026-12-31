"""Ops foundation: alert ledger, global kill-switch and disk hygiene.

The single persistence point for unattended-operation bookkeeping. Other
features consume these capabilities only through foundation ports
(``foundation.ports.ops`` / ``foundation.ports.automation``) — the composition
root wires them via :func:`register_ops_ports` at startup, which keeps the
feature graph acyclic (ADR 0030).
"""

from importlib import import_module

from features.ops.disk_artifacts import cached_disk_artifacts
from features.ops.service import (
    advancement_paused,
    get_ops_store,
    record_incident,
    set_advancement_paused,
)


def register_ops_ports() -> None:
    """Wire ops capabilities into the foundation ports (composition root).

    Called once from ``bootstrap.dependencies``; importing this package alone
    does not wire the ports, so unconfigured deployments keep their documented
    fail-open behaviour (no incidents, no sweeps, advancement never paused).
    """
    from foundation.ports.automation import configure_advancement_gate
    from foundation.ports.ops import (
        configure_alert_sweep,
        configure_disk_hygiene,
        configure_disk_inventory,
        configure_incident_recorder,
    )

    from .disk_hygiene import run_cleanup
    from .sweep import run_ops_sweep

    configure_incident_recorder(record_incident)
    configure_advancement_gate(advancement_paused)
    configure_alert_sweep(run_ops_sweep)
    configure_disk_hygiene(run_cleanup)
    configure_disk_inventory(cached_disk_artifacts)


_LAZY_API_EXPORTS = {
    "DiskCleanupRequest": ".api",
    "KillSwitchRequest": ".api",
    "router": ".api",
}


def __getattr__(name: str):
    if name not in _LAZY_API_EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(_LAZY_API_EXPORTS[name], __name__), name)
    globals()[name] = value
    return value


__all__ = [
    "DiskCleanupRequest",
    "KillSwitchRequest",
    "advancement_paused",
    "cached_disk_artifacts",
    "get_ops_store",
    "record_incident",
    "register_ops_ports",
    "router",
    "set_advancement_paused",
]
