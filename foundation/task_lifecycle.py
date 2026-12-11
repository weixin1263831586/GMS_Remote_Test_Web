"""One lifecycle contract shared by the platform's background task kinds.

Each kind keeps its own state machine (Cluster Jobs, APK analysis, radar scans,
automation runs). This module maps those native statuses onto one vocabulary so
progress, cancellation, restart recovery, terminal handling and resource release
mean the same thing everywhere, without collapsing the domain machines: the
owning feature declares the contract, and foundation looks it up by kind, so
foundation never imports a feature.

A contract is the single source of truth for its kind: the feature's transition
table *is* ``contract.transitions``, so a status cannot exist in the state
machine and be missing from the shared lifecycle view.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import threading
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from concurrent.futures import Future
from dataclasses import dataclass
from enum import Enum
from typing import Any


__all__ = [
    "TaskIdentity",
    "TaskKindContract",
    "TaskPhase",
    "TaskResourceScope",
    "TaskScope",
    "advance_progress",
    "can_cancel",
    "can_resume",
    "common_phase",
    "idempotency_key",
    "is_terminal",
    "iter_contracts",
    "normalize_progress",
    "register_task_kind",
    "registered_task_kinds",
    "task_identity",
    "task_kind",
    "validate_transition",
]


class TaskPhase(str, Enum):
    """Common phase every task kind maps its native statuses onto."""

    QUEUED = "queued"
    RUNNING = "running"
    # Cancellation requested, work still winding down (Cluster Jobs' "stopping").
    STOPPING = "stopping"
    SUCCEEDED = "succeeded"
    # Finished with partial results: not a failure, not a full success.
    PARTIAL = "partial"
    FAILED = "failed"
    CANCELLED = "cancelled"
    # Native status the contract does not classify; surfaced instead of guessed.
    UNKNOWN = "unknown"


class TaskScope(str, Enum):
    """Who a task of one kind belongs to."""

    # One account owns the task: it is addressed and queried by that owner.
    ACCOUNT = "account"
    # The deployment owns the task (scheduled external-source scans); there is
    # no single account it could be attributed to.
    SYSTEM = "system"


@dataclass(frozen=True)
class TaskKindContract:
    """Lifecycle of one task kind, declared by the feature that owns it.

    ``transitions`` is the forward table; ``global_targets`` lists statuses any
    non-terminal status may move to (a run can fail or be cancelled from any
    stage) without the table repeating one row per status.

    ``scope`` states who a task of this kind belongs to, and every contract must
    declare it: an account-scoped task is addressed by ``(owner, actor)`` and its
    idempotency key includes the owner, while a deployment-scoped task (a
    scheduled scan of external sources) has no single account to attribute it
    to. Leaving that undecided is what let some kinds silently register
    owner-less records that only the registering process could interpret.
    """

    kind: str
    scope: TaskScope
    transitions: Mapping[str, Collection[str]]
    phases: Mapping[str, TaskPhase]
    terminal: frozenset[str]
    resumable: frozenset[str] = frozenset()
    cancellable: frozenset[str] = frozenset()
    progress_field: str | None = None
    global_targets: frozenset[str] = frozenset()
    idempotent_updates: bool = False
    startup_recovery: bool = False

    @property
    def owner_required(self) -> bool:
        """Whether a task of this kind must name the account that owns it."""
        return self.scope is TaskScope.ACCOUNT

    def __post_init__(self) -> None:
        if not self.kind:
            raise ValueError("task kind must be named")
        if not isinstance(self.scope, TaskScope):
            raise ValueError(f"{self.kind}: scope must be a TaskScope, got {self.scope!r}")
        statuses = set(self.transitions)
        for targets in self.transitions.values():
            statuses.update(targets)
        statuses |= set(self.global_targets)
        missing = sorted(statuses - set(self.phases))
        if missing:
            raise ValueError(f"{self.kind}: statuses without a common phase: {missing}")
        unknown_terminal = sorted(self.terminal - statuses)
        if unknown_terminal:
            raise ValueError(f"{self.kind}: terminal statuses not in the state machine: {unknown_terminal}")
        # A terminal status that can still move is not terminal; catching this
        # here keeps "finished" and "recoverable" from drifting apart.
        resume_terminal = sorted(name for name in self.terminal if self.transitions.get(name))
        if resume_terminal:
            raise ValueError(f"{self.kind}: terminal statuses with outgoing transitions: {resume_terminal}")
        overlap = sorted(self.terminal & (self.resumable | self.cancellable))
        if overlap:
            raise ValueError(f"{self.kind}: terminal statuses cannot be resumable or cancellable: {overlap}")
        unknown_resume = sorted(self.resumable - statuses)
        if unknown_resume:
            raise ValueError(f"{self.kind}: resumable statuses not in the state machine: {unknown_resume}")
        unknown_cancel = sorted(self.cancellable - statuses)
        if unknown_cancel:
            raise ValueError(f"{self.kind}: cancellable statuses not in the state machine: {unknown_cancel}")

    def phase(self, status: str) -> TaskPhase:
        return self.phases.get(status, TaskPhase.UNKNOWN)

    def allows(self, current: str, target: str) -> bool:
        if current not in self.phases or current in self.terminal:
            return False
        if current == target and self.idempotent_updates:
            return True
        return target in self.transitions.get(current, ()) or target in self.global_targets


_CONTRACTS: dict[str, TaskKindContract] = {}


def register_task_kind(contract: TaskKindContract) -> TaskKindContract:
    """Register a feature's contract; re-registering the same kind is a bug."""
    existing = _CONTRACTS.get(contract.kind)
    if existing is not None and existing != contract:
        raise ValueError(f"task kind {contract.kind!r} is already registered with a different contract")
    _CONTRACTS[contract.kind] = contract
    return contract


