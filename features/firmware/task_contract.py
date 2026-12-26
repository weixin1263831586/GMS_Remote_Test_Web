"""Lifecycle of one firmware burn, shared by every burn backend.

A burn is the platform's most destructive operation: it reboots boards into
Loader, hands USB ownership between hosts and keeps device locks when a remote
exit cannot be confirmed. Until now that flow owned no task record, so a burn
that died with its HTTP waiter left no durable statement of what was started,
for which account, or whether it ever reached a terminal state — and a restarted
Controller could not tell "no burn" from "burn of unknown outcome".

This module declares the kind's contract and registers the running burn in
``foundation.task_runtime.registry``. The flasher keeps everything it already owns (the
per-device results, locks, approval consumption); the registry owns identity,
status and the event log, so the burn is observable from another process and
after a restart.

A burn never resumes and is never cancelled through the registry: continuing a
half-finished flash, or reporting ``cancelled`` for work that physically
continued, would both be lies.
"""

from __future__ import annotations

import logging
import sqlite3
import uuid
from collections.abc import Iterable, Mapping
from typing import Any

from foundation.observability.timestamps import try_parse_utc, utc_now
from foundation.task_runtime.execution import OwnedExecution
from foundation.task_runtime.lifecycle import (
    TaskKindContract,
    TaskPhase,
    TaskScope,
    idempotency_key,
    register_task_kind,
)
from foundation.task_runtime.mirror import bound_task_registry
from foundation.task_runtime.registry import TaskRegistryError
from foundation.web.error_model import ApiError


logger = logging.getLogger(__name__)

KIND = 'firmware_burn'

REQUESTED = 'requested'
FLASHING = 'flashing'
SUCCEEDED = 'succeeded'
# Some boards of a multi-device request flashed and the batch then stopped: the
# request is over, but "succeeded" would misreport the untouched boards.
PARTIAL = 'partial'
FAILED = 'failed'

FIRMWARE_BURN = register_task_kind(TaskKindContract(
    kind=KIND,
    scope=TaskScope.ACCOUNT,
    transitions={
        # A request can be refused before any board is touched (approval
        # rejected, ownership handoff failed), so `requested` closes as failed;
        # only a request that reached `flashing` can report a flash outcome.
        REQUESTED: {FLASHING, FAILED},
        FLASHING: {SUCCEEDED, PARTIAL, FAILED},
    },
    phases={
        REQUESTED: TaskPhase.QUEUED,
        FLASHING: TaskPhase.RUNNING,
        SUCCEEDED: TaskPhase.SUCCEEDED,
        PARTIAL: TaskPhase.PARTIAL,
        FAILED: TaskPhase.FAILED,
    },
    terminal=frozenset({SUCCEEDED, PARTIAL, FAILED}),
    resumable=frozenset(),
    cancellable=frozenset(),
    # An accepted burn runs inside the Controller process. A restart has no
    # executor left to finish it, so bootstrap must close the open record
    # instead of leaving a caller polling a burn that nobody is running.
    startup_recovery=True,
))


