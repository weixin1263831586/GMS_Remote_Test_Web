"""Durable task registry: one owner for task identity, progress and events.

Every business task kind already declares a ``TaskKindContract`` in
``foundation.task_lifecycle`` — its statuses, transitions, terminal set and
progress field. What was still per-feature is the *record*: knowledge imports
kept an in-memory ``dict``, APK analysis a process-local map, and other kinds
their own tables. A task started in one process could not be queried from
another, and a Controller restart left an in-process task indistinguishable
from "never existed".

This registry is the single durable record. It does not replace a business
state machine: the kind's contract stays authoritative for transitions, and a
kind that needs richer per-task data keeps its own table and links by
``task_id``. Callers get four things they previously re-implemented:

* identity + idempotency — ``register()`` with a stable key returns the same
  task instead of a duplicate;
* monotonic progress and an append-only event log, bounded per task;
* cross-process reads (``get()``/``list_tasks()``/``events()``);
* restart reconciliation — ``reconcile_interrupted()`` marks tasks whose owning
  process is gone as failed-and-interrupted instead of leaving them "running"
  forever, and never revives a terminal task.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from foundation.database import connect_readonly, connect_sqlite
from foundation.task_lifecycle import (
    TaskIdentity,
    TaskPhase,
    advance_progress,
    can_cancel,
    common_phase,
    idempotency_key,
    is_terminal,
    normalize_progress,
    task_kind,
    validate_transition,
)
from foundation.timestamps import utc_now


SCHEMA_VERSION = 1
# One task cannot grow its event log without bound; the head is kept so a
# reopened task still shows how it started.
MAX_EVENTS_PER_TASK = 200
_DEFAULT_LIMIT = 100


class TaskRegistryError(RuntimeError):
    """A registry write contradicts the kind's contract or its own state."""


@dataclass(frozen=True)
class TaskRecord:
    task_id: str
    kind: str
    owner_id: str
    actor_id: str
    parent_id: str
    status: str
    phase: TaskPhase
    progress: int | None
    attempt: int
    idempotency_key: str
    payload: dict[str, Any]
    result: dict[str, Any]
    error: str
    created_at: str
    updated_at: str
    finished_at: str | None
    terminal: bool
    resumable: bool
    cancellable: bool

    def as_dict(self) -> dict[str, Any]:
        """JSON-safe view for API responses and progress polling."""
        return {
            "task_id": self.task_id,
            "kind": self.kind,
            "status": self.status,
            "phase": self.phase.value,
            "progress": self.progress,
            "attempt": self.attempt,
            "owner_id": self.owner_id,
            "actor_id": self.actor_id,
            "parent_id": self.parent_id,
            "error": self.error,
            "terminal": self.terminal,
            "resumable": self.resumable,
            "cancellable": self.cancellable,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "finished_at": self.finished_at,
        }


def default_registry_path(data_root: Path | str) -> Path:
    return Path(data_root) / "tasks" / "task_registry.db"


