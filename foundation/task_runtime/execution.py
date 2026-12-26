"""Executor-owned task handle shared by request-scoped business work.

The registry remains the state record. This handle holds the private execution
fence, refreshes the lease while the work is in progress, and refuses to write
after the fence is gone or when no task registry is bound.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import uuid
from typing import Any

from foundation.task_runtime.lifecycle import task_kind
from foundation.task_runtime.mirror import bound_task_registry
from foundation.task_runtime.registry import (
    LEASE_TTL,
    TaskExecution,
    TaskRecord,
    TaskRegistryConflictError,
    TaskRegistryError,
)
from foundation.task_runtime.tasks import LeaseLostError, TaskLeaseScope
from foundation.web.error_model import ApiError


logger = logging.getLogger(__name__)


class OwnedExecution:
    """One fenced attempt. The execution token never leaves this object."""

    def __init__(
        self,
        kind: str,
        owner_id: str,
        actor_id: str,
        *,
        task_id: str | None = None,
        key: str | None = None,
        payload: dict[str, Any] | None = None,
        parent_id: str = '',
    ):
        self.kind = kind
        self.owner_id = str(owner_id or '').strip()
        self.actor_id = str(actor_id or '').strip()
        self._requested_task_id = str(task_id or '').strip()
        self.key = key or uuid.uuid4().hex
        self.payload = dict(payload or {})
        self.parent_id = parent_id
        self.task_id = ''
        self.execution: TaskExecution | None = None
        self.status = ''
        self.engaged = False
        self._registry = None
        self._stop_beat = threading.Event()
        self._beat: threading.Thread | None = None
        self._lease_scope: TaskLeaseScope | None = None

    @property
    def generation(self) -> int | None:
        """Current durable execution attempt generation, when open."""
        return self.execution.generation if self.execution is not None else None

    @classmethod
    def attach(
        cls, record: TaskRecord, execution: TaskExecution | None, *, heartbeat: bool = True,
    ) -> OwnedExecution:
        """Continue a reclaimed checkpoint with the new fence."""
        registry = bound_task_registry()
        if registry is None:
            raise ApiError.dependency_unavailable('Task registry is not available')
        if execution is None or record.terminal:
            raise TaskRegistryError('Task execution fence is required to attach')
        handle = cls(
            record.kind,
            record.owner_id,
            record.actor_id,
            task_id=record.task_id,
            key=record.task_id,
            payload=record.payload,
            parent_id=record.parent_id,
        )
        handle.task_id = record.task_id
        handle.execution = execution
        handle.status = record.status
        handle._registry = registry
        handle.engaged = True
        if heartbeat:
            handle._start_beat()
        return handle

    def open(self, *, status: str | None = None, heartbeat: bool = True) -> None:
        """Register a new attempt; work never proceeds without durable authority.

        A process that never bound the registry has no execution authority, so
        opening a handle fails instead of silently running unregistered work.
        Tests inject a registry through ``bind_task_registry``.
        """
        registry = bound_task_registry()
        if registry is None:
            raise ApiError.dependency_unavailable('Task registry is not available')
        contract = task_kind(self.kind)
        if contract.owner_required and (not self.owner_id or not self.actor_id):
            raise ApiError.forbidden('Task execution requires explicit Owner and Actor')
        if not contract.owner_required and (self.owner_id or self.actor_id):
            raise ApiError.forbidden('System task execution must not carry Owner or Actor')
        try:
            record, created = registry.register(
                self.kind,
                task_id=self._requested_task_id or None,
                owner_id=self.owner_id,
                actor_id=self.actor_id,
                parent_id=self.parent_id,
                key=self.key,
                payload=self.payload,
                status=status,
            )
        except TaskRegistryConflictError as exc:
            logger.exception('Conflicting registration for %s task', self.kind)
            raise ApiError.conflict('Task identity conflict') from exc
        except (TaskRegistryError, OSError, sqlite3.Error) as exc:
            logger.exception('Failed to register %s task', self.kind)
            raise ApiError.dependency_unavailable('Task registration failed') from exc
        if not created:
            # The idempotency key already names a task: a second caller cannot
            # inherit that attempt's fence, and retrying cannot change it.
            raise ApiError.conflict('Task identity already exists')
        if record.execution is None:
            raise ApiError.dependency_unavailable('Task execution was not granted')
        self._registry = registry
        self.task_id = record.task_id
        self.execution = record.execution
        self.status = record.status
        self.engaged = True
        if heartbeat:
            self._start_beat()

    def _require_engaged(self) -> None:
        """Advance only under a live fence bound to the active process registry."""
        if (
            self.engaged
            and self._registry is not None
            and self.execution is not None
            and self._registry is bound_task_registry()
        ):
            return
        registry_unbound = self.execution is not None and self._registry is not bound_task_registry()
        self.engaged = False
        self._stop_heartbeat()
        if registry_unbound:
            # The fence exists but this process no longer holds the registry:
            # a different cause from a lost lease, and not retryable in place.
            raise TaskRegistryError('Task registry is no longer bound')
        raise TaskRegistryError('Task execution fence is no longer current')

    def execution_current(self, *, status: str) -> bool:
        """Fail closed on revoked or unavailable durable execution authority."""
        if not self.engaged or self._registry is None or self.execution is None:
            return False
        if self._registry is not bound_task_registry():
            self.engaged = False
            self._stop_heartbeat()
            return False
        try:
            current = self._registry.execution_current(
                self.task_id,
                owner_id=self.owner_id,
                execution=self.execution,
                status=status,
            )
        except (TaskRegistryError, OSError, sqlite3.Error):
            logger.exception('Unable to verify task execution authority for %s', self.task_id)
            current = False
        if not current:
            # A stop request is not permission to perform more work. Preserve
            # the handle for confirmation; only the registry may close it.
            return False
        return self.engaged

    def mark(
        self,
        status: str,
        *,
        progress: int | None = None,
        result: dict[str, Any] | None = None,
        error: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """Advance under the current fence. A lost lease drops the handle."""
        self._require_engaged()
        try:
            record = self._registry.update(
                self.task_id,
                owner_id=self.owner_id,
                execution=self.execution,
                status=status,
                progress=progress,
                result=result,
                error=error,
                detail=detail,
            )
        except (TaskRegistryError, OSError, sqlite3.Error):
            self.engaged = False
            self._stop_heartbeat()
            raise
        self.status = record.status
        if record.terminal:
            self.engaged = False
            self._stop_heartbeat()

    def request_cancel(self) -> None:
        """Ask the registry to enter stopping. This does not claim the work exited."""
        self._require_engaged()
        try:
            record = self._registry.cancel(
                self.task_id,
                owner_id=self.owner_id,
                execution=self.execution,
            )
        except (TaskRegistryError, OSError, sqlite3.Error):
            self.engaged = False
            self._stop_heartbeat()
            logger.exception('Cancellation request was not recorded for %s', self.task_id)
            raise
        self.status = record.status
        if record.terminal:
            self.engaged = False
            self._stop_heartbeat()

    def confirm_stop(self, outcome: str = 'cancelled') -> None:
        """Record the observed exit. Requires the request to already be stopping."""
        self._require_engaged()
        try:
            record = self._registry.confirm_stopped(
                self.task_id,
                owner_id=self.owner_id,
                execution=self.execution,
                outcome=outcome,
            )
        except (TaskRegistryError, OSError, sqlite3.Error):
            self.engaged = False
            self._stop_heartbeat()
            raise
        self.status = record.status
        self.engaged = not record.terminal
        if not self.engaged:
            self._stop_heartbeat()

    def fail(self, reason: str) -> None:
        """Best-effort terminal failure. Never masks the caller's own exception."""
        if not self.engaged:
            return
        try:
            self.mark('failed', error=reason[:300])
        except (ApiError, TaskRegistryError, OSError, sqlite3.Error):
            logger.exception('Failed to record %s failure', self.kind)

    def refresh_lease(self) -> bool:
        """Renew the durable lease once and fail closed on loss or rebinding."""
        if not self.engaged or self._registry is None or self.execution is None:
            return False
        if self._registry is not bound_task_registry():
            self.engaged = False
            self._stop_heartbeat()
            return False
        if self._lease_scope is not None and self._lease_scope.lost:
            self.engaged = False
            return False
        try:
            renewed = self._registry.refresh_lease(
                self.task_id,
                owner_id=self.owner_id,
                execution=self.execution,
            )
        except (TaskRegistryError, OSError, sqlite3.Error):
            logger.exception('Task lease renewal failed for %s', self.task_id)
            renewed = False
        if not renewed:
            self.engaged = False
        return renewed

    async def start_async_heartbeat(self) -> None:
        """Keep long-running async work under the shared ``TaskLeaseScope``."""
        if not self.refresh_lease():
            raise ApiError.dependency_unavailable('Task execution lease is unavailable')
        if self._lease_scope is not None:
            return
        self._lease_scope = TaskLeaseScope(
            self.refresh_lease,
            interval=LEASE_TTL.total_seconds() / 3,
        )
        await self._lease_scope.__aenter__()

    async def stop_async_heartbeat(self) -> None:
        """Stop the async ``TaskLeaseScope`` cleanly and mark loss if observed."""
        scope, self._lease_scope = self._lease_scope, None
        if scope is not None:
            try:
                await scope.__aexit__(None, None, None)
            except LeaseLostError:
                self.engaged = False
                logger.warning('Task %s lost its execution lease', self.task_id)

    def _start_beat(self) -> None:
        if self._beat is not None:
            return
        interval = max(1.0, LEASE_TTL.total_seconds() / 3)

        def beat() -> None:
            while not self._stop_beat.wait(interval):
                if not self.refresh_lease():
                    return

        self._beat = threading.Thread(target=beat, name=f'task-lease-{self.kind}', daemon=True)
        self._beat.start()

    def _stop_heartbeat(self) -> None:
        self._stop_beat.set()
        beat, self._beat = self._beat, None
        if beat is not None and beat is not threading.current_thread():
            beat.join(timeout=1)
