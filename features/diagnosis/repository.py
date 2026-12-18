"""Owner/actor-scoped diagnostic results.

A completed row stores the diagnosis returned to the caller. Reuse reads that
same payload. A database whose columns are not this schema is recreated: the
module has no compatibility promise for earlier receipt shapes.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from foundation.database import connect_readonly, connect_sqlite
from foundation.task_lifecycle import (
    TaskKindContract,
    TaskPhase,
    TaskScope,
    idempotency_key,
    register_task_kind,
    validate_transition,
)
from foundation.task_mirror import (
    bound_task_registry,
    ensure_task_outbox,
    flush_task_outbox,
    reconcile_task_outbox_conflict,
    register_task_outbox_path,
    stage_task_mirror,
    summarize_task_outbox,
)
from foundation.timestamps import elapsed_seconds, utc_iso


logger = logging.getLogger(__name__)
register_task_outbox_path("diagnosis/runs.sqlite3")

SCHEMA_VERSION = 2
_bound_repository: DiagnosisRepository | None = None
_V1_RUN_COLUMNS = (
    "diagnosis_id", "owner_id", "actor_id", "report_id", "subject_type", "subject_id",
    "status", "created_at", "finished_at", "input_fingerprint", "evidence_revision", "result_json",
)
_RUN_COLUMNS = (
    *_V1_RUN_COLUMNS,
    "generation",
)

# ``interrupted`` is a run whose executor stopped responding while its stage
# checkpoints were still complete: a later executor can take it over and keep
# the evidence it already collected. ``failed`` stays terminal because nothing
# was left to resume from.
DIAGNOSIS = register_task_kind(TaskKindContract(
    kind="diagnosis",
    transitions={
        "running": {"completed", "failed", "cancelled", "interrupted"},
        "interrupted": {"running", "failed", "cancelled"},
    },
    phases={"running": TaskPhase.RUNNING, "interrupted": TaskPhase.UNKNOWN,
            "completed": TaskPhase.SUCCEEDED, "failed": TaskPhase.FAILED,
            "cancelled": TaskPhase.CANCELLED},
    terminal=frozenset({"completed", "failed", "cancelled"}),
    resumable=frozenset({"interrupted"}),
    cancellable=frozenset({"running", "interrupted"}),
    scope=TaskScope.ACCOUNT,
))


def _stored_result(result_json: str | None) -> dict[str, Any]:
    try:
        stored = json.loads(result_json or "{}")
    except (TypeError, ValueError):
        return {}
    return stored if isinstance(stored, dict) else {}


def _recorded_reclaim_bridge(run: dict[str, Any], current: str, target: str) -> str | None:
    """Return the reclaim step only when this row already recorded it.

    Completing an interrupted run is illegal. Reclaim is the only writer that
    advances generation, and it returns the run to running before a later
    finish. Generation 1 never reclaimed, so that completion stays quarantined.
    """
    if current != "interrupted" or target != "completed":
        return None
    try:
        generation = int(run.get("generation") or 1)
    except (TypeError, ValueError):
        return None
    if generation < 2:
        return None
    if (
        validate_transition("diagnosis", "interrupted", "running")
        and validate_transition("diagnosis", "running", "completed")
    ):
        return "running"
    return None


def has_resumable_checkpoint(result_json: str | None) -> bool:
    """Whether an interrupted run recorded a stage a later executor can reuse."""
    return bool(_stored_result(result_json).get("stages"))


def _cancel_requested(result_json: str | None) -> bool:
    return _stored_result(result_json).get("cancel_requested") is True


def _cancelled_result_json(raw_json: str | None) -> str:
    """Keep stages and the original request time when the stop is confirmed."""
    stored = _stored_result(raw_json)
    stored["cancel_requested"] = True
    stored.setdefault("cancel_requested_at", utc_iso())
    stored["cancelled_at"] = utc_iso()
    return json.dumps(stored, ensure_ascii=False)


def _recent_enough(finished_at: str | None, max_age_seconds: float) -> bool:
    if not finished_at:
        return False
    age = elapsed_seconds(str(finished_at))
    return age is not None and 0 <= age <= max_age_seconds


def bind_diagnosis_repository(repository: DiagnosisRepository | None) -> None:
    """Install the process-wide receipt store. Tests pass None to detach it."""
    global _bound_repository
    _bound_repository = repository


def bound_diagnosis_repository() -> DiagnosisRepository | None:
    return _bound_repository


class DiagnosisRepository:
    def __init__(self, path: Path, *, lease_seconds: int = 180, initialize: bool = True):
        if lease_seconds <= 0:
            raise ValueError("Positive diagnosis lease required")
        self.lease_seconds = lease_seconds
        self.path = path
        if initialize:
            self._initialize()

    @staticmethod
    def _create_tables(conn: sqlite3.Connection) -> None:
        conn.execute("""CREATE TABLE diagnosis_runs (
            diagnosis_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL,
            actor_id TEXT NOT NULL, report_id TEXT NOT NULL,
            subject_type TEXT NOT NULL, subject_id TEXT NOT NULL,
            status TEXT NOT NULL, created_at TEXT NOT NULL,
            finished_at TEXT, input_fingerprint TEXT NOT NULL DEFAULT '',
            evidence_revision TEXT NOT NULL DEFAULT '',
            result_json TEXT NOT NULL DEFAULT '{}',
            generation INTEGER NOT NULL DEFAULT 1
        )""")
        conn.execute("""CREATE INDEX diagnosis_runs_reuse
            ON diagnosis_runs(owner_id, actor_id, subject_type, input_fingerprint, evidence_revision)""")
        conn.execute("""CREATE TABLE diagnosis_leases (
            diagnosis_id TEXT PRIMARY KEY REFERENCES diagnosis_runs(diagnosis_id) ON DELETE CASCADE,
            expires_at INTEGER NOT NULL
        )""")

    def _initialize(self) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path.parent.chmod(0o700)
        with connect_sqlite(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            user_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            existing = [row["name"] for row in conn.execute("PRAGMA table_info(diagnosis_runs)")]
            if not existing:
                self._create_tables(conn)
            elif user_version == 0 and existing != list(_V1_RUN_COLUMNS) and existing != list(_RUN_COLUMNS):
                # An unversioned early-development shape cannot be migrated in
                # place. Recreating it here would delete diagnosis history,
                # execution leases and undelivered outbox receipts as a side
                # effect of a schema check, so initialization refuses instead
                # and an operator runs the explicit rebuild.
                raise RuntimeError(
                    "Incompatible unversioned diagnosis_runs schema: "
                    f"{existing}. Rebuild the diagnosis store explicitly with "
                    "DiagnosisRepository.rebuild(path) after archiving its data."
                )
            else:
                if existing == list(_V1_RUN_COLUMNS):
                    conn.execute("ALTER TABLE diagnosis_runs ADD COLUMN generation INTEGER NOT NULL DEFAULT 1")
                    existing = [row["name"] for row in conn.execute("PRAGMA table_info(diagnosis_runs)")]
                if existing != list(_RUN_COLUMNS):
                    raise RuntimeError(
                        f"Incompatible diagnosis_runs schema at user_version={user_version}: {existing}"
                    )
            ensure_task_outbox(conn)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @classmethod
    def rebuild(cls, path: Path, *, lease_seconds: int = 180) -> DiagnosisRepository:
        """Destructively recreate the diagnosis store, on explicit request only.

        Initialization never deletes execution records. This entry exists for the
        one-time rebuild of a pre-versioned database, and says so in its name so
        no schema check can reach it by accident.
        """
        path = Path(path)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.parent.chmod(0o700)
        with connect_sqlite(path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DROP TABLE IF EXISTS task_status_outbox")
            conn.execute("DROP TABLE IF EXISTS diagnosis_leases")
            conn.execute("DROP TABLE IF EXISTS diagnosis_runs")
            cls._create_tables(conn)
            ensure_task_outbox(conn)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        return cls(path, lease_seconds=lease_seconds, initialize=False)

    def begin(
        self, owner_id: str, actor_id: str, subject_id: str, *, subject_type: str = "report",
        input_fingerprint: str = "", evidence_revision: str = "",
    ) -> str:
        if not owner_id or not actor_id or not subject_id or not subject_type:
            raise ValueError("Diagnosis receipt requires owner, actor and subject")
        identifier = uuid.uuid4().hex
        report_id = subject_id if subject_type == "report" else ""
        with connect_sqlite(self.path) as conn:
            conn.execute(
                "INSERT INTO diagnosis_runs "
                "(diagnosis_id,owner_id,actor_id,report_id,subject_type,subject_id,status,created_at,"
                "input_fingerprint,evidence_revision) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (identifier, owner_id, actor_id, report_id, subject_type, subject_id, "running",
                 utc_iso(), input_fingerprint, evidence_revision),
            )
            conn.execute("INSERT INTO diagnosis_leases VALUES (?,CAST(strftime('%s','now') AS INTEGER)+?)",
                         (identifier, self.lease_seconds))
            stage_task_mirror(conn, "diagnosis", identifier, owner_id=owner_id, actor_id=actor_id, status="running")
        self._deliver_diagnosis_outbox()
        return identifier

    def renew(self, identifier: str, owner_id: str, actor_id: str, *, generation: int) -> bool:
        """Renew only the caller's live generation.

        The generation is required. A new run starts at generation 1, and the
        caller must pass the generation it holds.
        """
        with connect_sqlite(self.path) as conn:
            updated = conn.execute(
                "UPDATE diagnosis_leases SET expires_at=CAST(strftime('%s','now') AS INTEGER)+? "
                "WHERE diagnosis_id=? AND expires_at>CAST(strftime('%s','now') AS INTEGER) "
                "AND EXISTS (SELECT 1 FROM diagnosis_runs r WHERE r.diagnosis_id=diagnosis_leases.diagnosis_id "
                "AND r.owner_id=? AND r.actor_id=? AND r.generation=? AND r.status='running')",
                (self.lease_seconds, identifier, owner_id, actor_id, generation))
            return updated.rowcount == 1

    @staticmethod
    def _interrupted_result_json(raw_json: str | None, *, reason: str) -> str:
        try:
            stored = json.loads(raw_json or "{}")
        except (TypeError, ValueError):
            stored = {}
        if not isinstance(stored, dict) or not stored:
            return json.dumps({"reason": reason, "interrupted": True})
        return json.dumps(
            {
                **stored,
                "reason": reason,
                "interrupted": True,
                "interrupted_at": utc_iso(),
            },
            ensure_ascii=False,
        )

    def recover_expired(self) -> int:
        """Take expired leases away from their executor, keeping what it proved.

        A run whose checkpoints survived becomes ``interrupted`` so a later
        executor can continue from them. A run with nothing to resume from is
        closed as ``failed``: calling it resumable would promise evidence that
        was never collected. A run that already recorded a cancel request is
        closed as ``cancelled`` and is not resumed: the executor is gone, and
        the request is not the same thing as a failed analysis.
        """
        self._require_recovery_transitions()
        with connect_sqlite(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            cutoff = conn.execute("SELECT CAST(strftime('%s','now') AS INTEGER)").fetchone()[0]
            expired = conn.execute(
                "SELECT diagnosis_id,owner_id,actor_id,result_json FROM diagnosis_runs "
                "WHERE status='running' AND NOT EXISTS "
                "(SELECT 1 FROM diagnosis_leases l WHERE l.diagnosis_id=diagnosis_runs.diagnosis_id "
                "AND l.expires_at>?)", (cutoff,),
            ).fetchall()
            for row in expired:
                self._close_lost_run(conn, row, reason="lease_expired")
            conn.execute("DELETE FROM diagnosis_leases WHERE diagnosis_id IN "
                         "(SELECT diagnosis_id FROM diagnosis_runs WHERE status!='running')")
        # This periodic entry retries pending deliveries even when no leases expired.
        self._deliver_diagnosis_outbox()
        return len(expired)

    def reclaim(self, identifier: str, owner_id: str, actor_id: str) -> dict[str, Any]:
        """Take over an interrupted run and return the checkpoints it kept.

        Only the account that owns the run and the principal that opened it may
        continue it: the work, the evidence revisions and the conclusion stay
        attributed to the same two identities. The reclaim issues a new
        execution generation, so the previous executor can no longer write.
        """
        with connect_sqlite(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT owner_id,actor_id,status,result_json,generation FROM diagnosis_runs "
                "WHERE diagnosis_id=?",
                (identifier,),
            ).fetchone()
            if row is None:
                raise ValueError("Diagnosis receipt not found")
            if (str(row["owner_id"]), str(row["actor_id"])) != (owner_id, actor_id):
                raise ValueError("Diagnosis receipt belongs to another principal")
            if row["status"] != "interrupted":
                raise ValueError("Only an interrupted diagnosis can be reclaimed")
            stored = json.loads(row["result_json"] or "{}")
            generation = int(row["generation"] or 1) + 1
            conn.execute(
                "UPDATE diagnosis_runs SET status='running',finished_at=NULL,generation=? "
                "WHERE diagnosis_id=? AND status='interrupted'",
                (generation, identifier),
            )
            conn.execute(
                "INSERT INTO diagnosis_leases VALUES (?,CAST(strftime('%s','now') AS INTEGER)+?) "
                "ON CONFLICT(diagnosis_id) DO UPDATE SET expires_at=excluded.expires_at",
                (identifier, self.lease_seconds),
            )
            stage_task_mirror(conn, "diagnosis", identifier, owner_id=owner_id,
                              actor_id=actor_id, status="running")
        self._deliver_diagnosis_outbox()
        return {
            "diagnosis_id": identifier,
            "generation": generation,
            "stages": dict(stored.get("stages") or {}) if isinstance(stored, dict) else {},
        }

    def open_or_reclaim(
        self, owner_id: str, actor_id: str, subject_id: str, *, subject_type: str = "report",
        input_fingerprint: str = "", evidence_revision: str = "",
    ) -> dict[str, Any]:
        """Continue the interrupted run for this evidence, or open generation 1.

        A matching interrupted receipt is the same diagnosis. Reclaiming it
        issues the next generation, so the executor that lost the lease cannot
        renew, checkpoint, finish, or project that run. A missed reclaim (the
        run was taken between the lookup and the write) opens a new receipt
        instead of failing the caller.
        """
        existing = self.latest_interrupted_checkpoints(
            owner_id, actor_id, input_fingerprint, evidence_revision,
            # An ad hoc input has a new proposed subject ID on each request.
            subject_type=subject_type, subject_id=None if subject_type == "report_input" else subject_id,
        )
        if existing is not None:
            try:
                return self.reclaim(str(existing["diagnosis_id"]), owner_id, actor_id)
            except ValueError:
                logger.info(
                    "diagnosis reclaim missed %s; opening a new run",
                    existing.get("diagnosis_id"),
                )
        identifier = self.begin(
            owner_id, actor_id, subject_id, subject_type=subject_type,
            input_fingerprint=input_fingerprint, evidence_revision=evidence_revision,
        )
        return {"diagnosis_id": identifier, "generation": 1, "stages": {}}

    @staticmethod
    def _require_recovery_transitions() -> None:
        if not validate_transition("diagnosis", "running", "failed"):
            raise RuntimeError("Diagnosis recovery transition is not registered")
        if not validate_transition("diagnosis", "running", "interrupted"):
            raise RuntimeError("Diagnosis interrupt transition is not registered")
        if not validate_transition("diagnosis", "running", "cancelled"):
            raise RuntimeError("Diagnosis cancel transition is not registered")

    @staticmethod
    def _recovery_target(result_json: str | None) -> str:
        if _cancel_requested(result_json):
            return "cancelled"
        return "interrupted" if has_resumable_checkpoint(result_json) else "failed"

    def _close_lost_run(self, conn: sqlite3.Connection, row: sqlite3.Row, *, reason: str) -> None:
        """Close a run whose executor is gone without dropping its checkpoints."""
        target = self._recovery_target(row["result_json"])
        if target == "cancelled":
            payload = _cancelled_result_json(row["result_json"])
            finished_at = utc_iso()
        else:
            payload = self._interrupted_result_json(row["result_json"], reason=reason)
            finished_at = None if target == "interrupted" else utc_iso()
        conn.execute(
            "UPDATE diagnosis_runs SET status=?,finished_at=?,result_json=? "
            "WHERE diagnosis_id=? AND status='running'",
            (target, finished_at, payload, row["diagnosis_id"]),
        )
        stage_task_mirror(
            conn, "diagnosis", row["diagnosis_id"], owner_id=row["owner_id"],
            actor_id=row["actor_id"], status=target,
        )

    def record_observation(
        self, owner_id: str, actor_id: str, subject_type: str, subject_id: str, *,
        fingerprint: str, evidence_revision: str, result: dict,
    ) -> str:
        """Store one completed non-model receipt and return its id.

        Device-log stops and similar observations are not diagnosis plans.
        They still use this table so reuse can see the evidence revision.
        """
        if not isinstance(result, dict) or not fingerprint or not evidence_revision:
            raise ValueError("Observation receipt requires a result, fingerprint and evidence revision")
        identifier = self.begin(
            owner_id, actor_id, subject_id, subject_type=subject_type,
            input_fingerprint=fingerprint, evidence_revision=evidence_revision,
        )
        self.finish(identifier, owner_id, actor_id, "completed", result, generation=1)
        return identifier

    def request_cancel(self, identifier: str, owner_id: str, actor_id: str, *, generation: int) -> dict[str, Any]:
        """Record a cancel request without treating the run as stopped.

        Status, lease, and stage checkpoints stay as they are. Repeating the
        request keeps the first timestamp. A stale generation cannot mark the
        generation that currently holds the lease, and nothing is projected
        to the task outbox until the stop is confirmed.
        """
        with connect_sqlite(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT r.result_json FROM diagnosis_runs r "
                "WHERE r.diagnosis_id=? AND r.owner_id=? AND r.actor_id=? AND r.generation=? "
                "AND r.status='running' AND EXISTS ("
                "SELECT 1 FROM diagnosis_leases l WHERE l.diagnosis_id=r.diagnosis_id "
                "AND l.expires_at>CAST(strftime('%s','now') AS INTEGER))",
                (identifier, owner_id, actor_id, generation),
            ).fetchone()
            if row is None:
                raise ValueError("Diagnosis receipt not running, not owned, stale generation, or lease expired")
            stored = _stored_result(row["result_json"])
            if stored.get("cancel_requested") is not True:
                stored["cancel_requested"] = True
                stored["cancel_requested_at"] = utc_iso()
                conn.execute(
                    "UPDATE diagnosis_runs SET result_json=? "
                    "WHERE diagnosis_id=? AND generation=? AND status='running'",
                    (json.dumps(stored, ensure_ascii=False), identifier, generation),
                )
            return stored

    def confirm_cancel(self, identifier: str, owner_id: str, actor_id: str, *, generation: int) -> None:
        """Commit ``cancelled`` only after a request and after this executor stopped.

        Stored stages stay in the receipt. Confirming an already cancelled
        request is a no-op, so a retry cannot replace the caller's
        ``CancelledError``. ``finish`` cannot skip the request.
        """
        if not validate_transition("diagnosis", "running", "cancelled"):
            raise ValueError("Invalid diagnosis transition")
        with connect_sqlite(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT owner_id,actor_id,status,result_json,generation FROM diagnosis_runs WHERE diagnosis_id=?",
                (identifier,),
            ).fetchone()
            if row is None:
                raise ValueError("Diagnosis receipt not found")
            if (str(row["owner_id"]), str(row["actor_id"])) != (owner_id, actor_id):
                raise ValueError("Diagnosis receipt belongs to another principal")
            stored = _stored_result(row["result_json"])
            if row["status"] == "cancelled" and stored.get("cancel_requested") is True:
                return
            if row["status"] != "running" or int(row["generation"] or 1) != int(generation):
                raise ValueError("Diagnosis receipt not running, not owned, stale generation, or lease expired")
            if stored.get("cancel_requested") is not True:
                raise ValueError("Diagnosis cancel was not requested")
            lease = conn.execute(
                "SELECT 1 FROM diagnosis_leases WHERE diagnosis_id=? "
                "AND expires_at>CAST(strftime('%s','now') AS INTEGER)",
                (identifier,),
            ).fetchone()
            if lease is None:
                raise ValueError("Diagnosis receipt not running, not owned, stale generation, or lease expired")
            stored["cancelled_at"] = utc_iso()
            updated = conn.execute(
                "UPDATE diagnosis_runs SET status='cancelled',finished_at=?,result_json=? "
                "WHERE diagnosis_id=? AND owner_id=? AND actor_id=? AND generation=? AND status='running'",
                (
                    utc_iso(), json.dumps(stored, ensure_ascii=False),
                    identifier, owner_id, actor_id, generation,
                ),
            )
            if updated.rowcount != 1:
                raise ValueError("Diagnosis receipt not running, not owned, stale generation, or lease expired")
            conn.execute("DELETE FROM diagnosis_leases WHERE diagnosis_id=?", (identifier,))
            stage_task_mirror(
                conn, "diagnosis", identifier, owner_id=owner_id, actor_id=actor_id, status="cancelled",
            )
        self._deliver_diagnosis_outbox()

    def finish(
        self, identifier: str, owner_id: str, actor_id: str, status: str, result: dict,
        *, generation: int,
    ) -> None:
        if status == "cancelled":
            raise ValueError("Diagnosis cancel requires a persisted request and a confirmed stop")
        if not validate_transition("diagnosis", "running", status):
            raise ValueError("Invalid diagnosis transition")
        payload = json.dumps(result, ensure_ascii=False)
        with connect_sqlite(self.path) as conn:
            updated = conn.execute("UPDATE diagnosis_runs SET status=?,finished_at=?,result_json=? "
                                   "WHERE diagnosis_id=? AND owner_id=? AND actor_id=? AND generation=? AND status='running' "
                                   "AND EXISTS (SELECT 1 FROM diagnosis_leases l WHERE l.diagnosis_id=diagnosis_runs.diagnosis_id "
                                   "AND l.expires_at>CAST(strftime('%s','now') AS INTEGER))",
                                   (status, utc_iso(), payload, identifier, owner_id, actor_id, generation))
            if updated.rowcount != 1:
                raise ValueError("Diagnosis receipt not running, not owned, stale generation, or lease expired")
            conn.execute("DELETE FROM diagnosis_leases WHERE diagnosis_id=?", (identifier,))
            stage_task_mirror(conn, "diagnosis", identifier, owner_id=owner_id, actor_id=actor_id, status=status)
        self._deliver_diagnosis_outbox()

    def record_stage(
        self,
        identifier: str,
        owner_id: str,
        actor_id: str,
        stage: str,
        checkpoint: dict | None = None,
        *, generation: int,
    ) -> dict:
        """Persist a stage only under the caller\'s live execution generation."""
        stage_name = str(stage or "").strip()
        if not stage_name:
            raise ValueError("Diagnosis stage name is required")
        with connect_sqlite(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT r.result_json FROM diagnosis_runs r "
                "WHERE r.diagnosis_id=? AND r.owner_id=? AND r.actor_id=? AND r.generation=? AND r.status='running' "
                "AND EXISTS (SELECT 1 FROM diagnosis_leases l WHERE l.diagnosis_id=r.diagnosis_id "
                "AND l.expires_at>CAST(strftime('%s','now') AS INTEGER))",
                (identifier, owner_id, actor_id, generation),
            ).fetchone()
            if row is None:
                raise ValueError("Diagnosis receipt not running, not owned, stale generation, or lease expired")
            stored = json.loads(row["result_json"] or "{}")
            if not isinstance(stored, dict):
                stored = {}
            stages = dict(stored.get("stages") or {})
            stages[stage_name] = {
                "recorded_at": utc_iso(),
                **dict(checkpoint or {}),
            }
            stored["current_stage"] = stage_name
            stored["stages"] = stages
            conn.execute(
                "UPDATE diagnosis_runs SET result_json=? WHERE diagnosis_id=? AND generation=? AND status='running'",
                (json.dumps(stored, ensure_ascii=False), identifier, generation),
            )
            return stored

    def reconcile_interrupted(self) -> int:
        """Called at Controller startup under the exclusive data-root lock.

        A run that already stored stage checkpoints becomes ``interrupted`` so
        the same owner and actor can reclaim it. A run with nothing to resume
        from is closed as ``failed``. The outbox status matches that row.
        """
        self._require_recovery_transitions()
        with connect_sqlite(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            interrupted = conn.execute(
                "SELECT diagnosis_id,owner_id,actor_id,result_json FROM diagnosis_runs WHERE status='running'"
            ).fetchall()
            for row in interrupted:
                self._close_lost_run(conn, row, reason="controller_restart")
            conn.execute("DELETE FROM diagnosis_leases")
        self._deliver_diagnosis_outbox()
        return len(interrupted)

    def latest_interrupted_checkpoints(
        self,
        owner_id: str,
        actor_id: str,
        fingerprint: str,
        evidence_revision: str,
        *,
        subject_type: str = "report",
        subject_id: str | None = None,
    ) -> dict | None:
        """Return saved stage checkpoints from the newest matching interrupted run."""
        if not owner_id or not actor_id or not fingerprint or not evidence_revision:
            return None
        subject_predicate = " AND subject_id=?" if subject_id is not None else ""
        parameters = [owner_id, actor_id, subject_type, fingerprint, evidence_revision]
        if subject_id is not None:
            parameters.append(subject_id)
        with connect_readonly(self.path) as conn:
            rows = conn.execute(
                "SELECT diagnosis_id,generation,result_json FROM diagnosis_runs "
                "WHERE owner_id=? AND actor_id=? AND subject_type=? "
                "AND status='interrupted' AND input_fingerprint=? AND evidence_revision=?"
                + subject_predicate + " ORDER BY created_at DESC LIMIT 10",
                parameters,
            ).fetchall()
        for row in rows:
            try:
                stored = json.loads(row["result_json"] or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(stored, dict) and stored.get("interrupted") and isinstance(stored.get("stages"), dict):
                return {
                    "diagnosis_id": row["diagnosis_id"],
                    "generation": int(row["generation"] or 1),
                    "current_stage": stored.get("current_stage", ""),
                    "stages": stored["stages"],
                }
        return None

    def find_reusable(
        self, owner_id: str, actor_id: str, fingerprint: str, evidence_revision: str, *,
        subject_type: str = "report", subject_id: str | None = None,
        max_age_seconds: float | None = None,
    ) -> dict | None:
        """Return a completed diagnosis when the read predicate and evidence still match.

        ``get`` and reuse both require the same owner and actor. An empty
        evidence revision means the caller could not prove the evidence is
        unchanged. A payload without ``read_model`` is not a diagnosis result.
        """
        if not owner_id or not actor_id or not fingerprint or not evidence_revision:
            return None
        subject_predicate = " AND subject_id=?" if subject_id is not None else ""
        parameters = [owner_id, actor_id, subject_type, fingerprint, evidence_revision]
        if subject_id is not None:
            parameters.append(subject_id)
        with connect_readonly(self.path) as conn:
            rows = conn.execute(
                "SELECT * FROM diagnosis_runs WHERE owner_id=? AND actor_id=? AND subject_type=? "
                "AND status='completed' AND input_fingerprint=? AND evidence_revision=? "
                + subject_predicate + " ORDER BY finished_at DESC LIMIT 20",
                parameters,
            ).fetchall()
        for row in rows:
            record = dict(row)
            result = json.loads(record.pop("result_json") or "{}")
            if not isinstance(result, dict) or not isinstance(result.get("read_model"), dict):
                continue
            if max_age_seconds is not None and not _recent_enough(record.get("finished_at"), max_age_seconds):
                continue
            record["result"] = result
            record["historical"] = True
            record["reused"] = True
            return record
        return None

    def _deliver_diagnosis_outbox(self) -> None:
        """Flush new receipts, then repair a head this run can prove."""
        flush_task_outbox(self.path)
        for item in summarize_task_outbox(self.path).get("conflicts") or []:
            if item.get("kind") != "diagnosis":
                continue
            self.repair_outbox_conflict(
                seq=int(item["seq"]),
                expected_reason=str(item.get("conflict_reason") or ""),
            )

    def repair_outbox_conflict(self, *, seq: int, expected_reason: str) -> bool:
        """Redeliver one quarantined diagnosis receipt after its cause is proven.

        The receipt is not edited. A reason that does not match the quarantine
        is refused. An interrupted run becomes completed in the registry only
        when this row's generation shows it was reclaimed back to running.
        """
        reason = str(expected_reason or "").strip()
        if not reason:
            return False
        with connect_readonly(self.path) as conn:
            row = conn.execute(
                """SELECT o.seq, o.kind, o.task_id, o.owner_id, o.actor_id, o.status
                   FROM task_status_outbox o
                   WHERE o.seq=? AND o.conflict_reason=?
                     AND NOT EXISTS (
                         SELECT 1 FROM task_status_outbox prior
                         WHERE prior.kind=o.kind AND prior.task_id=o.task_id
                           AND prior.owner_id=o.owner_id AND prior.seq<o.seq
                     )""",
                (int(seq), reason),
            ).fetchone()
        if row is None or row["kind"] != "diagnosis":
            return False
        run = self.get(str(row["task_id"]), str(row["owner_id"]), str(row["actor_id"]))
        if run is None or run.get("status") != row["status"]:
            return False
        registry = bound_task_registry()
        if registry is None:
            return False
        durable_id = idempotency_key("diagnosis", row["task_id"], owner_id=row["owner_id"])
        record = registry.get(durable_id, owner_id=row["owner_id"])
        if record is None or record.actor_id != row["actor_id"]:
            return False
        target = str(row["status"])
        if record.status != target and not validate_transition("diagnosis", record.status, target):
            bridge = _recorded_reclaim_bridge(run, record.status, target)
            if bridge is None:
                return False
            registry.project_committed_state(durable_id, owner_id=row["owner_id"], status=bridge)
        return reconcile_task_outbox_conflict(self.path, seq=int(seq), expected_reason=reason)

    def get(self, identifier: str, owner_id: str, actor_id: str) -> dict | None:
        with connect_readonly(self.path) as conn:
            row = conn.execute("SELECT * FROM diagnosis_runs WHERE diagnosis_id=? AND owner_id=? AND actor_id=?",
                               (identifier, owner_id, actor_id)).fetchone()
        if row is None:
            return None
        record = dict(row)
        record["result"] = json.loads(record.pop("result_json"))
        record["historical"] = True
        return record


def record_diagnosis_observation(
    owner_id: str,
    actor_id: str,
    subject_type: str,
    subject_id: str,
    *,
    fingerprint: str,
    evidence_revision: str,
    result: dict[str, Any],
    context_label: str = "",
    repository: DiagnosisRepository | None = None,
) -> str | None:
    """Best-effort write of one non-model observation receipt to the diagnosis store."""
    import logging

    try:
        target_repo = repository if repository is not None else bound_diagnosis_repository()
        if target_repo is None:
            return None
        owner = str(owner_id or "").strip()
        actor = str(actor_id or "").strip()
        subject = str(subject_id or "").strip()
        revision = str(evidence_revision or "").strip()
        fp = str(fingerprint or "").strip()
        if not owner or not actor or not subject or not revision or not fp:
            return None
        return target_repo.record_observation(
            owner, actor, subject_type, subject,
            fingerprint=fp, evidence_revision=revision, result=result,
        )
    except Exception:
        logging.getLogger(__name__).exception(
            "%s receipt was not stored for %s", context_label or subject_type, subject_id,
        )
        return None
