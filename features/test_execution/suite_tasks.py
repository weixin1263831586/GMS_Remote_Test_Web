"""Durable suite download/extraction tasks and owner-scoped state."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from foundation.archives import (
    derive_suite_dir_name_from_archive,
    is_complete_archive_file,
    sanitize_suite_dir_name,
)
from foundation.artifact_commit import (
    backup_path,
    pending_path,
    publish_directory,
    publish_file,
    reconcile_published_directory,
    reconcile_published_file,
)
from foundation.database import open_write_sqlite, sqlite_transaction
from foundation.processes import (
    process_identity_matches,
    process_start_token,
    settle_reader_future,
    start_async_process,
    terminate_process_tree,
)
from foundation.task_lifecycle import (
    TaskKindContract,
    TaskPhase,
    TaskScope,
    idempotency_key,
    normalize_progress,
    register_task_kind,
    task_identity,
    validate_transition,
)
from foundation.task_mirror import (
    bound_task_registry,
    ensure_task_outbox,
    flush_task_outbox,
    quarantined_outbox_head,
    reconcile_task_outbox_conflict,
    register_task_outbox_path,
    stage_task_mirror,
    summarize_task_outbox,
)
from foundation.task_registry import TaskRegistryError
from foundation.tasks import run_owned_task

from . import runtime
from .suite_archives import extract_archive_local_with_progress
from .suite_download_security import (
    curl_resolve_arguments as _curl_resolve_arguments,
)
from .suite_download_security import (
    resolve_suite_download_target as _resolve_suite_download_target,
)


register_task_outbox_path('test_execution/suite_tasks.sqlite3')


SUITE_TRANSFER = register_task_kind(TaskKindContract(
    kind="suite_transfer",
    transitions={
        "queued": {"downloading", "extracting", "recovering", "completed", "error", "interrupted"},
        "downloading": {"downloading", "recovering", "completed", "error"},
        "extracting": {"extracting", "completed", "error", "interrupted"},
        "recovering": {"recovering", "downloading", "completed", "error"},
    },
    phases={
        "queued": TaskPhase.QUEUED,
        "downloading": TaskPhase.RUNNING,
        "extracting": TaskPhase.RUNNING,
        "recovering": TaskPhase.QUEUED,
        "completed": TaskPhase.SUCCEEDED,
        "error": TaskPhase.FAILED,
        "interrupted": TaskPhase.FAILED,
    },
    terminal=frozenset({"completed", "error", "interrupted"}),
    # ``extracting`` is reclaimable because a Controller restart leaves a
    # staged tree that recovery reconciles; the extraction itself restarts.
    resumable=frozenset({"queued", "downloading", "recovering", "extracting"}),
    progress_field="progress",
    scope=TaskScope.ACCOUNT,
))


class SuiteTaskStore:
    ACTIVE_STATES = frozenset(SUITE_TRANSFER.transitions)

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self._schema_lock = threading.RLock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _initialize(self) -> None:
        with self._schema_lock, sqlite_transaction(self._open_connection()) as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS suite_tasks (
                    task_id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK(kind IN ('download', 'extract')),
                    status TEXT NOT NULL,
                    execution_generation INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_suite_tasks_owner_updated
                    ON suite_tasks(owner_id, updated_at DESC);
                CREATE INDEX IF NOT EXISTS idx_suite_tasks_kind_status
                    ON suite_tasks(kind, status, updated_at DESC);
                """
            )
            connection.execute("BEGIN IMMEDIATE")
            columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(suite_tasks)")
            }
            if "execution_generation" not in columns:
                connection.execute(
                    "ALTER TABLE suite_tasks ADD COLUMN execution_generation "
                    "INTEGER NOT NULL DEFAULT 1"
                )
            if "fence_token" not in columns:
                # The registry issues each attempt's fence; the row keeps a copy
                # so a side-effect check can compare it without a registry read.
                connection.execute(
                    "ALTER TABLE suite_tasks ADD COLUMN fence_token TEXT NOT NULL DEFAULT ''"
                )
            if "recovery_executor_id" not in columns:
                # Process-scoped recovery lease: create writes the creator's
                # identity for generation 1, and reclaim rewrites it for the
                # process that won the right to advance the row, so a live
                # holder cannot be stolen and a duplicate recovery start
                # cannot run side effects twice. Rows recorded before this
                # column exist stay anonymous (''), which reclaim treats as
                # no provable holder: takeover still requires evidence, it is
                # never assumed from the column's presence.
                connection.execute(
                    "ALTER TABLE suite_tasks ADD COLUMN recovery_executor_id TEXT NOT NULL DEFAULT ''"
                )
            ensure_task_outbox(connection)
        os.chmod(self.db_path, 0o600)

    def _open_connection(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        return open_write_sqlite(self.db_path)

    def _connect(self) -> sqlite3.Connection:
        connection = self._open_connection()
        schema_exists = connection.execute(
            """SELECT 1 FROM sqlite_master
               WHERE type='table' AND name='suite_tasks'"""
        ).fetchone() is not None
        if not schema_exists:
            connection.close()
            self._initialize()
            connection = self._open_connection()
        return connection

    @staticmethod
    def _decode(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        task = json.loads(str(row["payload_json"]))
        task["execution_generation"] = int(row["execution_generation"])
        task["fence_token"] = str(row["fence_token"] or "")
        return task

    def create(self, task: dict[str, Any]) -> int:
        identity = task_identity("suite_transfer", task)
        task_id, owner_id = identity.task_id, identity.owner_id
        kind = str(task.get("kind") or "").strip()
        if kind not in {"download", "extract"}:
            raise ValueError("suite transfer kind must be download or extract")
        created_at = float(task.get("created_at") or time.time())
        payload = {**task, "task_id": task_id, "owner_id": owner_id, "kind": kind}
        payload["actor_id"] = str(payload.get("actor_id") or "").strip()
        if not payload["actor_id"]:
            # A suite transfer belongs to (owner, actor); the caller declares
            # the acting principal instead of inheriting the owner.
            raise ValueError("suite transfer requires an explicit acting principal")
        payload["status"] = str(payload.get("status") or "queued")
        payload["execution_generation"] = 1
        payload["created_at"] = created_at
        payload["updated_at"] = float(payload.get("updated_at") or created_at)
        with sqlite_transaction(self._connect()) as connection:
            # Generation 1's recovery lease is recorded for the creator in the
            # same transaction as the row: a live creator's first generation
            # cannot be taken over by another Controller's startup recovery.
            connection.execute(
                """INSERT INTO suite_tasks
                       (task_id, owner_id, kind, status, execution_generation,
                        created_at, updated_at, payload_json, recovery_executor_id)
                   VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?)""",
                (
                    task_id,
                    owner_id,
                    kind,
                    str(payload.get("status") or "queued"),
                    created_at,
                    float(payload["updated_at"]),
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                    _recovery_lease(),
                ),
            )
            self._stage(connection, payload)
        self._deliver_outbox()
        return 1

    def reject_created(self, task_id: str, *, error: str) -> bool:
        """Close a just-created row the registry never accepted for execution.

        The CAS is scoped to the current process's untouched generation-1 row:
        the exact status ``create`` wrote, the creator's lease, no fence token.
        A row that advanced past that shape — any executor handoff, any
        reclaim — is left for the ordinary fenced paths. The terminal state and
        its mirror receipt commit in the same transaction, so a delivery
        recovery can never re-advertise the rejected creation as ``queued``.
        """
        with sqlite_transaction(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT payload_json, execution_generation, fence_token, recovery_executor_id "
                "FROM suite_tasks WHERE task_id=?",
                (task_id,),
            ).fetchone()
            if row is None:
                return False
            task = json.loads(str(row["payload_json"]))
            if (
                int(row["execution_generation"]) != 1
                or str(row["fence_token"] or "") != ""
                or str(row["recovery_executor_id"] or "") != _recovery_lease()
                or str(task.get("status") or "") != "queued"
                or int(task.get("execution_generation") or 0) != 1
            ):
                return False
            closed = {
                **task,
                "status": "error",
                "error": error,
                "retryable": False,
                "updated_at": time.time(),
                "execution_generation": 1,
            }
            cursor = connection.execute(
                """UPDATE suite_tasks
                   SET status='error', updated_at=?, payload_json=?, recovery_executor_id=''
                   WHERE task_id=? AND execution_generation=1 AND fence_token=''
                     AND recovery_executor_id=?""",
                (
                    float(closed["updated_at"]),
                    json.dumps(closed, ensure_ascii=False, separators=(",", ":")),
                    task_id,
                    _recovery_lease(),
                ),
            )
            if cursor.rowcount != 1:
                return False
            self._stage(connection, closed)
        self._deliver_outbox()
        return True

    def holds(self, task_id: str, generation: int) -> bool:
        """True only while this generation still owns a non-terminal transfer.

        Authorization is always verified against the registry: a row whose
        recorded fence is gone has lost its attempt, and an unbound registry
        cannot confirm any authority, so both fail closed. A transfer that was
        never reclaimed holds its creation generation only while the shared
        projection still names that same generation with no newer credential.
        """
        with sqlite_transaction(self._connect()) as connection:
            row = connection.execute(
                "SELECT status, execution_generation, fence_token, payload_json FROM suite_tasks WHERE task_id=?",
                (task_id,),
            ).fetchone()
        return self._row_holds(task_id, generation, row)

    @staticmethod
    def _row_holds(task_id: str, generation: int, row: sqlite3.Row | None) -> bool:
        """Check this row against the registry while retaining the caller's transaction."""
        if row is None:
            return False
        task = json.loads(str(row["payload_json"]))
        if str(task.get("status") or "queued") in SUITE_TRANSFER.terminal:
            return False
        if int(row["execution_generation"]) != int(generation):
            return False
        registry = bound_task_registry()
        if registry is None:
            return False
        token = str(row["fence_token"] or "")
        owner_id = str(task.get("owner_id") or "").strip()
        if not owner_id:
            return False
        try:
            projection = registry.domain_projection_state(
                idempotency_key(SUITE_TRANSFER.kind, task_id, owner_id=owner_id),
                owner_id=owner_id,
            )
        except (TaskRegistryError, OSError, sqlite3.Error):
            return False
        if projection is None:
            # No readable projection: the registry cannot confirm this row's
            # authority, whatever generation it claims.
            return False
        return (
            projection["status"] in SUITE_TRANSFER.resumable
            and int(projection["generation"]) == int(generation)
            and (bool(token) or int(generation) == 1)
            and projection["fence_token"] == token
        )

    def reclaim(self, task_id: str) -> dict[str, Any] | None:
        """Issue the next generation from the shared registry for one winner.

        The registry mints each attempt's fence; this store only records the
        copy. A terminal transfer is not reopened.

        Recovery authority is a process-scoped lease on the row plus the
        generation compare-and-swap. The winner holds the write lock while
        issuing a fence and records its identity until the row reaches
        a terminal state, so a duplicate recovery start cannot win again while
        the first one is still publishing. The lease also covers generation 1:
        the identity written at creation belongs to the creating Controller,
        so startup recovery takes over only once that process is proven gone.
        Any live holder — including this same process, whose re-entry would
        duplicate the publishing attempt it already owns — makes this return
        ``None``; a row is only reclaimed once its recorded holder is gone.
        A dead holder's lease — including an unreaped zombie, which no longer
        executes — is taken over by the next pass; the pid/start-time pair
        proves the winner is gone, and a reused pid never matches.
        """
        registry = bound_task_registry()
        if registry is None:
            raise RuntimeError('suite transfer execution requires the shared task registry')
        executor = _recovery_lease()
        now = time.time()
        with sqlite_transaction(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute(
                "SELECT payload_json, execution_generation, fence_token, recovery_executor_id "
                "FROM suite_tasks WHERE task_id=?",
                (task_id,),
            ).fetchone()
            if current is None:
                return None
            generation = int(current["execution_generation"])
            if str(json.loads(str(current["payload_json"])).get("status") or "") in SUITE_TRANSFER.terminal:
                return None
            recorded = str(current["recovery_executor_id"] or "")
            if recorded:
                live_pid, _sep, recorded_start = recorded.partition(":")
                if process_identity_matches(live_pid, recorded_start):
                    # A live process holds the recovery lease: it is the only
                    # recovery that may drive this row forward.
                    return None
            task = json.loads(str(current["payload_json"]))
            owner_id = str(task.get("owner_id") or "").strip()
            actor_id = str(task.get("actor_id") or "").strip()
            try:
                issued = registry.issue_domain_fence(
                    idempotency_key(SUITE_TRANSFER.kind, task_id, owner_id=owner_id),
                    owner_id=owner_id,
                    actor_id=actor_id,
                    expected_generation=generation + 1,
                )
            except (TaskRegistryError, OSError, sqlite3.Error) as exc:
                raise RuntimeError(f'suite transfer fence was not issued: {exc}') from exc
            terminal = tuple(sorted(SUITE_TRANSFER.terminal))
            placeholders = ",".join("?" for _ in terminal)
            # The lease stays on the row after the fence commits: this process
            # now owns driving the transfer to a terminal state. Only the
            # terminal transition itself clears it.
            cursor = connection.execute(
                f"""UPDATE suite_tasks
                    SET execution_generation=?, fence_token=?, updated_at=?, recovery_executor_id=?
                    WHERE task_id=? AND status NOT IN ({placeholders})
                      AND execution_generation=? AND fence_token=?
                      AND recovery_executor_id=?""",
                (issued.generation, issued.token, now, executor, task_id,
                 *terminal, generation, str(current["fence_token"] or ""), recorded),
            )
            if cursor.rowcount != 1:
                # Another attempt already recorded its fence on this row: the
                # issued-but-unrecorded generation stays adoptable by that
                # winner, and this caller keeps nothing.
                return None
            row = connection.execute(
                "SELECT payload_json, execution_generation, fence_token FROM suite_tasks WHERE task_id=?",
                (task_id,),
            ).fetchone()
            reclaimed = self._decode(row)
            if reclaimed is None:
                return None
            reclaimed["updated_at"] = now
            connection.execute(
                "UPDATE suite_tasks SET payload_json=? WHERE task_id=? AND execution_generation=?",
                (
                    json.dumps(reclaimed, ensure_ascii=False, separators=(",", ":")),
                    task_id,
                    int(reclaimed["execution_generation"]),
                ),
            )
        return reclaimed

    def update(self, task_id: str, *, expected_generation: int, **updates: Any) -> dict[str, Any] | None:
        with sqlite_transaction(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT payload_json, execution_generation, fence_token FROM suite_tasks WHERE task_id=?",
                (task_id,),
            ).fetchone()
            task = self._decode(row)
            if task is None:
                connection.rollback()
                return None
            current = str(task.get("status") or "queued")
            if int(row["execution_generation"]) != int(expected_generation) or current in SUITE_TRANSFER.terminal:
                return task
            if not self._row_holds(task_id, expected_generation, row):
                return None
            if "status" in updates and not validate_transition("suite_transfer", current, updates["status"]):
                return task
            if any(key in updates and updates[key] != task.get(key)
                   for key in ("task_id", "owner_id", "actor_id", "kind", "execution_generation")):
                raise ValueError("Suite transfer identity is immutable")
            previous_progress = normalize_progress("suite_transfer", task)
            task.update(updates)
            task["execution_generation"] = int(expected_generation)
            task["updated_at"] = time.time()
            # A terminal write ends the recovery attempt: the process-scoped
            # lease is cleared with the same commit, never left behind.
            lease_clear = (
                ", recovery_executor_id=''"
                if str(task.get("status") or "") in SUITE_TRANSFER.terminal
                else ""
            )
            cursor = connection.execute(
                f"""UPDATE suite_tasks
                   SET status=?, updated_at=?, payload_json=?{lease_clear}
                   WHERE task_id=? AND execution_generation=?""",
                (
                    str(task.get("status") or "queued"),
                    float(task["updated_at"]),
                    json.dumps(task, ensure_ascii=False, separators=(",", ":")),
                    task_id,
                    int(expected_generation),
                ),
            )
            if cursor.rowcount != 1:
                return self._decode(connection.execute(
                    "SELECT payload_json, execution_generation, fence_token FROM suite_tasks WHERE task_id=?",
                    (task_id,),
                ).fetchone())
            progress = normalize_progress("suite_transfer", task)
            if task.get("status") != current or (progress is not None and
                    (previous_progress is None or progress > previous_progress)):
                self._stage(connection, task)
        self._deliver_outbox()
        if str(task.get("status") or "") in SUITE_TRANSFER.terminal and task.get("status") != current:
            self._record_terminal_receipt(task)
        return task

    @staticmethod
    def _record_terminal_receipt(task: dict[str, Any]) -> None:
        from features.diagnosis import record_diagnosis_observation

        task_id = str(task.get("task_id") or "").strip()
        record_diagnosis_observation(
            str(task.get("owner_id") or ""),
            str(task.get("actor_id") or ""),
            "suite_transfer",
            task_id,
            fingerprint=task_id,
            evidence_revision=str(task.get("execution_generation") or ""),
            result={
                "read_model": {
                    "kind": "suite_transfer",
                    "task_id": task_id,
                    "status": task.get("status"),
                },
                "outcome": str(task.get("status") or ""),
            },
            context_label="Suite transfer",
        )

    @staticmethod
    def _stage(connection: sqlite3.Connection, task: dict[str, Any]) -> None:
        stage_task_mirror(
            connection, "suite_transfer", task["task_id"],
            owner_id=task["owner_id"], actor_id=str(task["actor_id"]),
            status=task["status"], progress=normalize_progress("suite_transfer", task),
        )

    def _deliver_outbox(self) -> None:
        """Flush new receipts, then repair a quarantined head this row can prove."""
        flush_task_outbox(self.db_path)
        for item in summarize_task_outbox(self.db_path).get("conflicts") or []:
            self.repair_outbox_conflict(
                seq=int(item["seq"]),
                expected_reason=str(item.get("conflict_reason") or ""),
            )

    def repair_outbox_conflict(self, *, seq: int, expected_reason: str) -> bool:
        """Redeliver one quarantined suite receipt after its domain row is verified.

        The receipt itself is not edited. A reason that does not match the
        quarantine is refused. The transfer is delivered only while the stored
        row still records the same committed status, identity and a real
        execution generation; a creation that never reached execution stays
        quarantined instead of being forced through.
        """
        reason = str(expected_reason or "").strip()
        if not reason:
            return False
        row = quarantined_outbox_head(self.db_path, seq=seq, expected_reason=reason)
        if row is None or row["kind"] != "suite_transfer":
            return False
        with sqlite_transaction(self._connect()) as connection:
            stored = self._decode(
                connection.execute(
                    """SELECT payload_json, execution_generation, fence_token
                       FROM suite_tasks WHERE task_id=? AND owner_id=?""",
                    (str(row["task_id"]), str(row["owner_id"])),
                ).fetchone()
            )
        if (
            stored is None
            or str(stored.get("status") or "") != str(row["status"])
            or str(stored.get("owner_id") or "") != str(row["owner_id"] or "")
            or str(stored.get("actor_id") or "") != str(row["actor_id"] or "")
            or int(stored.get("execution_generation") or 0) < 1
        ):
            return False
        registry = bound_task_registry()
        if registry is None:
            return False
        durable_id = idempotency_key("suite_transfer", row["task_id"], owner_id=row["owner_id"])
        record = registry.get(durable_id, owner_id=row["owner_id"])
        if record is None or record.actor_id != row["actor_id"]:
            return False
        target = str(row["status"])
        if record.status != target and not validate_transition("suite_transfer", record.status, target):
            return False
        return reconcile_task_outbox_conflict(self.db_path, seq=int(seq), expected_reason=reason)

    def get(self, task_id: str, owner_id: str) -> dict[str, Any] | None:
        with sqlite_transaction(self._connect()) as connection:
            row = connection.execute(
                """SELECT payload_json, execution_generation, fence_token FROM suite_tasks
                   WHERE task_id=? AND owner_id=?""",
                (task_id, owner_id),
            ).fetchone()
        return self._decode(row)

    def list_active(self) -> list[dict[str, Any]]:
        placeholders = ",".join("?" for _ in self.ACTIVE_STATES)
        with sqlite_transaction(self._connect()) as connection:
            rows = connection.execute(
                f"""SELECT payload_json, execution_generation, fence_token FROM suite_tasks
                    WHERE status IN ({placeholders}) ORDER BY created_at""",
                tuple(sorted(self.ACTIVE_STATES)),
            ).fetchall()
        return [self._decode(row) or {} for row in rows]

    def find_active_download(self, archive_path: str) -> dict[str, Any] | None:
        for task in self.list_active():
            if task.get("kind") == "download" and task.get(
                "archive_path"
            ) == archive_path:
                return task
        return None

    def delete_finished_before(self, cutoff: float) -> int:
        terminal = tuple(sorted(SUITE_TRANSFER.terminal))
        placeholders = ",".join("?" for _ in terminal)
        with sqlite_transaction(self._connect()) as connection:
            cursor = connection.execute(
                f"""DELETE FROM suite_tasks
                   WHERE status IN ({placeholders})
                     AND updated_at < ?""",
                (*terminal, float(cutoff)),
            )
        return int(cursor.rowcount)


logger = logging.getLogger(__name__)

_SUITE_TASK_TTL = 3600
MAX_SUITE_ARCHIVE_BYTES = 50 * 1024 * 1024 * 1024
_last_suite_cleanup = 0.0


def _recovery_lease() -> str:
    """This process's identity as the holder of a row's recovery lease."""
    return f"{os.getpid()}:{process_start_token(os.getpid())}"


def public_suite_task(task: dict[str, Any]) -> dict[str, Any]:
    """Client-facing projection of one transfer row: no fence credential.

    ``fence_token`` authorizes side effects against the shared registry and
    must never leave the server; the status endpoints project through this
    before responding.
    """
    return {key: value for key, value in task.items() if key != "fence_token"}


def update_suite_task(task_id: str, *, generation: int, **updates):
    store = runtime.suite_task_store
    if store is None:
        return None
    return store.update(task_id, expected_generation=generation, **updates)


def commit_downloaded_archive(
    task_id: str,
    archive_path: str,
    *,
    generation: int,
    filename: str,
    store: SuiteTaskStore | None = None,
) -> bool:
    """Publish completion only for the current generation and a readable archive."""
    task_store = store if store is not None else runtime.suite_task_store
    if task_store is None or not task_store.holds(task_id, generation):
        return False
    if not is_complete_archive_file(archive_path):
        task_store.update(
            task_id,
            expected_generation=generation,
            status="error",
            error="Downloaded archive could not be read",
            retryable=False,
        )
        return False
    updated = task_store.update(
        task_id,
        expected_generation=generation,
        status="completed",
        progress=100,
        downloaded_size=os.path.getsize(archive_path),
        archive_path=archive_path,
        speed_bps=0,
        message=f"Download complete: {filename}",
    )
    return bool(
        updated
        and updated.get("status") == "completed"
        and int(updated.get("execution_generation") or 0) == int(generation)
    )


def _suite_archive_snapshot(store: SuiteTaskStore, task_id: str) -> tuple[str, int] | None:
    with sqlite_transaction(store._connect()) as connection:
        row = connection.execute(
            "SELECT status, execution_generation FROM suite_tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
    if row is None:
        return None
    return str(row["status"]), int(row["execution_generation"])


def reconcile_downloaded_archive(archive_path: str) -> bool:
    """Resolve a crashed download publication before the next read or publish.

    A readable archive is the surviving artifact: drop its backup. Anything
    else restores the previous archive and parks the interrupted bytes at
    ``.part``. Returns True when the visible archive was rolled back.
    """
    part_path = archive_path + ".part"
    has_backup = os.path.lexists(backup_path(part_path))
    has_marker = os.path.lexists(pending_path(part_path))
    if not has_backup and not has_marker:
        return False
    accepted = is_complete_archive_file(archive_path)
    reconcile_published_file(
        part_path,
        archive_path,
        committed=accepted,
        readable=is_complete_archive_file,
    )
    return not accepted


def publish_downloaded_archive(
    task_id: str,
    archive_path: str,
    *,
    generation: int,
    filename: str,
    store: SuiteTaskStore | None = None,
) -> bool:
    """Put the downloaded part in place only when this generation commits it.

    A rejected commit restores the previous archive and leaves the part file
    where the downloader can resume. A changed generation does not count as
    this attempt's commit.
    """
    task_store = store if store is not None else runtime.suite_task_store
    if task_store is None:
        return False
    reconcile_downloaded_archive(archive_path)
    part_path = archive_path + ".part"
    if not os.path.isfile(part_path):
        return False

    def commit() -> bool:
        return commit_downloaded_archive(
            task_id,
            archive_path,
            generation=generation,
            filename=filename,
            store=task_store,
        )

    def committed() -> bool | None:
        snapshot = _suite_archive_snapshot(task_store, task_id)
        if snapshot is None:
            return None
        status, current = snapshot
        if current != int(generation):
            return False
        return status == "completed"

    try:
        return publish_file(
            part_path, archive_path, commit=commit, committed=committed,
            authorize=lambda: task_store.holds(task_id, generation),
        )
    except ValueError:
        return False


def _single_suite_segment(name: str) -> bool:
    return bool(name) and name not in {".", ".."} and os.path.basename(name) == name


def _recorded_extract_stage(stage_dir: str, extract_dir: str) -> bool:
    """A stage path may be reconciled only when this task recorded it inside the extract root."""
    if (
        not stage_dir
        or not extract_dir
        or os.path.islink(stage_dir)
        or os.path.islink(extract_dir)
    ):
        return False
    stage_name = os.path.basename(os.path.normpath(stage_dir))
    if not stage_name.startswith(".suite-stage-"):
        return False
    try:
        root = os.path.realpath(extract_dir)
        parent = os.path.realpath(os.path.dirname(os.path.normpath(stage_dir)))
    except OSError:
        return False
    return os.path.isdir(root) and parent == root


def restore_interrupted_extract(stage_dir: str, extract_dir: str, target_dir_name: str) -> str:
    """Settle a crashed extract publication and remove its stage directory.

    Returns ``restored`` when an in-flight swap was rolled back, ``cleared``
    when only an unfinished stage was removed, and ``kept`` when the recorded
    path was unsafe or the publication was ambiguous.
    """
    if not _recorded_extract_stage(stage_dir, extract_dir) or not _single_suite_segment(target_dir_name):
        return "kept"
    staged = os.path.join(stage_dir, target_dir_name)
    target = os.path.join(extract_dir, target_dir_name)
    had_sidecar = os.path.lexists(backup_path(staged)) or os.path.lexists(pending_path(staged))
    try:
        reconcile_published_directory(
            staged, target, committed=False, readable=os.path.isdir,
        )
    except OSError:
        logger.exception("suite extract publication left an ambiguous tree at %s", target)
        return "kept"
    shutil.rmtree(stage_dir, ignore_errors=True)
    return "restored" if had_sidecar else "cleared"


def settle_failed_extract_publication(
    task_id: str,
    stage_dir: str,
    extract_dir: str,
    target_dir_name: str,
    *,
    generation: int,
    store: SuiteTaskStore | None = None,
) -> bool:
    """Settle an extract swap whose outcome an exception left unproven.

    ``publish_directory`` preserves the backup and pending marker when the
    durable commit cannot be decided — SQLite busy/full can raise on the
    completion write and again on the ledger read. This resolves that
    preserved state against the ledger: a committed row keeps the swapped-in
    tree and its sidecars are dropped; an uncommitted row restores the
    previous tree through :func:`restore_interrupted_extract`. An unreadable
    ledger keeps both the stage and the active row for restart reconciliation
    and returns False, so the caller writes no terminal state over an
    undecided visible tree and never deletes the only previous copy.
    """
    task_store = store if store is not None else runtime.suite_task_store
    if task_store is None:
        return False
    staged = os.path.join(stage_dir, target_dir_name)
    target = os.path.join(extract_dir, target_dir_name)
    try:
        snapshot = _suite_archive_snapshot(task_store, task_id)
    except (OSError, sqlite3.Error):
        return False
    if snapshot is None:
        return False
    status, current = snapshot
    if current != int(generation):
        return False
    try:
        if status == "completed":
            reconcile_published_directory(
                staged, target, committed=True, readable=os.path.isdir,
            )
            shutil.rmtree(stage_dir, ignore_errors=True)
            return True
        return restore_interrupted_extract(stage_dir, extract_dir, target_dir_name) != "kept"
    except OSError:
        return False


def publish_extracted_suite(
    task_id: str,
    staged: str,
    target: str,
    *,
    generation: int,
    result: dict[str, Any],
    store: SuiteTaskStore | None = None,
) -> bool:
    """Swap an extracted tree into place only when this generation commits it."""
    task_store = store if store is not None else runtime.suite_task_store
    if task_store is None:
        return False
    payload = {**result, "extracted_path": target}

    def commit() -> bool:
        updated = task_store.update(
            task_id,
            expected_generation=generation,
            status="completed",
            progress=100,
            **payload,
        )
        return bool(
            updated
            and updated.get("status") == "completed"
            and int(updated.get("execution_generation") or 0) == int(generation)
        )

    def committed() -> bool | None:
        snapshot = _suite_archive_snapshot(task_store, task_id)
        if snapshot is None:
            return None
        status, current = snapshot
        if current != int(generation):
            return False
        return status == "completed"

    try:
        return publish_directory(
            staged, target, commit=commit, committed=committed,
            authorize=lambda: task_store.holds(task_id, generation),
        )
    except ValueError:
        return False


def cleanup_old_suite_tasks():
    global _last_suite_cleanup
    store = runtime.suite_task_store
    if store is None:
        return
    now = time.time()
    if now - _last_suite_cleanup < 60:
        return
    _last_suite_cleanup = now
    store.delete_finished_before(now - _SUITE_TASK_TTL)


def schedule_suite_task(coroutine) -> asyncio.Task:
    task = asyncio.create_task(coroutine)
    runtime.global_state.background_tasks.add(task)
    task.add_done_callback(runtime.global_state.background_tasks.discard)
    return task


def _parse_curl_size(s: str) -> float:
    s = s.rstrip(",").lower()
    if s.endswith("g"):
        return float(s[:-1]) * 1024 ** 3
    if s.endswith("m"):
        return float(s[:-1]) * 1024 ** 2
    if s.endswith("k"):
        return float(s[:-1]) * 1024
    return float(s)


async def run_suite_download_task(task_id: str, url: str, archive_path: str, *, generation: int):
    part_path = archive_path + ".part"
    filename = os.path.basename(archive_path)
    # 禁止重定向，防止 Location 绕过 SSRF 地址校验。
    try:
        target = await asyncio.to_thread(_resolve_suite_download_target, url)
    except ValueError as exc:
        update_suite_task(
            task_id,
            generation=generation,
            status="error",
            error=f"Download target rejected: {exc}",
            retryable=False,
        )
        return
    # --fail：HTTP 4xx/5xx 时 curl 以 22 退出而不是把错误页 body 存成
    # “下载完成”的归档；--max-redirs 0 防止 Location 绕过 SSRF 校验。
    cmd = ["curl", "--proto", "=http,https", "--fail", "--max-redirs", "0", *_curl_resolve_arguments(target), "-C", "-", "--max-filesize", str(MAX_SUITE_ARCHIVE_BYTES), "--connect-timeout", "30", "--max-time", "7200", "--retry", "3", "--retry-delay", "5", "-o", part_path, target.url]
    started = update_suite_task(
        task_id, generation=generation, status="downloading", progress=0,
        message=f"Downloading: {filename}",
    )
    if (
        started is None
        or started.get("status") != "downloading"
        or int(started.get("execution_generation") or 0) != int(generation)
    ):
        return

    process = None
    try:
        process = await start_async_process(*cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        buffer = ""
        while True:
            chunk = await process.stderr.read(4096)
            if not chunk:
                break
            buffer += chunk.decode("utf-8", errors="ignore")
            if "\r" not in buffer and len(buffer) > 8192:
                buffer = buffer[-4096:]
            while "\r" in buffer:
                line, buffer = buffer.split("\r", 1)
                line = line.strip()
                if not line:
                    continue
                parts = line.split()
                if len(parts) >= 6:
                    try:
                        pct = float(parts[0])
                        total = _parse_curl_size(parts[1])
                        speed = _parse_curl_size(parts[-1])
                        downloaded = total * pct / 100
                        progress = pct if pct > 0 else 0
                        current = update_suite_task(
                            task_id, generation=generation, progress=min(progress, 99.0),
                            downloaded_size=int(downloaded), total_size=int(total), speed_bps=int(speed),
                        )
                        if (
                            current is None
                            or int(current.get("execution_generation") or 0) != int(generation)
                        ):
                            if process.returncode is None:
                                await terminate_process_tree(process, grace=0.1)
                            return
                    except (ValueError, ZeroDivisionError):
                        pass

        await process.wait()
        if process.returncode != 0:
            # curl exit 63 means --max-filesize was exceeded; discard that
            # oversized partial. Network failures retain .part so the next
            # task can actually resume via -C -.
            if process.returncode == 63 and os.path.exists(part_path):
                with contextlib.suppress(OSError):
                    os.remove(part_path)
            update_suite_task(
                task_id,
                generation=generation,
                status="error",
                progress=0,
                error=f"Download failed (exit code {process.returncode})",
                resumable=os.path.exists(part_path),
            )
            return

        if runtime.suite_task_store is None or not runtime.suite_task_store.holds(task_id, generation):
            return
        publish_downloaded_archive(
            task_id, archive_path, generation=generation, filename=filename,
        )
    except asyncio.CancelledError:
        if process and process.returncode is None:
            draining = asyncio.create_task(process.communicate())
            try:
                await terminate_process_tree(process)
            finally:
                await settle_reader_future(draining)
        update_suite_task(
            task_id,
            generation=generation,
            status="recovering",
            message="Download paused during Controller shutdown",
            resumable=os.path.exists(part_path),
        )
        raise
    except Exception as e:
        if process and process.returncode is None:
            draining = asyncio.create_task(process.communicate())
            try:
                await terminate_process_tree(process, grace=0.1)
            finally:
                await settle_reader_future(draining)
        # 任务 error 会随任务状态接口回传给所有者：原文只进日志。
        logger.error(f"[Suite Download] Failed: {e}", exc_info=True)
        update_suite_task(
            task_id, generation=generation, status="error", error="套件下载失败（详见服务端日志）"
        )


def _extract_archive_with_progress(
    archive_path: str,
    extract_dir: str,
    target_dir_name: str,
    task_id: str | None = None,
    progress_callback=None,
) -> dict:
    return extract_archive_local_with_progress(
        archive_path,
        extract_dir,
        target_dir_name,
        task_id,
        progress_callback or update_suite_task,
    )


async def run_suite_extract_task(
    task_id: str, archive_path: str, extract_dir: str, target_dir_name: str, *, generation: int,
):
    def publish(current_task_id: str, **updates: Any) -> dict[str, Any] | None:
        return update_suite_task(current_task_id, generation=generation, **updates)

    # An omitted directory name still has one visible suite directory. Members
    # written straight into the suites root cannot be rolled back.
    resolved_name = target_dir_name or sanitize_suite_dir_name(
        "", derive_suite_dir_name_from_archive(archive_path),
    )

    async def extract_and_settle():
        try:
            if not _single_suite_segment(resolved_name) or os.path.islink(extract_dir):
                publish(task_id, status="error", error="Suite extract directory is not available")
                return
            if not os.path.isdir(extract_dir):
                if os.path.lexists(extract_dir):
                    publish(task_id, status="error", error="Suite extract directory is not a directory")
                    return
                parent = os.path.dirname(os.path.abspath(extract_dir))
                if os.path.islink(parent) or not os.path.isdir(parent):
                    publish(task_id, status="error", error="Suite extract directory is not available")
                    return
                os.makedirs(extract_dir, mode=0o755)
            staged_parent = tempfile.mkdtemp(prefix=".suite-stage-", dir=extract_dir)
            settled = True
            try:
                recorded = publish(
                    task_id,
                    status="extracting",
                    progress=0,
                    message="Extracting...",
                    stage_dir=staged_parent,
                    target_dir_name=resolved_name,
                )
                if not recorded or recorded.get("stage_dir") != staged_parent:
                    return
                result = await asyncio.to_thread(
                    _extract_archive_with_progress,
                    archive_path, staged_parent, resolved_name, task_id, publish)
                try:
                    publish_extracted_suite(
                        task_id,
                        os.path.join(staged_parent, resolved_name),
                        os.path.join(extract_dir, resolved_name),
                        generation=generation,
                        result=result,
                    )
                except Exception:
                    # The completion write can fail (SQLite busy/full) together
                    # with the ledger read, leaving the swap unproven while the
                    # stage backup holds the only previous tree. Settle against
                    # the ledger first; while it stays unreadable, keep the
                    # stage and the active row for restart reconciliation
                    # instead of deleting the previous tree or closing the row.
                    settled = settle_failed_extract_publication(
                        task_id, staged_parent, extract_dir, resolved_name,
                        generation=generation,
                    )
                    if not settled:
                        logger.exception(
                            "suite extract publication left an unsettled swap at %s",
                            extract_dir,
                        )
                        return
                    raise
            finally:
                if settled:
                    shutil.rmtree(staged_parent, ignore_errors=True)
        except Exception as e:
            logger.error(f"[Suite Extract] Failed: {e}")
            publish(task_id, status="error", error=f"Extraction failed: {e!s}")

    # The archive worker writes to the destination from a thread. Shutdown
    # must drain both the worker and its terminal transaction before the
    # Controller releases ownership; cancelling to_thread alone cannot stop it.
    await run_owned_task(extract_and_settle())
