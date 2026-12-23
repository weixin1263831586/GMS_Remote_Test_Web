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
* restart reconciliation — ``reconcile_interrupted()`` marks a task failed
  only when its executing process is gone or its process-start fence no
  longer matches. A live owner is left running. A resumable status stays
  open so the same actor can reclaim a new execution generation. A terminal
  task is never revived.
* cancellation — ``cancel()`` records the request. Kinds with a ``stopping``
  status stay open until ``confirm_stopped()`` observes that the work exited.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import timedelta
from pathlib import Path
from typing import Any

from foundation.database import connect_readonly, connect_sqlite
from foundation.processes import process_is_alive, process_start_token
from foundation.sqlite_store import ensure_columns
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


SCHEMA_VERSION = 3
# Writes from the owning executor extend this lease. Reconciliation does not
# treat expiry alone as permission to fail a process that is still alive.
LEASE_TTL = timedelta(seconds=120)
_EXECUTOR_ID = uuid.uuid4().hex
_OWNERSHIP_COLUMNS = (
    ('executor_id', "TEXT NOT NULL DEFAULT ''"),
    ('fence_token', "TEXT NOT NULL DEFAULT ''"),
    ('process_start', "TEXT NOT NULL DEFAULT ''"),
    ('lease_expires_at', "TEXT NOT NULL DEFAULT ''"),
    ('projection_only', 'INTEGER NOT NULL DEFAULT 0'),
)
# One task cannot grow its event log without bound; the head is kept so a
# reopened task still shows how it started.
MAX_EVENTS_PER_TASK = 200
_DEFAULT_LIMIT = 100


class TaskRegistryError(RuntimeError):
    """A registry write contradicts the kind's contract or its own state."""


class TaskRegistryConflictError(TaskRegistryError):
    """A committed receipt contradicts immutable identity or state.

    ``reason`` is a stable machine-readable code. The journal persists it as the
    receipt's conflict reason, and operators reconcile against it, so it must not
    change when the human-facing message is reworded.
    """

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


class TaskCapacityError(TaskRegistryError):
    """The transactional open-task quota has been reached."""


@dataclass(frozen=True)
class TaskExecution:
    """Private capability issued only to the creator of this task attempt."""

    task_id: str
    generation: int
    token: str = field(repr=False)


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
    execution: TaskExecution | None = field(default=None, repr=False, compare=False)

    def as_dict(self) -> dict[str, Any]:
        """JSON-safe view for API responses and progress polling."""
        return {
            'task_id': self.task_id,
            'kind': self.kind,
            'status': self.status,
            'phase': self.phase.value,
            'progress': self.progress,
            'attempt': self.attempt,
            'owner_id': self.owner_id,
            'actor_id': self.actor_id,
            'parent_id': self.parent_id,
            'error': self.error,
            **({'error_info': self.result['error_info']}
               if self.phase == TaskPhase.FAILED and isinstance(self.result.get('error_info'), dict)
               else {}),
            'terminal': self.terminal,
            'resumable': self.resumable,
            'cancellable': self.cancellable,
            'created_at': self.created_at,
            'updated_at': self.updated_at,
            'finished_at': self.finished_at,
        }


def default_registry_path(data_root: Path | str) -> Path:
    return Path(data_root) / 'tasks' / 'task_registry.db'


_SELF_PID: int | None = None
_SELF_PROCESS_START: str = ''
_INITIALIZED_SCHEMAS_LOCK = threading.Lock()
_INITIALIZED_SCHEMAS: dict[tuple[int, str, int, int], None] = {}
_MAX_INITIALIZED_SCHEMAS = 64


def _process_start(pid: int) -> str:
    """Linux starttime token. A reused pid has a different value."""
    global _SELF_PID, _SELF_PROCESS_START
    current_pid = os.getpid()
    if pid == current_pid:
        if current_pid == _SELF_PID and _SELF_PROCESS_START:
            return _SELF_PROCESS_START
        token = process_start_token(pid)
        if token:
            _SELF_PID = current_pid
            _SELF_PROCESS_START = token
        return token
    return process_start_token(pid)


def _pid_exists(pid: int) -> bool:
    return process_is_alive(pid)


def _owner_is_live(process_id: str, process_start: str, lease_expires_at: str, now: str) -> bool:
    """True when the recorded executor still has the task.

    A dead pid is not an owner, even if its lease has not expired. A pid that
    is alive keeps the task when its start-time fence still matches. Without
    a start token, a different process keeps the task only while the lease
    the owner last refreshed is still current.
    """
    try:
        pid = int(process_id)
    except (TypeError, ValueError):
        return False
    if not _pid_exists(pid):
        return False
    current = _process_start(pid)
    if process_start and current:
        return process_start == current
    if pid == os.getpid():
        return True
    return bool(lease_expires_at) and lease_expires_at > now


