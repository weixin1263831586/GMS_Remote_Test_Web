"""Serial capture task.

Starting capture registers ``running``. Stopping capture first records
``stopping`` and only records ``completed`` after the reader thread has
exited. A thread that is still alive leaves the task in ``stopping``.
"""

from __future__ import annotations

import logging
import threading

from foundation.error_model import ApiError
from foundation.task_execution import OwnedExecution
from foundation.task_lifecycle import TaskKindContract, TaskPhase, TaskScope, register_task_kind
from foundation.task_mirror import bound_task_registry
from foundation.task_registry import TaskRegistryError


logger = logging.getLogger(__name__)

KIND = "device_log"

DEVICE_LOG = register_task_kind(TaskKindContract(
    kind=KIND,
    scope=TaskScope.ACCOUNT,
    transitions={
        "queued": {"running", "stopping", "failed"},
        "running": {"stopping", "failed"},
        "stopping": {"completed", "cancelled", "failed"},
    },
    phases={
        "queued": TaskPhase.QUEUED,
        "running": TaskPhase.RUNNING,
        "stopping": TaskPhase.STOPPING,
        "completed": TaskPhase.SUCCEEDED,
        "failed": TaskPhase.FAILED,
        "cancelled": TaskPhase.CANCELLED,
    },
    terminal=frozenset({"completed", "failed", "cancelled"}),
    cancellable=frozenset({"queued", "running"}),
    idempotent_updates=True,
    startup_recovery=True,
))

_LIVE: dict[str, OwnedExecution] = {}
_LOCK = threading.RLock()


def begin_device_log(port_key: str, owner_id: str, actor_id: str) -> OwnedExecution | None:
    """Acquire one capture execution, never reuse a stopping or foreign task."""
    owner = str(owner_id or "").strip()
    actor = str(actor_id or "").strip()
    if bound_task_registry() is None:
        raise ApiError.dependency_unavailable("Device log capture requires the task registry")
    if not owner or not actor:
        raise ApiError.forbidden("Device log capture requires an explicit identity")
    with _LOCK:
        current = _LIVE.get(port_key)
        if current is not None:
            if (current.engaged and current.status == "running"
                    and current.owner_id == owner and current.actor_id == actor):
                return current
            raise ApiError.conflict("Previous device log capture has not been reconciled")
        handle = OwnedExecution(KIND, owner, actor, payload={"port_key": port_key})
        try:
            handle.open()
            handle.mark("running")
        except Exception:
            logger.exception("Device log capture was not registered for %s", port_key)
            handle.fail("registration_failed")
            raise
        if not handle.engaged:
            raise ApiError.dependency_unavailable("Device log execution was not granted")
        _LIVE[port_key] = handle
        return handle


def capture_execution_current(port_key: str, task_id: str) -> bool:
    """A persisted binding alone never authorizes a capture write."""
    if bound_task_registry() is None:
        # No registry means no way to prove this capture still holds its fence.
        return False
    with _LOCK:
        handle = _LIVE.get(port_key)
        return bool(
            handle and handle.task_id == task_id
            and handle.execution_current(status="running")
        )


def request_stop_device_log(port_key: str) -> None:
    with _LOCK:
        handle = _LIVE.get(port_key)
        if handle is not None:
            handle.request_cancel()


def finish_device_log(port_key: str, *, worker_stopped: bool) -> bool:
    """Confirm completion only after the reader is gone."""
    if not worker_stopped:
        return False
    with _LOCK:
        handle = _LIVE.get(port_key)
        if handle is None:
            return True
        try:
            if handle.status != "stopping":
                handle.request_cancel()
            if handle.status == "stopping":
                handle.confirm_stop("completed")
        except TaskRegistryError:
            logger.exception("Device log stop was not confirmed for %s", port_key)
            return False
        if handle.status in {"completed", "cancelled", "failed"}:
            _record_capture_receipt(handle)
            _LIVE.pop(port_key, None)
            return True
        return False


def _record_capture_receipt(handle: OwnedExecution) -> None:
    """Best-effort diagnosis receipt. A missing store does not undo the stop."""
    try:
        from features.diagnosis import bound_diagnosis_repository

        repository = bound_diagnosis_repository()
        if repository is None or handle.execution is None:
            return
        repository.record_observation(
            handle.owner_id, handle.actor_id, "device_log", handle.task_id,
            fingerprint=handle.task_id,
            evidence_revision=str(handle.execution.generation),
            result={
                "read_model": {"kind": "device_log", "task_id": handle.task_id},
                "outcome": handle.status,
            },
        )
    except Exception:
        logger.exception("Device log receipt was not stored for %s", getattr(handle, "task_id", ""))


def fail_device_log(port_key: str, handle: OwnedExecution, reason: str) -> None:
    """Compensate a capture registration whose binding was never committed."""
    with _LOCK:
        if _LIVE.get(port_key) is handle:
            handle.fail(reason)
            if handle.status == "failed":
                _LIVE.pop(port_key, None)