def unregister_task_kind(kind: str) -> None:
    """Remove a synthetic test contract from the process registry."""
    _CONTRACTS.pop(kind, None)


def task_kind(kind: str) -> TaskKindContract:
    try:
        return _CONTRACTS[kind]
    except KeyError:
        raise KeyError(f"unknown task kind {kind!r}; registered: {sorted(_CONTRACTS)}") from None


def registered_task_kinds() -> tuple[str, ...]:
    return tuple(sorted(_CONTRACTS))


def startup_recovery_kinds() -> tuple[str, ...]:
    """Kinds whose owner asks bootstrap to close tasks orphaned by a restart.

    Recovery is declared by the contract, not by a list in the composition
    root: a new recoverable kind participates as soon as it registers.
    """
    return tuple(sorted(kind for kind, contract in _CONTRACTS.items() if contract.startup_recovery))


def common_phase(kind: str, status: str) -> TaskPhase:
    return task_kind(kind).phase(status)


def is_terminal(kind: str, status: str) -> bool:
    """True when no further work will be done for this status."""
    return status in task_kind(kind).terminal


def can_resume(kind: str, status: str) -> bool:
    """True when a restarted process may continue the task from this status."""
    return status in task_kind(kind).resumable


def can_cancel(kind: str, status: str) -> bool:
    return status in task_kind(kind).cancellable


def validate_transition(kind: str, current: str, target: str) -> bool:
    """Return whether the kind's own state machine allows the transition."""
    return task_kind(kind).allows(current, target)


def normalize_progress(kind: str, record: Mapping[str, Any]) -> int | None:
    """Read a task's percent progress from its native record, or None if untyped.

    The contract names the field; a kind without one (radar scans report page
    counts, Cluster Jobs report attempt logs) returns None instead of inventing
    a number the UI would render as a bar.
    """
    field_name = task_kind(kind).progress_field
    if not field_name:
        return None
    raw = record.get(field_name)
    if raw is None:
        return 0
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(value):
        return None
    return max(0, min(100, round(value)))


def advance_progress(current: int | None, target: int | None) -> int | None:
    """Monotonic progress: a late callback must not walk the bar backwards."""
    highest = max((value for value in (current, target) if value is not None), default=None)
    return None if highest is None else max(0, min(100, highest))


@dataclass(frozen=True)
class TaskIdentity:
    """Who owns a task and which task it belongs to."""

    kind: str
    task_id: str
    owner_id: str = ""
    parent_id: str = ""

    def __post_init__(self) -> None:
        contract = task_kind(self.kind)
        if not str(self.task_id or "").strip():
            raise ValueError(f"{self.kind}: task id is required")
        if contract.owner_required and not self.owner_id.strip():
            raise ValueError(f"{self.kind}: owner id is required")
        if self.parent_id and self.parent_id == self.task_id:
            raise ValueError(f"{self.kind}: a task cannot be its own parent")