def _owns_execution(row, execution: TaskExecution | None) -> bool:
    """Require the current task generation, private fence and process identity."""
    pid = os.getpid()
    return (
        execution is not None
        and not row['projection_only']
        and execution.task_id == row['task_id']
        and execution.generation == row['attempt']
        and bool(execution.token)
        and row['fence_token'] == execution.token
        and row['executor_id'] == _EXECUTOR_ID
        and row['process_id'] == str(pid)
        and row['process_start'] == _process_start(pid)
    )


def _lease_deadline(now) -> str:
    return (now + LEASE_TTL).isoformat()


class TaskRegistry:
    """Durable record of every registered task, keyed by the shared contract."""

    def __init__(self, path: Path | str, *, initialize: bool = True):
        self.path = Path(path)
        if initialize:
            self.initialize()

    # ---------------------------------------------------------------- schema
    def _schema_cache_key(self) -> tuple[int, str, int, int] | None:
        try:
            st = self.path.stat()
        except OSError:
            return None
        if st.st_size == 0:
            return None
        return (os.getpid(), str(self.path.resolve()), st.st_dev, st.st_ino)

    def initialize(self) -> None:
        cache_key = self._schema_cache_key()
        if cache_key is not None:
            with _INITIALIZED_SCHEMAS_LOCK:
                if cache_key in _INITIALIZED_SCHEMAS:
                    return
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with connect_sqlite(self.path) as conn:
            # Hold the write lock across read-schema-then-ALTER so concurrent
            # Controller/Worker first use cannot race the migration.
            conn.execute('BEGIN IMMEDIATE')
            current = conn.execute('PRAGMA user_version').fetchone()[0]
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
                    executor_id TEXT NOT NULL DEFAULT '',
                    fence_token TEXT NOT NULL DEFAULT '',
                    process_start TEXT NOT NULL DEFAULT '',
                    lease_expires_at TEXT NOT NULL DEFAULT '',
                    projection_only INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    finished_at TEXT
                )"""
            )
            conn.execute(
                """CREATE UNIQUE INDEX IF NOT EXISTS tasks_idempotency
                   ON tasks(kind, idempotency_key)"""
            )
            conn.execute('CREATE INDEX IF NOT EXISTS tasks_owner ON tasks(owner_id, kind, status)')
            conn.execute(
                'CREATE INDEX IF NOT EXISTS tasks_kind_status_created '
                'ON tasks(kind, status, created_at DESC)'
            )
            conn.execute('CREATE INDEX IF NOT EXISTS tasks_created ON tasks(created_at DESC)')
            conn.execute(
                'CREATE INDEX IF NOT EXISTS tasks_open '
                'ON tasks(kind, status) WHERE finished_at IS NULL'
            )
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
            conn.execute(
                'CREATE INDEX IF NOT EXISTS task_events_task_seq '
                'ON task_events(task_id, seq)'
            )
            ensure_columns(conn, 'tasks', dict(_OWNERSHIP_COLUMNS))
            if current < SCHEMA_VERSION:
                conn.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
        new_key = self._schema_cache_key()
        if new_key is not None:
            with _INITIALIZED_SCHEMAS_LOCK:
                if len(_INITIALIZED_SCHEMAS) >= _MAX_INITIALIZED_SCHEMAS:
                    _INITIALIZED_SCHEMAS.pop(next(iter(_INITIALIZED_SCHEMAS)))
                _INITIALIZED_SCHEMAS[new_key] = None

    # ------------------------------------------------------------- lifecycle
    def register(
        self,
        kind: str,
        *,
        task_id: str | None = None,
        owner_id: str = '',
        actor_id: str = '',
        parent_id: str = '',
        request: Any = None,
        key: str | None = None,
        payload: Mapping[str, Any] | None = None,
        status: str | None = None,
        max_open: int | None = None,
        projection_only: bool = False,
    ) -> tuple[TaskRecord, bool]:
        """Create the task or return the existing one for the same request.

        ``key`` is the idempotency scope (defaults to the request payload).
        Returns ``(record, created)``; a resend with the same key never creates a
        second task and never resets the first one's progress.
        A projection-only registration represents a domain-owned task and
        never grants an execution lease to the process delivering receipts.
        """
        if max_open is not None and max_open < 1:
            raise ValueError('max_open must be positive')
        contract = task_kind(kind)
        identifier = task_id or uuid.uuid4().hex
        actor_id = str(actor_id or '').strip()
        if contract.owner_required and (not str(owner_id or '').strip() or not actor_id):
            # Account tasks are addressed by (owner, actor). Neither may be
            # derived from the other: the audit trail must say who acted.
            raise TaskRegistryError(f'{kind}: account task requires explicit Owner and Actor')
        if not contract.owner_required and (str(owner_id or '').strip() or actor_id):
            raise TaskRegistryError(f'{kind}: system task must not carry Owner or Actor')
        identity = TaskIdentity(kind=kind, task_id=identifier, owner_id=owner_id, parent_id=parent_id)
        stable_key = (
            idempotency_key(kind, *request, owner_id=owner_id)
            if key is None and request is not None
            else idempotency_key(kind, key, owner_id=owner_id)
            if key is not None
            else idempotency_key(kind, identifier, owner_id=owner_id)
        )
        initial = status or next(iter(contract.transitions))
        if initial not in contract.phases or initial in contract.terminal:
            raise TaskRegistryError(f'{kind}: invalid initial task status {initial}')
        now = utc_now()
        initial_progress = normalize_progress(kind, payload or {})
        execution = None if projection_only else TaskExecution(identity.task_id, 1, uuid.uuid4().hex)
        with connect_sqlite(self.path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            existing = conn.execute(
                'SELECT task_id FROM tasks WHERE kind=? AND idempotency_key=?',
                (kind, stable_key),
            ).fetchone()
            if existing is not None:
                record = self._read(conn, existing['task_id'])
                # A normalized idempotency key is not an authorization check.
                if record.owner_id != identity.owner_id:
                    raise TaskRegistryConflictError('task idempotency key belongs to a different principal', reason='owner conflict')
                if record.actor_id != actor_id:
                    raise TaskRegistryConflictError('task idempotency key belongs to a different actor', reason='actor conflict')
                mode = conn.execute('SELECT projection_only FROM tasks WHERE task_id=?', (record.task_id,)).fetchone()[
                    0
                ]
                if bool(mode) != projection_only:
                    raise TaskRegistryConflictError('task idempotency key belongs to a different execution mode', reason='execution mode conflict')
                return record, False
            if max_open is not None:
                open_count = conn.execute(
                    'SELECT COUNT(*) FROM tasks WHERE kind=? AND finished_at IS NULL',
                    (kind,),
                ).fetchone()[0]
                if open_count >= max_open:
                    raise TaskCapacityError(f'{kind}: open task quota reached')
            if conn.execute('SELECT 1 FROM tasks WHERE task_id=?', (identity.task_id,)).fetchone():
                raise TaskRegistryConflictError('task identity already registered', reason='identity conflict')
            conn.execute(
                """INSERT INTO tasks (task_id, kind, owner_id, actor_id, parent_id, status, progress,
                       idempotency_key, payload_json, process_id, executor_id, fence_token,
                       process_start, lease_expires_at, projection_only, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    identity.task_id,
                    kind,
                    identity.owner_id,
                    actor_id,
                    identity.parent_id,
                    initial,
                    initial_progress,
                    stable_key,
                    json.dumps(dict(payload or {}), ensure_ascii=False, default=str),
                    '' if projection_only else str(os.getpid()),
                    '' if projection_only else _EXECUTOR_ID,
                    execution.token if execution else '',
                    '' if projection_only else _process_start(os.getpid()),
                    '' if projection_only else _lease_deadline(now),
                    int(projection_only),
                    now,
                    now,
                ),
            )
            self._append_event(conn, identity.task_id, initial, contract, initial_progress, {}, now)
            return replace(self._read(conn, identity.task_id), execution=execution), True

    def update(
        self,
        task_id: str,
        *,
        status: str | None = None,
        progress: int | None = None,
        result: Mapping[str, Any] | None = None,
        error: str | None = None,
        detail: Mapping[str, Any] | None = None,
        owner_id: str,
        execution: TaskExecution | None,
    ) -> TaskRecord:
        """Apply an executor-owned transition, validating identity and the kind contract."""
        with connect_sqlite(self.path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            return self._update_locked(
                conn,
                task_id,
                owner_id=owner_id,
                status=status,
                progress=progress,
                result=result,
                error=error,
                detail=detail,
                execution=execution,
            )

    def project_committed_state(
        self,
        task_id: str,
        *,
        owner_id: str,
        status: str | None = None,
        progress: int | None = None,
    ) -> TaskRecord:
        """Deliver an already committed domain event, not authorize execution.

        Only the shared mirror/outbox delivery boundary calls this method.
        A replay after Controller restart need not own the original process
        fence, but it must still match the owner and state-machine contract.
        """
        with connect_sqlite(self.path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            return self._update_locked(
                conn,
                task_id,
                owner_id=owner_id,
                status=status,
                progress=progress,
                committed_projection=True,
            )

    def _update_locked(
        self,
        conn,
        task_id: str,
        *,
        owner_id: str,
        status=None,
        progress=None,
        result=None,
        error=None,
        detail=None,
        cancel_requested=False,
        committed_projection=False,
        execution=None,
        recovered_commit=False,
    ) -> TaskRecord:
        row = conn.execute('SELECT * FROM tasks WHERE task_id=?', (task_id,)).fetchone()
        if row is None:
            raise TaskRegistryError(f'unknown task {task_id}')
        if row['owner_id'] != owner_id:
            raise TaskRegistryConflictError(f'task {task_id} is not owned by this principal', reason='owner conflict')
        kind, current = row['kind'], row['status']
        if row['projection_only'] and not committed_projection:
            raise TaskRegistryError(f'task {task_id} is domain-owned; use the business lifecycle')
        if committed_projection and not row['projection_only']:
            raise TaskRegistryConflictError(f'task {task_id} is executor-owned; committed projection is forbidden', reason='execution mode conflict')
        if cancel_requested and not can_cancel(kind, current):
            raise TaskRegistryError(f'{kind}: {current} cannot be cancelled')
        executor_write = not (cancel_requested or committed_projection or recovered_commit)
        if executor_write and not _owns_execution(row, execution):
            raise TaskRegistryError(f'task {task_id} execution fence no longer belongs to this attempt')
        target = status or current
        if is_terminal(kind, current):
            if (
                target != current
                or (progress is not None and progress != row['progress'])
                or (result is not None and dict(result) != json.loads(row['result_json'] or '{}'))
                or (error is not None and error != row['error'])
            ):
                raise TaskRegistryConflictError(f'{kind}: terminal task {task_id} is immutable', reason='terminal status conflict')
            return self._read(conn, task_id)
        now = utc_now()
        if executor_write and row['lease_expires_at'] <= now.isoformat():
            raise TaskRegistryError(f'task {task_id} execution lease expired')
        contract = task_kind(kind)
        percent = advance_progress(row['progress'], progress) if contract.progress_field else None
        # A committed progress receipt is not a domain state transition.
        # Strict state machines still need to deliver progress in the same state.
        if committed_projection and target == current:
            if percent == row['progress']:
                return self._read(conn, task_id)
        elif not validate_transition(kind, current, target):
            raise TaskRegistryConflictError(f'{kind}: {current} -> {target} is not allowed', reason='transition conflict')
        terminal = is_terminal(kind, target)
        # Committed domain receipts and cancellation requests are not executor
        # heartbeats, even when delivered inside the registering process.
        refreshed_lease = _lease_deadline(now) if executor_write else None
        conn.execute(
            """UPDATE tasks SET status=?, progress=?, result_json=?, error=?, updated_at=?,
                   finished_at=?, lease_expires_at=COALESCE(?, lease_expires_at) WHERE task_id=?""",
            (
                target,
                percent,
                json.dumps(dict(result), ensure_ascii=False, default=str) if result is not None else row['result_json'],
                row['error'] if error is None else error,
                now,
                now if terminal else None,
                refreshed_lease,
                task_id,
            ),
        )
        self._append_event(conn, task_id, target, contract, percent, dict(detail or {}), now)
        return self._read(conn, task_id)

    def cancel(
        self,
        task_id: str,
        *,
        owner_id: str,
        execution: TaskExecution | None = None,
    ) -> TaskRecord:
        """Record a cancellation request.

        A kind that has ``stopping`` stays open in that status until the
        executor confirms the work has left its critical section. Repeating
        the request does not turn ``stopping`` into ``cancelled``. A kind
        without ``stopping`` still closes on its cancelled edge. Executor callers
        must supply their fence; account-level cancellation is independent of it.
        """
        with connect_sqlite(self.path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute(
                'SELECT * FROM tasks WHERE task_id=?',
                (task_id,),
            ).fetchone()
            if row is None:
                raise TaskRegistryError(f'unknown task {task_id}')
            if row['owner_id'] != owner_id:
                raise TaskRegistryConflictError(f'task {task_id} is not owned by this principal', reason='owner conflict')
            if execution is not None and (
                not _owns_execution(row, execution)
                or row['lease_expires_at'] <= utc_now().isoformat()
                or row['finished_at'] is not None
            ):
                raise TaskRegistryError(f'task {task_id} execution fence or lease is no longer current')
            kind, current = row['kind'], row['status']
            contract = task_kind(kind)
            if current == 'stopping' or contract.phase(current) is TaskPhase.STOPPING:
                return self._read(conn, task_id)
            if 'stopping' in contract.phases and validate_transition(kind, current, 'stopping'):
                target = 'stopping'
            elif contract.phase(current) is TaskPhase.QUEUED:
                target = 'cancelled'
            else:
                raise TaskRegistryError(
                    f'task {task_id} ({kind}:{current}) must declare a stopping transition before cancellation'
                )
            return self._update_locked(
                conn,
                task_id,
                owner_id=owner_id,
                status=target,
                detail={'reason': 'cancel_requested'},
                cancel_requested=True,
            )

    def confirm_stopped(
        self,
        task_id: str,
        *,
        owner_id: str,
        execution: TaskExecution | None,
        outcome: str = 'cancelled',
    ) -> TaskRecord:
        """Record that this execution has observed the work stop.

        ``cancelled`` means the work was aborted. ``completed`` means a
        requested stop ended a session cleanly, such as an operator stopping
        log capture after the reader thread exited. The task must already be
        ``stopping`` and the caller must hold the current execution fence.
        """
        if outcome not in {'cancelled', 'completed'}:
            raise TaskRegistryError('stop confirmation must be cancelled or completed')
        with connect_sqlite(self.path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute(
                'SELECT status, owner_id FROM tasks WHERE task_id=?',
                (task_id,),
            ).fetchone()
            if row is None:
                raise TaskRegistryError(f'unknown task {task_id}')
            if row['owner_id'] != owner_id:
                raise TaskRegistryConflictError(f'task {task_id} is not owned by this principal', reason='owner conflict')
            if row['status'] != 'stopping':
                raise TaskRegistryError('stop confirmation requires a pending stop request')
            return self._update_locked(
                conn,
                task_id,
                owner_id=owner_id,
                execution=execution,
                status=outcome,
                detail={'reason': 'stop_confirmed', 'outcome': outcome},
            )

    # ----------------------------------------------------------------- reads
    def get(self, task_id: str, *, owner_id: str) -> TaskRecord | None:
        with connect_readonly(self.path) as conn:
            try:
                record = self._read(conn, task_id)
            except TaskRegistryError:
                return None
        if record.owner_id != owner_id:
            return None
        return record

    def list_tasks(
        self,
        *,
        owner_id: str,
        kind: str | None = None,
        statuses: Iterable[str] | None = None,
        limit: int = _DEFAULT_LIMIT,
    ) -> list[TaskRecord]:
        clauses, parameters = ['owner_id=?'], [owner_id]
        if kind is not None:
            clauses.append('kind=?')
            parameters.append(kind)
        if statuses is not None:
            wanted = list(statuses)
            if not wanted:
                return []
            clauses.append(f'status IN ({",".join("?" * len(wanted))})')
            parameters.extend(wanted)
        where = f'WHERE {" AND ".join(clauses)}' if clauses else ''
        with connect_readonly(self.path) as conn:
            rows = conn.execute(
                f'SELECT task_id FROM tasks {where} ORDER BY created_at DESC LIMIT ?',
                (*parameters, max(1, min(int(limit), 500))),
            ).fetchall()
            return [self._read(conn, row['task_id']) for row in rows]

    def count_open(self, kind: str) -> int:
        """Non-terminal tasks of one kind, across owners and processes."""
        with connect_readonly(self.path) as conn:
            row = conn.execute(
                'SELECT COUNT(*) AS n FROM tasks WHERE kind=? AND finished_at IS NULL',
                (kind,),
            ).fetchone()
        return int(row['n'])

    def events(
        self, task_id: str, *, owner_id: str, after: int = 0, limit: int = _DEFAULT_LIMIT
    ) -> list[dict[str, Any]]:
        """Read events only inside the explicitly supplied owner scope."""
        with connect_readonly(self.path) as conn:
            rows = conn.execute(
                'SELECT e.* FROM task_events e JOIN tasks t ON t.task_id=e.task_id '
                'WHERE e.task_id=? AND t.owner_id=? AND e.seq>? ORDER BY e.seq LIMIT ?',
                (task_id, owner_id, max(0, int(after)), max(1, min(int(limit), 500))),
            ).fetchall()
        return [
            {
                'seq': row['seq'],
                'at': row['at'],
                'status': row['status'],
                'phase': row['phase'],
                'progress': row['progress'],
                'detail': json.loads(row['detail_json'] or '{}'),
            }
            for row in rows
        ]

    def reconcile_interrupted(self, *, reason: str = 'controller_restart', kind: str | None = None) -> list[str]:
        """Fail tasks whose executor is gone, never reviving a terminal task.

        A task whose process is still alive and whose start-time fence still
        matches is left untouched, including when another process calls this
        entry by mistake. A dead pid is closed even if its lease has not
        expired. A resumable kind keeps ``resumable=True`` so a scheduler can
        re-submit it deliberately; the registry itself only records that the
        previous attempt is gone. Domain-owned projections have no executor
        in this registry and are reconciled by their own business lifecycle.
        """
        interrupted: list[str] = []
        with connect_sqlite(self.path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            query = (
                'SELECT task_id, kind, status, progress, process_id, process_start, lease_expires_at '
                'FROM tasks WHERE finished_at IS NULL AND projection_only=0'
            )
            rows = conn.execute(query + (' AND kind=?' if kind else ''), (kind,) if kind else ()).fetchall()
            now = utc_now()
            for row in rows:
                if _owner_is_live(row['process_id'], row['process_start'], row['lease_expires_at'], now.isoformat()):
                    continue
                kind, status = row['kind'], row['status']
                if task_kind(kind).phase(status) in {
                    TaskPhase.SUCCEEDED,
                    TaskPhase.FAILED,
                    TaskPhase.CANCELLED,
                    TaskPhase.PARTIAL,
                }:
                    continue
                # The previous attempt is gone, but a declared checkpoint can
                # still be reclaimed. Failing it here would discard that point.
                if status in task_kind(kind).resumable:
                    continue
                if not validate_transition(kind, status, 'failed'):
                    continue
                conn.execute(
                    "UPDATE tasks SET status='failed', error=?, updated_at=?, finished_at=? WHERE task_id=?",
                    (reason, now, now, row['task_id']),
                )
                self._append_event(
                    conn,
                    row['task_id'],
                    'failed',
                    task_kind(kind),
                    row['progress'],
                    {'reason': reason, 'interrupted': True},
                    now,
                )
                interrupted.append(row['task_id'])
        return interrupted

    def reconcile_committed_execution(
        self,
        task_id: str,
        *,
        kind: str,
        owner_id: str,
        actor_id: str,
        generation: int,
        source_status: str,
        checkpoint_status: str,
        terminal_status: str,
        result: Mapping[str, Any],
        checkpoint_progress: int,
        terminal_progress: int,
    ) -> bool:
        """Reconcile a verified domain commit after its executor has died.

        The caller reads immutable evidence committed by the domain transaction.
        This does not issue an execution capability or authorize new side effects.
        Both transitions commit together, so a failed recovery can be retried.
        """
        contract = task_kind(kind)
        if (
            contract.phase(checkpoint_status) is not TaskPhase.RUNNING
            or terminal_status not in contract.terminal
            or contract.phase(terminal_status) not in {TaskPhase.SUCCEEDED, TaskPhase.PARTIAL}
            or not validate_transition(kind, source_status, checkpoint_status)
            or not validate_transition(kind, checkpoint_status, terminal_status)
        ):
            raise TaskRegistryError('Invalid committed execution recovery contract')
        with connect_sqlite(self.path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT * FROM tasks WHERE task_id=?', (task_id,)).fetchone()
            if (
                row is None
                or row['kind'] != kind
                or row['owner_id'] != owner_id
                or row['actor_id'] != actor_id
                or row['attempt'] != generation
                or row['projection_only']
                or row['finished_at'] is not None
                or row['status'] not in {source_status, checkpoint_status}
            ):
                return False
            if _owner_is_live(
                row['process_id'],
                row['process_start'],
                row['lease_expires_at'],
                utc_now().isoformat(),
            ):
                return False
            detail = {'reason': 'committed_domain_receipt', 'generation': generation}
            if row['status'] == source_status:
                self._update_locked(
                    conn,
                    task_id,
                    owner_id=owner_id,
                    status=checkpoint_status,
                    progress=checkpoint_progress,
                    result=result,
                    detail=detail,
                    recovered_commit=True,
                )
            elif json.loads(row['result_json'] or '{}') != dict(result):
                return False
            self._update_locked(
                conn,
                task_id,
                owner_id=owner_id,
                status=terminal_status,
                progress=terminal_progress,
                result=result,
                detail=detail,
                recovered_commit=True,
            )
            return True

    def execution_current(
        self,
        task_id: str,
        *,
        owner_id: str,
        execution: TaskExecution | None,
        status: str,
    ) -> bool:
        """Check durable execution authority before a side effect, without renewing it."""
        with connect_readonly(self.path) as conn:
            row = conn.execute('SELECT * FROM tasks WHERE task_id=?', (task_id,)).fetchone()
            return bool(
                row is not None
                and row['owner_id'] == owner_id
                and _owns_execution(row, execution)
                and row['finished_at'] is None
                and row['status'] == status
                and task_kind(row['kind']).phase(status) is TaskPhase.RUNNING
                and row['lease_expires_at'] > utc_now().isoformat()
            )

    def refresh_lease(self, task_id: str, *, owner_id: str, execution: TaskExecution | None) -> bool:
        """Renew a still-live executor lease; an expired lease cannot be revived."""
        with connect_sqlite(self.path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            now = utc_now()
            row = conn.execute('SELECT * FROM tasks WHERE task_id=?', (task_id,)).fetchone()
            if (
                row is None
                or row['owner_id'] != owner_id
                or not _owns_execution(row, execution)
                or row['finished_at'] is not None
                or row['lease_expires_at'] <= now.isoformat()
            ):
                return False
            conn.execute(
                'UPDATE tasks SET lease_expires_at=?, updated_at=? WHERE task_id=?',
                (_lease_deadline(now), now, task_id),
            )
            return True

    def reclaim_execution(self, task_id: str, *, owner_id: str, actor_id: str) -> TaskRecord:
        """Issue a new execution generation for a dead, resumable attempt.

        The previous fence stops being valid. The status and stored checkpoint
        stay as they were. A live executor, a different actor, or a status the
        contract does not mark resumable is rejected.
        """
        actor = str(actor_id or '').strip()
        with connect_sqlite(self.path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT * FROM tasks WHERE task_id=?', (task_id,)).fetchone()
            if row is None:
                raise TaskRegistryError(f'unknown task {task_id}')
            if row['owner_id'] != owner_id:
                raise TaskRegistryConflictError(f'task {task_id} is not owned by this principal', reason='owner conflict')
            if task_kind(row['kind']).owner_required and not actor:
                raise TaskRegistryError(f'{row["kind"]}: reclaiming requires explicit Actor')
            if row['actor_id'] != actor:
                raise TaskRegistryConflictError(f'task {task_id} belongs to a different actor', reason='actor conflict')
            if row['projection_only']:
                raise TaskRegistryError(f'task {task_id} is domain-owned and has no execution to reclaim')
            if row['finished_at'] is not None or row['status'] not in task_kind(row['kind']).resumable:
                raise TaskRegistryError(f'task {task_id} is not a resumable checkpoint')
            now = utc_now()
            if _owner_is_live(row['process_id'], row['process_start'], row['lease_expires_at'], now.isoformat()):
                raise TaskRegistryError(f'task {task_id} execution is still live')
            attempt = int(row['attempt']) + 1
            execution = TaskExecution(task_id, attempt, uuid.uuid4().hex)
            conn.execute(
                """UPDATE tasks SET attempt=?, process_id=?, executor_id=?, fence_token=?,
                       process_start=?, lease_expires_at=?, updated_at=? WHERE task_id=?""",
                (
                    attempt,
                    str(os.getpid()),
                    _EXECUTOR_ID,
                    execution.token,
                    _process_start(os.getpid()),
                    _lease_deadline(now),
                    now,
                    task_id,
                ),
            )
            self._append_event(
                conn,
                task_id,
                row['status'],
                task_kind(row['kind']),
                row['progress'],
                {'reclaimed': True, 'attempt': attempt},
                now,
            )
            return replace(self._read(conn, task_id), execution=execution)

    def issue_domain_fence(
        self,
        task_id: str,
        *,
        owner_id: str,
        actor_id: str,
        expected_generation: int,
    ) -> TaskExecution:
        """Issue the domain attempt fence for a projection-only task.

        The row stays projection-only, so outbox delivery still does not
        become an executor. The token is stored here and copied into the
        domain row; a later attempt replaces it. Repeating the same
        generation returns the token already issued to that generation, which
        is what lets an attempt resume after its domain commit was lost.
        """
        actor = str(actor_id or '').strip()
        owner = str(owner_id or '').strip()
        generation = int(expected_generation)
        if generation < 1:
            raise TaskRegistryError(f'task {task_id} fence generation is invalid')
        with connect_sqlite(self.path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT * FROM tasks WHERE task_id=?', (task_id,)).fetchone()
            if row is None:
                raise TaskRegistryError(f'unknown task {task_id}')
            if row['owner_id'] != owner:
                raise TaskRegistryConflictError(
                    f'task {task_id} is not owned by this principal', reason='owner conflict',
                )
            contract = task_kind(row['kind'])
            if contract.owner_required and not actor:
                raise TaskRegistryError(f'{row["kind"]}: domain fence requires explicit Actor')
            if row['actor_id'] != actor:
                raise TaskRegistryConflictError(
                    f'task {task_id} belongs to a different actor', reason='actor conflict',
                )
            if not row['projection_only']:
                raise TaskRegistryError(
                    f'task {task_id} is executor-owned; reclaim its execution instead of issuing a domain fence',
                )
            if row['finished_at'] is not None or row['status'] not in contract.resumable:
                raise TaskRegistryError(f'task {task_id} is not a resumable domain task')
            current = int(row['attempt'])
            token = str(row['fence_token'] or '')
            if token and current == generation:
                # Already issued for this generation, e.g. the domain commit
                # was lost. Adoption, not a second authority.
                return TaskExecution(task_id, generation, token)
            if token and current + 1 != generation:
                raise TaskRegistryError(f'task {task_id} domain fence generation is not the next attempt')
            # No token yet: adopt the generation the domain is about to persist.
            # A projection starts at attempt 1, including rows that counted
            # attempts before this issuer existed.
            issued = TaskExecution(task_id, generation, uuid.uuid4().hex)
            now = utc_now()
            conn.execute(
                'UPDATE tasks SET attempt=?, fence_token=?, updated_at=? WHERE task_id=?',
                (generation, issued.token, now, task_id),
            )
            self._append_event(
                conn,
                task_id,
                row['status'],
                contract,
                row['progress'],
                {'domain_fence': True, 'attempt': generation},
                now,
            )
            return issued

    def domain_projection_state(
        self,
        task_id: str,
        *,
        owner_id: str,
    ) -> dict[str, Any] | None:
        """Current projection facts a domain row must agree with before it acts.

        Returns the projection's attempt, fence token and status, or ``None``
        when the projection is missing, belongs to another owner, or cannot be
        read. Authorization decisions read this instead of trusting a local
        copy, and a registry failure degrades to ``None`` (fail closed) rather
        than to an implicit grant.
        """
        try:
            with connect_readonly(self.path) as conn:
                row = conn.execute(
                    'SELECT owner_id, status, attempt, fence_token, projection_only '
                    'FROM tasks WHERE task_id=?',
                    (task_id,),
                ).fetchone()
        except (sqlite3.Error, OSError):
            return None
        if row is None or not row['projection_only']:
            return None
        if row['owner_id'] != str(owner_id or '').strip():
            return None
        return {
            'status': str(row['status'] or ''),
            'generation': int(row['attempt']),
            'fence_token': str(row['fence_token'] or ''),
        }

    def domain_fence_matches(
        self,
        task_id: str,
        *,
        owner_id: str,
        generation: int,
        token: str,
    ) -> bool:
        """True when this projection still carries the issued domain fence."""
        presented = str(token or '')
        if not presented:
            return False
        state = self.domain_projection_state(task_id, owner_id=owner_id)
        return bool(
            state is not None
            and state['generation'] == int(generation)
            and state['fence_token'] == presented
        )

    # -------------------------------------------------------------- internals
    def _read(self, conn: sqlite3.Connection, task_id: str) -> TaskRecord:
        row = conn.execute('SELECT * FROM tasks WHERE task_id=?', (task_id,)).fetchone()
        if row is None:
            raise TaskRegistryError(f'unknown task {task_id}')
        kind, status = row['kind'], row['status']
        contract = task_kind(kind)
        return TaskRecord(
            task_id=row['task_id'],
            kind=kind,
            owner_id=row['owner_id'],
            actor_id=row['actor_id'],
            parent_id=row['parent_id'],
            status=status,
            phase=common_phase(kind, status),
            progress=row['progress'],
            attempt=row['attempt'],
            idempotency_key=row['idempotency_key'],
            payload=json.loads(row['payload_json'] or '{}'),
            result=json.loads(row['result_json'] or '{}'),
            error=row['error'],
            created_at=row['created_at'],
            updated_at=row['updated_at'],
            finished_at=row['finished_at'],
            terminal=status in contract.terminal,
            resumable=status in contract.resumable,
            cancellable=status in contract.cancellable,
        )

    def _append_event(self, conn, task_id: str, status: str, contract, progress, detail, at: str) -> None:
        conn.execute(
            'INSERT INTO task_events (task_id, at, status, phase, progress, detail_json) VALUES (?,?,?,?,?,?)',
            (
                task_id,
                at,
                status,
                contract.phase(status).value,
                progress,
                json.dumps(detail, ensure_ascii=False, default=str),
            ),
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
