"""Access port for automation worker status.

System health and metrics consume scheduler status through this seam so the
system feature does not import the automation feature directly.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any, TypedDict


logger = logging.getLogger(__name__)

class AutomationWorkerStatus(TypedDict):
    """Scheduler status exposed to health, metrics and automation consumers."""

    running: bool
    enabled: bool
    interval_seconds: int
    executor: str
    last_tick_result: dict[str, Any]
    last_tick_seconds_ago: float | None
    advancement_running: bool


WorkerStatusProvider = Callable[[], AutomationWorkerStatus]

_worker_status_provider: WorkerStatusProvider | None = None


def configure_worker_status_provider(
    provider: WorkerStatusProvider | None,
) -> None:
    """Register or clear the automation worker-status provider."""
    global _worker_status_provider
    _worker_status_provider = provider


def get_worker_status() -> AutomationWorkerStatus:
    """Return scheduler status, or raise when automation is unavailable."""
    if _worker_status_provider is None:
        raise RuntimeError("automation worker status is not configured")
    return _worker_status_provider()


AdvancementGate = Callable[[], bool]

_advancement_gate: AdvancementGate | None = None


def configure_advancement_gate(gate: AdvancementGate | None) -> None:
    """Register or clear the ops kill-switch gate (ADR 0030)."""
    global _advancement_gate
    _advancement_gate = gate


def advancement_paused() -> bool:
    """Whether the ops kill-switch pauses run advancement.

    Unconfigured deployments are not paused. A configured but failing gate
    fails closed: we must never dispatch another destructive stage after an
    administrator's emergency pause can no longer be read.
    """
    if _advancement_gate is None:
        return False
    try:
        return bool(_advancement_gate())
    except Exception:
        logger.exception("automation advancement gate unavailable; pausing new work")
        return True


ActiveRunIdsProvider = Callable[[], set[str]]

_active_run_ids_provider: ActiveRunIdsProvider | None = None


def configure_active_run_ids_provider(
    provider: ActiveRunIdsProvider | None,
) -> None:
    """Register or clear the non-terminal automation run-id provider."""
    global _active_run_ids_provider
    _active_run_ids_provider = provider


def active_run_ids() -> set[str] | None:
    """Run IDs still queued/in-flight; ``None`` when the lookup fails.

    Ops disk hygiene consumes this to skip staged firmware a live run may
    replay (fail-closed). An unconfigured provider also returns ``None`` so
    cleanup never guesses "nothing is referenced".
    """
    if _active_run_ids_provider is None:
        return None
    try:
        return _active_run_ids_provider()
    except Exception:
        return None
