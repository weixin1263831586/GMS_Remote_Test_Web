"""Mirror a business task into the shared registry after the domain write commits.

The feature table stays the domain record. The Controller binds one registry
at startup; an unbound process, including unit tests, does not open the data
root. A mirror failure is logged and does not change the domain outcome.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from foundation.database import connect_readonly, connect_sqlite
from foundation.process_sync import release_sync_lock, try_acquire_sync_lock
from foundation.sqlite_store import ensure_columns
from foundation.task_lifecycle import idempotency_key, normalize_progress, task_kind
from foundation.task_registry import (
    TaskCapacityError,
    TaskRegistry,
    TaskRegistryConflictError,
    TaskRegistryError,
)


logger = logging.getLogger(__name__)
_lock = threading.Lock()
_registry: TaskRegistry | None = None
_outbox_specs: list[tuple[str, str]] = []
_outbox_providers: list[Callable[[Path], Iterable[Path]]] = []


def register_task_outbox_path(relative_path: str) -> None:
    """Declare a fixed relative SQLite path whose outbox should be replayed on startup/tick."""
    cleaned = str(relative_path or '').strip().lstrip('/')
    if not cleaned:
        raise ValueError('Outbox relative path is required')
    spec = ('path', cleaned)
    with _lock:
        if spec not in _outbox_specs:
            _outbox_specs.append(spec)


def register_task_outbox_glob(pattern: str) -> None:
    """Declare a data-root glob pattern matching domain SQLite outbox files."""
    cleaned = str(pattern or '').strip().lstrip('/')
    if not cleaned:
        raise ValueError('Outbox glob pattern is required')
    spec = ('glob', cleaned)
    with _lock:
        if spec not in _outbox_specs:
            _outbox_specs.append(spec)


def register_task_outbox_provider(provider: Callable[[Path], Iterable[Path]]) -> None:
    """Declare a dynamic outbox discovery callback for non-static layouts."""
    with _lock:
        if provider not in _outbox_providers:
            _outbox_providers.append(provider)


def registered_task_outbox_paths(data_root: Path) -> list[Path]:
    """Resolve all declared domain outbox paths contained within ``data_root``."""
    root = Path(data_root).resolve()
    with _lock:
        specs = list(_outbox_specs)
        providers = list(_outbox_providers)
    discovered: list[Path] = []
    seen: set[Path] = set()

    def _add(candidate: Path) -> None:
        resolved = candidate.resolve()
        if resolved.is_relative_to(root) and resolved not in seen:
            seen.add(resolved)
            discovered.append(candidate)

    for kind, pattern in specs:
        if kind == 'path':
            _add(root / pattern)
        elif kind == 'glob':
            for match in sorted(root.glob(pattern)):
                _add(match)
    for provider in providers:
        for match in provider(root):
            _add(Path(match))
    return discovered


def flush_registered_task_outboxes(data_root: Path) -> int:
    """Replay committed outbox receipts across every declared domain database."""
    delivered = 0
    for path in registered_task_outbox_paths(data_root):
        try:
            delivered += flush_task_outbox(path)
        except (OSError, sqlite3.Error):
            logger.exception('Task outbox replay failed; retained for retry')
    return delivered


def bind_task_registry(registry: TaskRegistry | None) -> None:
    """Install the process registry. ``None`` disconnects mirroring."""
    global _registry
    with _lock:
        _registry = registry


def bound_task_registry() -> TaskRegistry | None:
    """Return the process registry without creating an implicit fallback."""
    with _lock:
        return _registry


def _deliver_task(
    kind: str,
    task_id: str,
    *,
    owner_id: str,
    actor_id: str,
    status: str,
    progress: int | None,
    payload: Mapping[str, Any] | None = None,
) -> tuple[bool, str]:
    """Return delivery success and, if permanent, the retained conflict reason."""
    registry = bound_task_registry()
    if registry is None:
        return False, ''
    business_id = str(task_id or '').strip()
    target = str(status or '').strip()
    if not business_id or not target:
        return False, 'invalid task identity or status'
    try:
        contract = task_kind(kind)
        if target not in contract.phases:
            logger.warning('task mirror rejected %s %s: invalid status %s', kind, business_id, target)
            return False, 'invalid task status'
        owner = str(owner_id or '').strip()
        actor = str(actor_id or '').strip()
        if contract.owner_required and not owner:
            logger.warning('task mirror skipped %s %s: owner is required', kind, business_id)
            return False, 'owner is required'
        if contract.owner_required and not actor:
            # Account tasks are addressed by (owner, actor). Deriving the actor
            # from the owner would let a receipt claim an identity it never had.
            logger.warning('task mirror rejected %s %s: actor is required', kind, business_id)
            return False, 'actor is required'
        if not contract.owner_required and (owner or actor):
            logger.warning(
                'task mirror rejected %s %s: system task must not carry account identity',
                kind,
                business_id,
            )
            return False, 'system task must not carry account identity'
        durable_id = idempotency_key(kind, business_id, owner_id=owner)
        initial = target if target not in contract.terminal else next(iter(contract.transitions))
        body: dict[str, Any] = dict(payload) if payload else {}
        if progress is not None and contract.progress_field:
            progress = normalize_progress(kind, {contract.progress_field: progress})
            body[contract.progress_field] = progress
        record, _created = registry.register(
            kind,
            task_id=durable_id,
            owner_id=owner,
            actor_id=actor,
            key=business_id,
            status=initial,
            payload=body or None,
            projection_only=True,
        )
        # Actor identifies the creator, not the worker delivering the receipt.
        # A mismatched receipt must stay pending, even when its status already
        # matches a stored terminal or non-terminal status.
        if record.actor_id != actor:
            logger.warning('task mirror actor conflict for %s %s', kind, business_id)
            return False, 'actor conflict'
        if record.terminal:
            if record.status != target:
                logger.warning(
                    'task mirror terminal conflict for %s %s: %s -> %s', kind, business_id, record.status, target
                )
                return False, 'terminal status conflict'
            if (
                progress is not None
                and contract.progress_field
                and (record.progress is None or progress > record.progress)
            ):
                logger.warning('task mirror terminal progress conflict for %s %s', kind, business_id)
                return False, 'terminal progress conflict'
            return True, ''
        if record.status == target:
            if (
                progress is not None
                and contract.progress_field
                and (record.progress is None or progress > record.progress)
            ):
                registry.project_committed_state(durable_id, owner_id=owner, progress=progress)
            # Replaying an already delivered receipt is not a heartbeat.
            return True, ''
        registry.project_committed_state(durable_id, owner_id=owner, status=target, progress=progress)
        return True, ''
    except TaskCapacityError:
        # Open-task quota pressure is transient; keep the receipt for replay.
        logger.warning('task mirror deferred %s %s: open task quota reached', kind, business_id)
        return False, ''
    except TaskRegistryConflictError as exc:
        # Persist the stable reason code: operators reconcile against it, and
        # rewording the human-facing message must not invalidate a receipt.
        logger.warning('task mirror conflict for %s %s: %s', kind, business_id, exc)
        return False, exc.reason
    except (KeyError, StopIteration) as exc:
        # An unknown kind or unregistered contract cannot become valid by retrying.
        logger.exception('task mirror rejected %s %s: %s', kind, business_id, exc)
        return False, 'unknown task contract'
    except ValueError as exc:
        logger.warning('task mirror rejected %s %s: %s', kind, business_id, exc)
        return False, str(exc) or 'invalid task identity'
    except TaskRegistryError as exc:
        # The registry rejects the receipt itself, so the journal entry is
        # permanently undeliverable until an operator repairs its identity.
        logger.warning('task mirror rejected %s %s: %s', kind, business_id, exc)
        return False, str(exc) or 'registry rejected receipt'
    except (OSError, sqlite3.Error):
        # A locked or unavailable registry is transient; keep the receipt for replay.
        logger.exception('task mirror failed for %s %s', kind, business_id)
        return False, ''


def require_task_identity(kind: str, *, owner_id: str, actor_id: str) -> tuple[str, str]:
    """Return the identity a new account task must carry, or reject the request.

    Creation paths call this before their domain insert: an account task that
    names no acting principal cannot be addressed by the shared registry, so it
    must not be created at all.
    """
    contract = task_kind(kind)
    owner = str(owner_id or '').strip()
    actor = str(actor_id or '').strip()
    if contract.owner_required and (not owner or not actor):
        raise ValueError(f'{kind} requires an explicit Owner and Actor')
    if not contract.owner_required and (owner or actor):
        raise ValueError(f'{kind} is a deployment task and must not carry account identity')
    return owner, actor


def ensure_task_outbox(conn: sqlite3.Connection) -> None:
    """Install the delivery journal in the same database as domain writes."""
    conn.execute("""CREATE TABLE IF NOT EXISTS task_status_outbox (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL, task_id TEXT NOT NULL, owner_id TEXT NOT NULL,
        actor_id TEXT NOT NULL, status TEXT NOT NULL, progress INTEGER,
        retry_at INTEGER NOT NULL DEFAULT 0,
        conflict_reason TEXT NOT NULL DEFAULT ''
    )""")
    # Existing journals retain their committed receipts when the schema advances.
    if not _outbox_has_conflict_column(conn):
        if not conn.in_transaction:
            conn.execute('BEGIN IMMEDIATE')
        ensure_columns(
            conn,
            'task_status_outbox',
            {'conflict_reason': "TEXT NOT NULL DEFAULT ''"},
        )
    conn.execute("""CREATE INDEX IF NOT EXISTS task_status_outbox_identity
        ON task_status_outbox(kind, task_id, owner_id, seq)""")


def _outbox_has_conflict_column(conn: sqlite3.Connection) -> bool:
    return 'conflict_reason' in ensure_columns(conn, 'task_status_outbox', {})


def stage_task_mirror(
    conn: sqlite3.Connection,
    kind: str,
    task_id: str,
    *,
    owner_id: str,
    actor_id: str = '',
    status: str,
    progress: int | None = None,
) -> None:
    """Append delivery intent inside the caller's domain write transaction.

    An incomplete identity raises inside the caller's transaction, so the
    domain write rolls back instead of committing a task that no shared record
    can address. Creation paths call :func:`require_task_identity` first, which
    turns this into a rejected request rather than a failed commit.
    """
    if not conn.in_transaction:
        raise RuntimeError('task projection requires a domain write transaction')
    contract = task_kind(kind)
    task_id = str(task_id or '').strip()
    owner_id = str(owner_id or '').strip()
    actor_id = str(actor_id or '').strip()
    status = str(status or '').strip()
    if not task_id or status not in contract.phases:
        raise ValueError('invalid task projection identity or status')
    if not contract.owner_required and (owner_id or actor_id):
        raise ValueError('system task projection must not carry Owner or Actor')
    if contract.owner_required and (not owner_id or not actor_id):
        raise ValueError(f'{kind} projection requires an explicit Owner and Actor')
    conn.execute(
        """INSERT INTO task_status_outbox
        (kind,task_id,owner_id,actor_id,status,progress) VALUES(?,?,?,?,?,?)""",
        (kind, task_id, owner_id, actor_id, status, progress),
    )


def flush_task_outbox(path: Path, *, limit: int = 128) -> int:
    """Replay committed events in per-task order without holding a domain DB write lock.

    The crash-released lock serializes consumers across processes. A failed
    delivery remains in the domain journal and delays only that task's later
    events. Permanent conflicts are quarantined in place, never acknowledged or
    automatically retried; later receipts for that identity wait for reconciliation.
    Replaying a delivered but not yet acknowledged state is idempotent.
    """
    with _lock:
        if _registry is None:
            return 0
    path = Path(path)
    if not path.is_file():
        return 0
    try:
        descriptor = try_acquire_sync_lock(path.with_suffix(path.suffix + '.task-outbox.lock'))
    except OSError:
        logger.exception('Task outbox lock unavailable; retained for replay: %s', path)
        return 0
    if descriptor is None:
        return 0
    delivered = 0
    try:
        with connect_readonly(path) as conn:
            # A domain database may not have migrated to the outbox yet.
            # A recovery pass must neither initialize nor alter those files.
            if (
                conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_status_outbox'").fetchone()
                is None
            ):
                return 0
            needs_upgrade = not _outbox_has_conflict_column(conn)
        if needs_upgrade:
            with connect_sqlite(path) as conn:
                conn.execute('BEGIN IMMEDIATE')
                ensure_task_outbox(conn)
        # Only a task's oldest receipt is eligible. A large backlog behind a
        # failed head must not consume the entire replay budget and starve
        # unrelated tasks. Re-select heads after each bounded delivery round.
        remaining = max(1, min(1024, int(limit)))
        while remaining:
            with connect_readonly(path) as conn:
                rows = conn.execute(
                    """SELECT o.* FROM task_status_outbox o
                    WHERE o.conflict_reason='' AND o.retry_at<=CAST(strftime('%s','now') AS INTEGER)
                      AND NOT EXISTS (
                        SELECT 1 FROM task_status_outbox prior
                        WHERE prior.kind=o.kind AND prior.task_id=o.task_id
                          AND prior.owner_id=o.owner_id AND prior.seq<o.seq
                      )
                    ORDER BY o.seq LIMIT ?""",
                    (remaining,),
                ).fetchall()
            if not rows:
                break
            for row in rows:
                remaining -= 1
                success, conflict = _deliver_task(
                    row['kind'],
                    row['task_id'],
                    owner_id=row['owner_id'],
                    actor_id=row['actor_id'],
                    status=row['status'],
                    progress=row['progress'],
                )
                with connect_sqlite(path) as conn:
                    if success:
                        conn.execute('DELETE FROM task_status_outbox WHERE seq=?', (row['seq'],))
                    elif conflict:
                        conn.execute(
                            'UPDATE task_status_outbox SET conflict_reason=? WHERE seq=?', (conflict, row['seq'])
                        )
                    else:
                        conn.execute(
                            """UPDATE task_status_outbox
                            SET retry_at=CAST(strftime('%s','now') AS INTEGER)+30 WHERE seq=?""",
                            (row['seq'],),
                        )
                if success:
                    delivered += 1
        return delivered
    except (OSError, sqlite3.Error):
        logger.exception('Task outbox delivery interrupted; retained for replay: %s', path)
        return delivered
    finally:
        release_sync_lock(descriptor)


def reconcile_task_outbox_conflict(path: Path, *, seq: int, expected_reason: str) -> bool:
    """Recheck an explicitly reviewed quarantined head after its cause is repaired.

    The original identity, status and order are immutable. Never clear or
    acknowledge a conflict just because a reviewer requested another attempt.
    The caller must authorize access to the domain database before invoking
    this internal maintenance operation.
    """
    if bound_task_registry() is None:
        raise TaskRegistryError('Task registry is not available')
    if not str(expected_reason or '').strip():
        return False
    path = Path(path)
    if not path.is_file():
        return False
    try:
        descriptor = try_acquire_sync_lock(path.with_suffix(path.suffix + '.task-outbox.lock'))
    except OSError:
        logger.exception('Task outbox reconciliation lock unavailable: %s', path)
        return False
    if descriptor is None:
        return False
    try:
        with connect_readonly(path) as conn:
            row = conn.execute(
                """SELECT o.* FROM task_status_outbox o
                   WHERE o.seq=? AND o.conflict_reason=?
                     AND NOT EXISTS (
                         SELECT 1 FROM task_status_outbox prior
                         WHERE prior.kind=o.kind AND prior.task_id=o.task_id
                           AND prior.owner_id=o.owner_id AND prior.seq<o.seq
                     )""",
                (seq, expected_reason),
            ).fetchone()
        if row is None:
            return False
        success, conflict = _deliver_task(
            row['kind'],
            row['task_id'],
            owner_id=row['owner_id'],
            actor_id=row['actor_id'],
            status=row['status'],
            progress=row['progress'],
        )
        if not success:
            if conflict and conflict != expected_reason:
                with connect_sqlite(path) as conn:
                    conn.execute(
                        'UPDATE task_status_outbox SET conflict_reason=? WHERE seq=? AND conflict_reason=?',
                        (conflict, seq, expected_reason),
                    )
            return False
        with connect_sqlite(path) as conn:
            cursor = conn.execute(
                'DELETE FROM task_status_outbox WHERE seq=? AND conflict_reason=?',
                (seq, expected_reason),
            )
            return cursor.rowcount == 1
    except (OSError, sqlite3.Error):
        logger.exception('Task outbox conflict reconciliation failed: %s', path)
        return False
    finally:
        release_sync_lock(descriptor)


def summarize_task_outbox(path: Path, *, limit: int = 50) -> dict[str, Any]:
    """Inspect pending and permanently conflicted task mirror receipts."""
    path = Path(path)
    empty = {'pending': 0, 'conflicted': 0, 'due_now': 0, 'conflicts': []}
    if not path.is_file():
        return empty
    try:
        with connect_readonly(path) as conn:
            if (
                conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_status_outbox'").fetchone()
                is None
            ):
                return empty
            has_conflict = _outbox_has_conflict_column(conn)
            pending = int(conn.execute('SELECT COUNT(*) FROM task_status_outbox').fetchone()[0])
            if not has_conflict:
                return {'pending': pending, 'conflicted': 0, 'due_now': pending, 'conflicts': []}
            conflicted = int(
                conn.execute("SELECT COUNT(*) FROM task_status_outbox WHERE conflict_reason != ''").fetchone()[0]
            )
            due_now = int(
                conn.execute(
                    "SELECT COUNT(*) FROM task_status_outbox WHERE conflict_reason = '' "
                    "AND retry_at <= CAST(strftime('%s','now') AS INTEGER)"
                ).fetchone()[0]
            )
            rows = conn.execute(
                """SELECT seq, kind, task_id, owner_id, actor_id, status, conflict_reason
                   FROM task_status_outbox
                   WHERE conflict_reason != ''
                   ORDER BY seq ASC LIMIT ?""",
                (max(1, min(500, int(limit))),),
            ).fetchall()
            return {
                'pending': pending,
                'conflicted': conflicted,
                'due_now': due_now,
                'conflicts': [dict(row) for row in rows],
            }
    except (OSError, sqlite3.Error):
        logger.exception('Task outbox inspection failed: %s', path)
        return empty


def quarantined_outbox_head(path: Path, *, seq: int, expected_reason: str) -> dict[str, Any] | None:
    """Return the oldest conflicted outbox row matching ``(seq, expected_reason)``."""
    reason = str(expected_reason or '').strip()
    target = Path(path)
    if not reason or not target.is_file():
        return None
    try:
        with connect_readonly(target) as conn:
            row = conn.execute(
                """SELECT o.seq, o.kind, o.task_id, o.owner_id, o.actor_id, o.status, o.progress
                   FROM task_status_outbox o
                   WHERE o.seq=? AND o.conflict_reason=?
                     AND NOT EXISTS (
                         SELECT 1 FROM task_status_outbox prior
                         WHERE prior.kind=o.kind AND prior.task_id=o.task_id
                           AND prior.owner_id=o.owner_id AND prior.seq<o.seq
                     )""",
                (int(seq), reason),
            ).fetchone()
        return dict(row) if row is not None else None
    except (OSError, sqlite3.Error):
        logger.exception('Task outbox conflict lookup failed: %s', target)
        return None
