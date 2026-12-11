"""Registry-issued execution fences for automation runs.

A run's row records paths, results and its domain state; the durable execution
authority comes from ``TaskRegistry``. ``automation_run`` is a projection task,
so an attempt obtains its generation and token from
``TaskRegistry.issue_domain_fence`` and copies them into the run row. The
domain never mints its own generation: reopening a claim with a locally
incremented counter would let two authorities disagree about who owns the run.

Writes then carry the issued fence. Until the registry is bound (a single
process, or an injected test registry) the row's own fence still acts as a
compare-and-swap guard, and a bound registry additionally rejects a token that
is no longer the current attempt.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from foundation.task_lifecycle import idempotency_key
from foundation.task_mirror import bound_task_registry
from foundation.task_registry import TaskExecution, TaskRegistryError
from foundation.timestamps import utc_now

from .models import AUTOMATION_RUN


class AutomationFenceError(RuntimeError):
    """The run's execution authority is missing, stale or not issued by the registry."""


def fence_task_id(run_id: str, owner_id: str) -> str:
    """Durable projection id of one run, as delivered by the task mirror."""
    return idempotency_key(AUTOMATION_RUN.kind, run_id, owner_id=owner_id)


def issue_fence(run: dict[str, Any]) -> TaskExecution:
    """Ask the registry for this run's next execution generation.

    Raises ``AutomationFenceError`` when no registry is bound or the projection
    has not been delivered yet: a run cannot be executed under an authority the
    shared registry does not know about.
    """
    registry = bound_task_registry()
    if registry is None:
        raise AutomationFenceError('automation execution requires the shared task registry')
    run_id = str(run.get('id') or '').strip()
    owner_id = str(run.get('created_by') or '').strip()
    actor_id = str(run.get('actor_id') or '').strip()
    if not run_id or not owner_id or not actor_id:
        raise AutomationFenceError('automation run has no explicit Owner and Actor')
    expected = int(run.get('execution_generation') or 0) + 1
    try:
        return registry.issue_domain_fence(
            fence_task_id(run_id, owner_id),
            owner_id=owner_id,
            actor_id=actor_id,
            expected_generation=expected,
        )
    except (TaskRegistryError, OSError, sqlite3.Error) as exc:
        raise AutomationFenceError(str(exc) or 'automation execution fence was not issued') from exc


def fence_is_current(run: dict[str, Any]) -> bool:
    """True while the fence recorded on the run row is still the current attempt."""
    registry = bound_task_registry()
    if registry is None:
        return True
    run_id = str(run.get('id') or '').strip()
    owner_id = str(run.get('created_by') or '').strip()
    token = str(run.get('lease_owner') or '').strip()
    generation = int(run.get('execution_generation') or 0)
    if not run_id or not owner_id or not token or generation < 1:
        return False
    try:
        return registry.domain_fence_matches(
            fence_task_id(run_id, owner_id),
            owner_id=owner_id,
            generation=generation,
            token=token,
        )
    except (TaskRegistryError, OSError, sqlite3.Error):
        return False


def lease_deadline(seconds: int) -> str:
    """Expiry stamp for a run lease, kept in the row so polling stays cheap."""
    from datetime import timedelta

    return (utc_now() + timedelta(seconds=max(10, seconds))).isoformat(timespec='microseconds')
