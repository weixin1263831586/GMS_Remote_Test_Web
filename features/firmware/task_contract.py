"""Lifecycle of one firmware burn, shared by every burn backend.

A burn is the platform's most destructive operation: it reboots boards into
Loader, hands USB ownership between hosts and keeps device locks when a remote
exit cannot be confirmed. Until now that flow owned no task record, so a burn
that died with its HTTP waiter left no durable statement of what was started,
for which account, or whether it ever reached a terminal state — and a restarted
Controller could not tell "no burn" from "burn of unknown outcome".

This module declares the kind's contract and registers the running burn in
``foundation.task_registry``. The flasher keeps everything it already owns (the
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

from foundation.error_model import ApiError
from foundation.task_execution import OwnedExecution
from foundation.task_lifecycle import TaskKindContract, TaskPhase, TaskScope, idempotency_key, register_task_kind
from foundation.task_mirror import bound_task_registry
from foundation.task_registry import TaskRegistryError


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
))


class BurnTask:
    """Firmware-specific contract backed by a single ``OwnedExecution`` handle.

    ``owner_id`` is the resource owner (the device-fencing identity) and
    ``actor_id`` the acting principal. Registration, lease heartbeat, and
    fencing are delegated to ``foundation.task_execution.OwnedExecution``; this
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
    ):
        self.task_id = uuid.uuid4().hex
        self.owner_id = str(owner_id or "").strip()
        self.actor_id = str(actor_id or "").strip()
        self.devices = [str(device) for device in devices]
        self.firmware = str(firmware or "")
        self.firmware_sha256 = str(firmware_sha256 or "")
        self.erase_flash = erase_flash
        self.execution_id = idempotency_key(KIND, self.task_id, owner_id=self.owner_id) if self.owner_id else ""
        self.closed = False
        self.outcome_persisted = False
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

    def close(self, results: Iterable[Mapping[str, Any]], *, succeeded: bool) -> None:
        """Close once, classifying the batch by what actually reached the boards.

        A request that never reached ``flashing`` always closes as ``failed``.
        If persisting the terminal outcome fails, the burn stays open with
        ``outcome_persisted`` ``False``: callers never mistake an unpersisted
        close for durable truth, and the fence that must correct the record is
        still held.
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
        try:
            self._handle.mark(status)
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