class BurnTask:
    """Firmware-specific contract backed by a single ``OwnedExecution`` handle.

    ``owner_id`` is the resource owner (the device-fencing identity) and
    ``actor_id`` the acting principal. Registration, lease heartbeat, and
    fencing are delegated to ``foundation.task_runtime.execution.OwnedExecution``; this
    class owns only firmware batch classification and non-resumable close rules.
    """

    def __init__(
        self,
        owner_id: str,
        *,
        actor_id: str = "",
        devices: Iterable[str] = (),
        firmware: str = "",
        firmware_sha256: str = "",
        erase_flash: bool = False,
        operation_id: str = "",
    ):
        self.task_id = str(operation_id or "").strip() or uuid.uuid4().hex
        self.owner_id = str(owner_id or "").strip()
        self.actor_id = str(actor_id or "").strip()
        self.devices = [str(device) for device in devices]
        self.firmware = str(firmware or "")
        self.firmware_sha256 = str(firmware_sha256 or "")
        self.erase_flash = erase_flash
        self.execution_id = idempotency_key(KIND, self.task_id, owner_id=self.owner_id) if self.owner_id else ""
        self.closed = False
        self.outcome_persisted = False
        # Per-device rows and success flag the workflow observed. An accepted
        # burn is closed by whoever holds the workflow's response, so the
        # verdict has to survive the workflow's own locals.
        self.outcome_rows: list[dict[str, Any]] = []
        self.outcome_succeeded = False
        self._handle: OwnedExecution | None = None

    @property
    def status(self) -> str:
        return self._handle.status if self._handle is not None else ""

    @property
    def active(self) -> bool:
        """Whether the burn has a registered, non-closed execution."""
        return self._handle is not None and not self.closed

    @property
    def task_generation(self) -> int | None:
        """Execution generation issued by ``TaskRegistry`` for this burn attempt."""
        return self._handle.generation if self._handle is not None else None

    def start(self) -> None:
        """Register the request once; the payload is immutable after creation."""
        if bound_task_registry() is None or not self.owner_id:
            raise ApiError.dependency_unavailable("Firmware task registration is unavailable")
        if not self.actor_id:
            raise ApiError.forbidden("Firmware burn requires an explicit acting principal")
        handle = OwnedExecution(
            KIND,
            self.owner_id,
            self.actor_id,
            task_id=self.execution_id,
            key=self.task_id,
            payload={
                "devices": self.devices,
                "firmware": self.firmware,
                "firmware_sha256": self.firmware_sha256,
                "erase_flash": self.erase_flash,
            },
        )
        handle.open(status=REQUESTED, heartbeat=False)
        self._handle = handle

    async def start_heartbeat(self) -> None:
        """Keep long-running transfers and flashing under the shared lease scope."""
        if self._handle is None:
            raise ApiError.dependency_unavailable("Firmware task is not registered")
        await self._handle.start_async_heartbeat()

    async def stop_heartbeat(self) -> None:
        if self._handle is not None:
            await self._handle.stop_async_heartbeat()

    def check_execution(self) -> None:
        """Fail closed before dispatching another physical operation."""
        if self._handle is None or not self._handle.refresh_lease():
            raise ApiError.dependency_unavailable("Firmware execution lease is unavailable")

    def mark(self, status: str) -> None:
        """Advance to a non-terminal stage; a closed burn never reopens."""
        if self.closed or status in FIRMWARE_BURN.terminal:
            return
        if not self.active or self._handle is None:
            raise ApiError.dependency_unavailable("Firmware task is not registered")
        self.check_execution()
        try:
            self._handle.mark(status)
        except (TaskRegistryError, OSError, sqlite3.Error) as exc:
            logger.exception("Firmware execution transition rejected for %s", self.task_id)
            raise ApiError.dependency_unavailable("Firmware execution is not authorized") from exc

    def note_outcome(self, results: Iterable[Mapping[str, Any]], *, succeeded: bool) -> None:
        """Remember the workflow's verdict for a caller that closes the record."""
        self.outcome_rows = [dict(row) for row in results]
        self.outcome_succeeded = bool(succeeded)

    def close(
        self,
        results: Iterable[Mapping[str, Any]],
        *,
        succeeded: bool,
        error: str | None = None,
        result: Mapping[str, Any] | None = None,
    ) -> None:
        """Close once, classifying the batch by what actually reached the boards.

        A request that never reached ``flashing`` always closes as ``failed``.
        If persisting the terminal outcome fails, the burn stays open with
        ``outcome_persisted`` ``False``: callers never mistake an unpersisted
        close for durable truth, and the fence that must correct the record is
        still held.

        ``result`` defaults to the per-device rows and ``error`` to the first
        failing row's reason: a burn accepted for background execution has no
        HTTP response left for the caller to read, so its verdict has to be in
        the record itself.
        """
        if not self.active or self._handle is None:
            return
        rows = list(results)
        if self.status != FLASHING:
            logger.warning(
                "firmware burn %s closed as failed: the flashing stage was never reached",
                self.task_id,
            )
            status = FAILED
        elif succeeded:
            status = SUCCEEDED
        elif any(row.get("success") for row in rows):
            status = PARTIAL
        else:
            status = FAILED
        if result is None:
            result = {"results": rows} if rows else None
        if error is None and status is not SUCCEEDED:
            error = self._first_failure(rows) or None
        try:
            self._handle.mark(
                status,
                result=dict(result) if result is not None else None,
                error=error[:300] if error else None,
            )
        except (ApiError, TaskRegistryError, OSError, sqlite3.Error):
            # The execution handle is the only writer of this task's terminal
            # state. Closing the local object here would strand the durable
            # record in its last non-terminal status with nobody left holding
            # the fence to correct it, so the handle stays open for a retry or
            # for startup reconciliation to close it.
            self.outcome_persisted = False
            logger.exception("Failed to close firmware task %s", self.task_id)
            return
        self.outcome_persisted = True
        self.closed = True

    @staticmethod
    def _first_failure(rows: Iterable[Mapping[str, Any]]) -> str:
        """Name the first failed device and stage, so a poll explains the verdict."""
        for row in rows:
            if row.get("success"):
                continue
            device = str(row.get("device") or "").strip()
            stage = str(row.get("stage") or "").strip()
            reason = str(row.get("error") or "").strip()
            label = ": ".join(part for part in (device, stage) if part)
            detail = f"{label}: {reason}" if label else reason
            if detail:
                return detail
        return ""


def burn_task_id(*, operation_id: str, owner_id: str) -> str:
    """Durable registry id of the burn a public operation id names."""
    return idempotency_key(
        KIND, str(operation_id or "").strip(), owner_id=str(owner_id or "").strip(),
    )


def burn_status(*, operation_id: str, owner_id: str) -> dict[str, Any] | None:
    """Read one burn record by public operation id inside the owner scope.

    An accepted burn outlives its HTTP request, so the record is the only
    statement of what was started and how it ended. ``None`` means the id is
    not a burn of this owner: another account's operation is indistinguishable
    from a missing one.
    """
    registry = bound_task_registry()
    if registry is None:
        raise ApiError.dependency_unavailable("Firmware task registration is unavailable")
    owner = str(owner_id or "").strip()
    operation = str(operation_id or "").strip()
    if not owner or not operation:
        return None
    record = registry.get(burn_task_id(operation_id=operation, owner_id=owner), owner_id=owner)
    if record is None or record.kind != KIND:
        return None
    return {
        "operation_id": operation,
        "task_id": record.task_id,
        "status": record.status,
        "phase": record.phase.value,
        "terminal": record.terminal,
        "devices": list(record.payload.get("devices") or []),
        "firmware": str(record.payload.get("firmware") or ""),
        "erase_flash": bool(record.payload.get("erase_flash", False)),
        "error": record.error,
        "result": record.result,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
        "finished_at": record.finished_at,
        "elapsed_seconds": _elapsed_seconds(record.created_at, record.finished_at),
    }


def _elapsed_seconds(created_at: str, finished_at: str | None) -> int | None:
    """Whole seconds since the record was created, or until it finished.

    A running burn had no statement of how long it had already taken, so
    polling callers could only guess whether a 5 GB transfer was progressing
    or wedged. ``None`` means the record has no usable timestamp; a malformed
    stored value must not fail the status read.
    """
    start = try_parse_utc(created_at)
    if start is None:
        return None
    end = try_parse_utc(finished_at) or utc_now()
    return max(0, int((end - start).total_seconds()))