def task_identity(
    kind: str, record: Mapping[str, Any], *,
    id_field: str = "task_id", owner_field: str = "owner_id", parent_field: str = "parent_id",
) -> TaskIdentity:
    """Normalize a native record's identity fields, rejecting an empty id."""
    parent = str(record.get(parent_field) or "").strip() if parent_field else ""
    return TaskIdentity(
        kind=kind,
        task_id=str(record.get(id_field) or "").strip(),
        owner_id=str(record.get(owner_field) or "").strip() if owner_field else "",
        parent_id=parent,
    )


def idempotency_key(kind: str, *parts: Any, owner_id: str = "") -> str:
    """Stable key for a task request, so a resend maps onto the same task.

    Structured JSON preserves field boundaries and distinguishes null, numbers,
    and strings. Account-scoped task kinds require the owner in the hash.
    """
    contract = task_kind(kind)
    owner_id = owner_id.strip()
    if contract.owner_required and not owner_id:
        raise ValueError(f"{kind}: owner id is required")
    payload = json.dumps([kind, owner_id, parts], sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class TaskResourceScope:
    """Release task resources once in reverse registration order."""

    def __init__(self, kind: str):
        self.kind = kind
        self._lock = threading.Lock()
        self._steps: list[tuple[str, Callable[[], Any], bool]] = []
        self._started = False
        self._release_thread: int | None = None
        self._has_async = False
        self._done: Future[tuple[tuple[str, BaseException], ...]] = Future()
        self._cleanup_task: asyncio.Task | None = None

    def defer(self, description: str, release: Callable[[], None]) -> None:
        with self._lock:
            self._defer(description, release, is_async=False)

    def defer_async(self, description: str, release: Callable[[], Awaitable[None]]) -> None:
        with self._lock:
            self._defer(description, release, is_async=True)
            self._has_async = True

    def _defer(self, description: str, release: Callable[[], Any], *, is_async: bool) -> None:
        if self._started:
            raise RuntimeError(f"{self.kind}: cannot defer {description!r} after release")
        self._steps.append((description, release, is_async))

    @property
    def released(self) -> bool:
        return self._done.done()

    def release(self) -> tuple[tuple[str, BaseException], ...]:
        """Run synchronous cleanup, or wait for another thread's synchronous cleanup."""
        with self._lock:
            if (self._has_async or self._cleanup_task is not None) and not self._done.done():
                raise RuntimeError(f"{self.kind}: asynchronous cleanup requires release_async()")
            if self._release_thread == threading.get_ident() and not self._done.done():
                raise RuntimeError(f"{self.kind}: cleanup cannot release its own scope")
            own_cleanup = not self._started
            self._started = True
            if own_cleanup:
                self._release_thread = threading.get_ident()
        if own_cleanup:
            failures = []
            for description, release, _ in reversed(self._steps):
                try:
                    release()
                except BaseException as exc:
                    failures.append((description, exc))
            self._steps.clear()
            self._done.set_result(tuple(failures))
        return self._done.result()

    async def release_async(self) -> tuple[tuple[str, BaseException], ...]:
        """Release on the calling event loop; cancelling a waiter leaves cleanup running."""
        with self._lock:
            if asyncio.current_task() is self._cleanup_task:
                raise RuntimeError(f"{self.kind}: cleanup cannot release its own scope")
            if not self._started:
                self._started = True
                self._cleanup_task = asyncio.create_task(self._release_async_steps())
        return await asyncio.shield(asyncio.wrap_future(self._done))

    async def _release_async_steps(self) -> None:
        failures = []
        for description, release, is_async in reversed(self._steps):
            try:
                if is_async:
                    await release()
                else:
                    release()
            except BaseException as exc:
                failures.append((description, exc))
        self._steps.clear()
        self._done.set_result(tuple(failures))
        self._cleanup_task = None


def iter_contracts() -> Iterable[TaskKindContract]:
    return tuple(_CONTRACTS[kind] for kind in sorted(_CONTRACTS))