class TaskRegistry:
    """Durable record of every registered task, keyed by the shared contract."""

    def __init__(self, path: Path | str, *, initialize: bool = True):
        self.path = Path(path)
        if initialize:
            self.initialize()

    # ---------------------------------------------------------------- schema
    def initialize(self) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with connect_sqlite(self.path) as conn:
            # Hold the write lock across read-schema-then-ALTER so concurrent
            # Controller/Worker first use cannot race the migration.
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute("PRAGMA user_version").fetchone()[0]
            conn.execute(
                """CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    owner_id TEXT NOT NULL DEFAULT '',
                    actor_id TEXT NOT NULL DEFAULT '',
                    parent_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    progress INTEGER,
                    attempt INTEGER NOT NULL DEFAULT 1,
                    idempotency_key TEXT NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    result_json TEXT NOT NULL DEFAULT '{}',
                    error TEXT NOT NULL DEFAULT '',
                    process_id TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    finished_at TEXT
                )"""
            )
            conn.execute(
                """CREATE UNIQUE INDEX IF NOT EXISTS tasks_idempotency
                   ON tasks(kind, idempotency_key)"""
            )
            conn.execute("CREATE INDEX IF NOT EXISTS tasks_owner ON tasks(owner_id, kind, status)")
            conn.execute(
                """CREATE TABLE IF NOT EXISTS task_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
                    at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    phase TEXT NOT NULL,
                    progress INTEGER,
                    detail_json TEXT NOT NULL DEFAULT '{}'
                )"""
            )
            if current < SCHEMA_VERSION:
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    # ------------------------------------------------------------- lifecycle
    def register(
        self,
        kind: str,
        *,
        task_id: str | None = None,
        owner_id: str = "",
        actor_id: str = "",
        parent_id: str = "",
        request: Any = None,
        key: str | None = None,
        payload: Mapping[str, Any] | None = None,
        status: str | None = None,
    ) -> tuple[TaskRecord, bool]:
        """Create the task or return the existing one for the same request.

        ``key`` is the idempotency scope (defaults to the request payload).
        Returns ``(record, created)``; a resend with the same key never creates a
        second task and never resets the first one's progress.
        """
        contract = task_kind(kind)
        identifier = task_id or uuid.uuid4().hex
        identity = TaskIdentity(kind=kind, task_id=identifier, owner_id=owner_id, parent_id=parent_id)
        stable_key = (
            idempotency_key(kind, *request, owner_id=owner_id) if key is None and request is not None
            else idempotency_key(kind, key, owner_id=owner_id) if key is not None
            else idempotency_key(kind, identifier, owner_id=owner_id)
        )
        initial = status or next(iter(contract.transitions))
        contract.phase(initial)  # unknown status fails here, not on first update
        now = utc_now()
        with connect_sqlite(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT task_id FROM tasks WHERE kind=? AND idempotency_key=?", (kind, stable_key),
            ).fetchone()
            if existing is not None:
                return self._read(conn, existing["task_id"]), False
            conn.execute(
                """INSERT INTO tasks (task_id, kind, owner_id, actor_id, parent_id, status, progress,
                       idempotency_key, payload_json, process_id, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (identity.task_id, kind, identity.owner_id, actor_id, identity.parent_id, initial,
                 normalize_progress(kind, {"progress": payload.get("progress")} if payload else {}),
                 stable_key, json.dumps(dict(payload or {}), ensure_ascii=False, default=str),
                 str(__import__("os").getpid()), now, now),
            )
            self._append_event(conn, identity.task_id, initial, contract, None, {}, now)
            return self._read(conn, identity.task_id), True

    def update(
        self,
        task_id: str,
        *,
        status: str | None = None,
        progress: int | None = None,
        result: Mapping[str, Any] | None = None,
        error: str | None = None,
        detail: Mapping[str, Any] | None = None,
        owner_id: str | None = None,
    ) -> TaskRecord:
        """Apply one transition, validating it against the kind's contract."""
        with connect_sqlite(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                raise TaskRegistryError(f"unknown task {task_id}")
            if owner_id is not None and row["owner_id"] != owner_id:
                raise TaskRegistryError(f"task {task_id} is not owned by this principal")
            kind, current = row["kind"], row["status"]
            target = status or current
            if not validate_transition(kind, current, target):
                raise TaskRegistryError(f"{kind}: {current} -> {target} is not allowed")
            contract = task_kind(kind)
            percent = advance_progress(row["progress"], progress) if contract.progress_field else None
            now = utc_now()
            terminal = is_terminal(kind, target)
            conn.execute(
                """UPDATE tasks SET status=?, progress=?, result_json=?, error=?, updated_at=?,
                       finished_at=? WHERE task_id=?""",
                (target, percent,
                 json.dumps(dict(result), ensure_ascii=False, default=str) if result is not None else row["result_json"],
                 row["error"] if error is None else error, now,
                 now if terminal else None, task_id),
            )
            self._append_event(conn, task_id, target, contract, percent, dict(detail or {}), now)
            return self._read(conn, task_id)

    def cancel(self, task_id: str, *, owner_id: str | None = None) -> TaskRecord:
        with connect_readonly(self.path) as conn:
            row = conn.execute("SELECT kind, status, owner_id FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            raise TaskRegistryError(f"unknown task {task_id}")
        if owner_id is not None and row["owner_id"] != owner_id:
            raise TaskRegistryError(f"task {task_id} is not owned by this principal")
        if not can_cancel(row["kind"], row["status"]):
            raise TaskRegistryError(f"{row['kind']}: {row['status']} cannot be cancelled")
        return self.update(task_id, status="cancelled", detail={"reason": "cancel_requested"})

    # ----------------------------------------------------------------- reads
    def get(self, task_id: str, *, owner_id: str | None = None) -> TaskRecord | None:
        with connect_readonly(self.path) as conn:
            try:
                record = self._read(conn, task_id)
            except TaskRegistryError:
                return None
        if owner_id is not None and record.owner_id != owner_id:
            return None
        return record

    def list_tasks(
        self, *, owner_id: str | None = None, kind: str | None = None,
        statuses: Iterable[str] | None = None, limit: int = _DEFAULT_LIMIT,
    ) -> list[TaskRecord]:
        clauses, parameters = [], []
        if owner_id is not None:
            clauses.append("owner_id=?")
            parameters.append(owner_id)
        if kind is not None:
            clauses.append("kind=?")
            parameters.append(kind)
        if statuses is not None:
            wanted = list(statuses)
            if not wanted:
                return []
            clauses.append(f"status IN ({','.join('?' * len(wanted))})")
            parameters.extend(wanted)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with connect_readonly(self.path) as conn:
            rows = conn.execute(
                f"SELECT task_id FROM tasks {where} ORDER BY created_at DESC LIMIT ?",
                (*parameters, max(1, min(int(limit), 500))),
            ).fetchall()
            return [self._read(conn, row["task_id"]) for row in rows]

    def events(self, task_id: str, *, after: int = 0, limit: int = _DEFAULT_LIMIT) -> list[dict[str, Any]]:
        with connect_readonly(self.path) as conn:
            rows = conn.execute(
                "SELECT * FROM task_events WHERE task_id=? AND seq>? ORDER BY seq LIMIT ?",
                (task_id, max(0, int(after)), max(1, min(int(limit), 500))),
            ).fetchall()
        return [
            {"seq": row["seq"], "at": row["at"], "status": row["status"], "phase": row["phase"],
             "progress": row["progress"], "detail": json.loads(row["detail_json"] or "{}")}
            for row in rows
        ]

    def reconcile_interrupted(self, *, reason: str = "controller_restart") -> list[str]:
        """Fail tasks left non-terminal by an earlier process, never reviving them.

        A resumable kind keeps ``resumable=True`` so a scheduler can re-submit
        it deliberately; the registry itself only records that the previous
        attempt is gone.
        """
        interrupted: list[str] = []
        with connect_sqlite(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute("SELECT task_id, kind, status FROM tasks WHERE finished_at IS NULL").fetchall()
            now = utc_now()
            for row in rows:
                kind, status = row["kind"], row["status"]
                if task_kind(kind).phase(status) in {TaskPhase.SUCCEEDED, TaskPhase.FAILED,
                                                     TaskPhase.CANCELLED, TaskPhase.PARTIAL}:
                    continue
                if not validate_transition(kind, status, "failed"):
                    continue
                conn.execute(
                    "UPDATE tasks SET status='failed', error=?, updated_at=?, finished_at=? WHERE task_id=?",
                    (reason, now, now, row["task_id"]),
                )
                self._append_event(conn, row["task_id"], "failed", task_kind(kind), None,
                                   {"reason": reason, "interrupted": True}, now)
                interrupted.append(row["task_id"])
        return interrupted

    # -------------------------------------------------------------- internals
    def _read(self, conn: sqlite3.Connection, task_id: str) -> TaskRecord:
        row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            raise TaskRegistryError(f"unknown task {task_id}")
        kind, status = row["kind"], row["status"]
        contract = task_kind(kind)
        return TaskRecord(
            task_id=row["task_id"], kind=kind, owner_id=row["owner_id"], actor_id=row["actor_id"],
            parent_id=row["parent_id"], status=status, phase=common_phase(kind, status),
            progress=row["progress"], attempt=row["attempt"], idempotency_key=row["idempotency_key"],
            payload=json.loads(row["payload_json"] or "{}"), result=json.loads(row["result_json"] or "{}"),
            error=row["error"], created_at=row["created_at"], updated_at=row["updated_at"],
            finished_at=row["finished_at"], terminal=status in contract.terminal,
            resumable=status in contract.resumable, cancellable=status in contract.cancellable,
        )

    def _append_event(self, conn, task_id: str, status: str, contract, progress, detail, at: str) -> None:
        conn.execute(
            "INSERT INTO task_events (task_id, at, status, phase, progress, detail_json) VALUES (?,?,?,?,?,?)",
            (task_id, at, status, contract.phase(status).value, progress,
             json.dumps(detail, ensure_ascii=False, default=str)),
        )
        conn.execute(
            """DELETE FROM task_events WHERE task_id=? AND seq <= (
                   SELECT MAX(seq) - ? FROM task_events WHERE task_id=?)""",
            (task_id, MAX_EVENTS_PER_TASK, task_id),
        )


_registries: dict[Path, TaskRegistry] = {}


def task_registry(path: Path | str) -> TaskRegistry:
    """Return the process-wide registry for ``path`` (one connection policy each)."""
    resolved = Path(path).resolve()
    registry = _registries.get(resolved)
    if registry is None:
        registry = TaskRegistry(resolved)
        _registries[resolved] = registry
    return registry
