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

import hashlib
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


__all__ = [
    "TaskIdentity",
    "TaskKindContract",
    "TaskPhase",
    "TaskResourceScope",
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


@dataclass(frozen=True)
class TaskKindContract:
    """Lifecycle of one task kind, declared by the feature that owns it.

    ``transitions`` is the forward table; ``global_targets`` lists statuses any
    non-terminal status may move to (a run can fail or be cancelled from any
    stage) without the table repeating one row per status.
    """

    kind: str
    transitions: Mapping[str, Collection[str]]
    phases: Mapping[str, TaskPhase]
    terminal: frozenset[str]
    resumable: frozenset[str] = frozenset()
    cancellable: frozenset[str] = frozenset()
    progress_field: str | None = None
    global_targets: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if not self.kind:
            raise ValueError("task kind must be named")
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
        if current in self.terminal:
            return False
        return target in self.transitions.get(current, ()) or target in self.global_targets


_CONTRACTS: dict[str, TaskKindContract] = {}


def register_task_kind(contract: TaskKindContract) -> TaskKindContract:
    """Register a feature's contract; re-registering the same kind is a bug."""
    existing = _CONTRACTS.get(contract.kind)
    if existing is not None and existing != contract:
        raise ValueError(f"task kind {contract.kind!r} is already registered with a different contract")
    _CONTRACTS[contract.kind] = contract
    return contract


def task_kind(kind: str) -> TaskKindContract:
    try:
        return _CONTRACTS[kind]
    except KeyError:
        raise KeyError(f"unknown task kind {kind!r}; registered: {sorted(_CONTRACTS)}") from None


def registered_task_kinds() -> tuple[str, ...]:
    return tuple(sorted(_CONTRACTS))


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
    except (TypeError, ValueError):
        return None
    if value != value:  # NaN
        return None
    return max(0, min(100, round(value)))


def advance_progress(current: int | None, target: int | None) -> int | None:
    """Monotonic progress: a late callback must not walk the bar backwards."""
    if target is None:
        return current
    if current is None or target > current:
        return target
    return current


@dataclass(frozen=True)
class TaskIdentity:
    """Who owns a task and which task it belongs to."""

    kind: str
    task_id: str
    owner_id: str = ""
    parent_id: str = ""

    def __post_init__(self) -> None:
        if not str(self.task_id or "").strip():
            raise ValueError(f"{self.kind}: task id is required")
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


def idempotency_key(kind: str, *parts: Any) -> str:
    """Stable key for a task request, so a resend maps onto the same task.

    Parts are stringified and joined with a separator no caller value can
    contain, then hashed: callers persist the digest instead of a raw payload.
    """
    digest = hashlib.sha256()
    digest.update(kind.encode("utf-8"))
    for part in parts:
        digest.update(b"\x1f")
        digest.update(str(part if part is not None else "").strip().encode("utf-8"))
    return digest.hexdigest()


@dataclass
class TaskResourceScope:
    """Collect a task's cleanup steps and run them exactly once.

    Success, failure and cancellation all end a task; every one of them must
    release the same things (temp files, leases, worker claims). Registering the
    steps here means the terminal path cannot skip one, and ``release`` runs all
    of them even when an earlier step fails.
    """

    kind: str
    failures: list[tuple[str, BaseException]] = field(default_factory=list)
    _steps: list[tuple[str, Callable[[], Any]]] = field(default_factory=list)
    _released: bool = False

    def defer(self, description: str, release: Callable[[], Any]) -> None:
        if self._released:
            raise RuntimeError(f"{self.kind}: cannot defer {description!r} after release")
        self._steps.append((description, release))

    @property
    def released(self) -> bool:
        return self._released

    def release(self) -> tuple[tuple[str, BaseException], ...]:
        """Run every cleanup step once; return the ones that failed."""
        if self._released:
            return tuple(self.failures)
        self._released = True
        steps = self._steps
        self._steps = []
        for description, release in reversed(steps):
            try:
                release()
            except Exception as exc:  # one failing step must not leak the rest
                self.failures.append((description, exc))
        return tuple(self.failures)


def iter_contracts() -> Iterable[TaskKindContract]:
    return tuple(_CONTRACTS[kind] for kind in sorted(_CONTRACTS))
