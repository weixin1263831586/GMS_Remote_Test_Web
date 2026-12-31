"""One private-assistant turn, owned by the account and acted by the caller.

The HTTP request opens the turn. A model loop that continues after the
response is a handoff: the request must not close it, and the background
exit is what records completed, failed, or cancelled. ``stopping`` is only
the cancel request. ``cancelled`` is written when that background exit is
observed.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from foundation.task_runtime.execution import OwnedExecution
from foundation.task_runtime.lifecycle import TaskKindContract, TaskPhase, TaskScope, register_task_kind
from foundation.task_runtime.mirror import bound_task_registry
from foundation.task_runtime.registry import TaskRegistryError
from foundation.web.error_model import ApiError


logger = logging.getLogger(__name__)

KIND = "assistant_turn"

ASSISTANT_TURN = register_task_kind(TaskKindContract(
    kind=KIND,
    scope=TaskScope.ACCOUNT,
    transitions={
        "accepted": {"running", "stopping", "failed"},
        "running": {"stopping", "completed", "failed"},
        "stopping": {"cancelled", "failed"},
    },
    phases={
        "accepted": TaskPhase.QUEUED,
        "running": TaskPhase.RUNNING,
        "stopping": TaskPhase.STOPPING,
        "completed": TaskPhase.SUCCEEDED,
        "failed": TaskPhase.FAILED,
        "cancelled": TaskPhase.CANCELLED,
    },
    terminal=frozenset({"completed", "failed", "cancelled"}),
    cancellable=frozenset({"accepted", "running"}),
    idempotent_updates=True,
    startup_recovery=True,
))

_OWNER_REQUEST = "request"
_OWNER_BACKGROUND = "background"


@dataclass
class _ActiveTurn:
    """Single in-memory owner binding for one session's live turn handle."""

    execution: OwnedExecution
    owner: str = _OWNER_REQUEST
    on_close: Callable[[], None] | None = None


_turns_lock = threading.RLock()
_turns: dict[str, _ActiveTurn] = {}


def start_assistant_turn(
    session: dict[str, Any],
    actor_id: str,
    *,
    on_close: Callable[[], None] | None = None,
) -> None:
    """Open a turn without letting another request inherit its execution."""
    session_id = str(session.get("session_id") or "").strip()
    owner_id = str(session.get("owner_id") or "").strip()
    actor = str(actor_id or "").strip()
    with _turns_lock:
        if session_id in _turns:
            raise ApiError.conflict("当前会话已有未结束的任务")
    if bound_task_registry() is None:
        raise ApiError.dependency_unavailable("Assistant turn requires the task registry")
    if not session_id or not owner_id or not actor:
        raise ApiError.forbidden("Assistant turn requires an explicit identity")
    handle = OwnedExecution(
        KIND, owner_id, actor,
        payload={"session_id": session_id},
    )
    try:
        handle.open(status="accepted")
        handle.mark("running")
    except Exception:
        logger.exception("Assistant turn was not registered for %s", session_id)
        handle.fail("registration_failed")
        raise
    if not handle.engaged:
        raise ApiError.dependency_unavailable("Assistant turn execution was not granted")
    with _turns_lock:
        if session_id in _turns:
            handle.fail("superseded_concurrent_turn")
            raise ApiError.conflict("当前会话已有未结束的任务")
        _turns[session_id] = _ActiveTurn(
            execution=handle, owner=_OWNER_REQUEST, on_close=on_close,
        )


def handoff_assistant_turn(session_id: str) -> None:
    """The model loop, not the HTTP request, owns the close."""
    with _turns_lock:
        turn = _turns.get(session_id)
        if turn is not None and turn.owner == _OWNER_REQUEST:
            turn.owner = _OWNER_BACKGROUND


def turn_owner(session_id: str) -> str:
    """Which side currently closes this turn: request, background, or empty."""
    with _turns_lock:
        turn = _turns.get(session_id)
        return turn.owner if turn is not None else ""


def request_stop_assistant_turn(session_id: str) -> None:
    """Record stopping. The turn stays open until the worker confirms exit."""
    with _turns_lock:
        turn = _turns.get(session_id)
    if turn is None:
        return
    turn.execution.request_cancel()


def release_assistant_turn(session_id: str, outcome: str, *, owner: str | None) -> None:
    """Close the turn when ``owner`` still holds it. ``None`` confirms a stop."""
    with _turns_lock:
        turn = _turns.get(session_id)
        if turn is None:
            return
        if owner is not None and turn.owner != owner:
            return
        handle = turn.execution
    registry_failed = False
    try:
        if outcome == "failed":
            # An exception while stopping is not evidence of observed exit
            # of all downstream work. Preserve failure, not false cancellation.
            handle.fail("turn_failed")
        elif handle.status == "stopping" or outcome == "cancelled":
            if handle.status != "stopping":
                handle.request_cancel()
            if handle.status == "stopping":
                handle.confirm_stop("cancelled")
            elif handle.engaged:
                handle.fail("stop_unconfirmed")
        elif handle.engaged:
            handle.mark("completed")
    except TaskRegistryError:
        registry_failed = True
        logger.exception("Assistant turn %s was not closed", session_id)
    closed_callback: Callable[[], None] | None = None
    if not handle.engaged or registry_failed:
        with _turns_lock:
            current = _turns.get(session_id)
            if current is not None and current.execution is handle:
                _turns.pop(session_id, None)
                closed_callback = current.on_close
                current.on_close = None
    if closed_callback is not None:
        try:
            closed_callback()
        except Exception:
            logger.exception("Assistant turn close callback failed for %s", session_id)
