"""Owner/actor-scoped durable diagnostic receipts, without raw evidence duplication."""
from __future__ import annotations

import json
import uuid
from datetime import datetime
from pathlib import Path

from foundation.database import connect_readonly, connect_sqlite
from foundation.task_lifecycle import TaskKindContract, TaskPhase, register_task_kind, validate_transition
from foundation.timestamps import utc_iso


DIAGNOSIS = register_task_kind(TaskKindContract(
    kind="diagnosis",
    transitions={"running": {"completed", "failed", "cancelled"}},
    phases={"running": TaskPhase.RUNNING, "completed": TaskPhase.SUCCEEDED,
            "failed": TaskPhase.FAILED, "cancelled": TaskPhase.CANCELLED},
    terminal=frozenset({"completed", "failed", "cancelled"}),
    cancellable=frozenset({"running"}), owner_required=True,
))


def _recent_enough(finished_at: str | None, max_age_seconds: float) -> bool:
    """True when ``finished_at`` is newer than the caller's reuse window."""
    if not finished_at:
        return False
    try:
        finished = datetime.fromisoformat(str(finished_at).replace("Z", "+00:00"))
    except ValueError:
        return False
    now = datetime.now(finished.tzinfo) if finished.tzinfo else datetime.now()
    return (now - finished).total_seconds() <= max_age_seconds


class DiagnosisRepository:
    def __init__(self, path: Path, *, lease_seconds: int = 180, initialize: bool = True):
        if lease_seconds <= 0:
            raise ValueError("Positive diagnosis lease required")
        self.lease_seconds = lease_seconds
        self.path = path
        if initialize:
            self._initialize()

    def _initialize(self) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path.parent.chmod(0o700)
        with connect_sqlite(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("""CREATE TABLE IF NOT EXISTS diagnosis_runs (
                diagnosis_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL,
                actor_id TEXT NOT NULL, report_id TEXT NOT NULL,
                status TEXT NOT NULL, created_at TEXT NOT NULL,
                finished_at TEXT, result_json TEXT NOT NULL DEFAULT '{}'
            )""")
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(diagnosis_runs)")}
            if "subject_type" not in columns:
                conn.execute("ALTER TABLE diagnosis_runs ADD COLUMN subject_type TEXT NOT NULL DEFAULT 'report'")
            if "subject_id" not in columns:
                conn.execute("ALTER TABLE diagnosis_runs ADD COLUMN subject_id TEXT NOT NULL DEFAULT ''")
                conn.execute("UPDATE diagnosis_runs SET subject_id=report_id")
            if "input_fingerprint" not in columns:
                conn.execute("ALTER TABLE diagnosis_runs ADD COLUMN input_fingerprint TEXT NOT NULL DEFAULT ''")
                conn.execute("CREATE INDEX IF NOT EXISTS diagnosis_runs_fingerprint "
                             "ON diagnosis_runs(owner_id, subject_type, input_fingerprint)")
            conn.execute("""CREATE TABLE IF NOT EXISTS diagnosis_leases (
                diagnosis_id TEXT PRIMARY KEY REFERENCES diagnosis_runs(diagnosis_id) ON DELETE CASCADE,
                expires_at INTEGER NOT NULL
            )""")

    def begin(
        self, owner_id: str, actor_id: str, subject_id: str, *, subject_type: str = "report",
        input_fingerprint: str = "",
    ) -> str:
        if not owner_id or not actor_id or not subject_id or not subject_type:
            raise ValueError("Diagnosis receipt requires owner, actor and subject")
        identifier = uuid.uuid4().hex
        report_id = subject_id if subject_type == "report" else ""
        with connect_sqlite(self.path) as conn:
            conn.execute("INSERT INTO diagnosis_runs "
                         "(diagnosis_id,owner_id,actor_id,report_id,subject_type,subject_id,status,created_at,"
                         "input_fingerprint) VALUES (?,?,?,?,?,?,?,?,?)",
                         (identifier, owner_id, actor_id, report_id, subject_type, subject_id, "running",
                          utc_iso(), input_fingerprint))
            conn.execute("INSERT INTO diagnosis_leases VALUES (?,CAST(strftime('%s','now') AS INTEGER)+?)",
                         (identifier, self.lease_seconds))
        return identifier

    def renew(self, identifier: str, owner_id: str, actor_id: str) -> bool:
        """Renew only a live lease belonging to the original actor."""
        with connect_sqlite(self.path) as conn:
            updated = conn.execute(
                "UPDATE diagnosis_leases SET expires_at=CAST(strftime('%s','now') AS INTEGER)+? "
                "WHERE diagnosis_id=? AND expires_at>CAST(strftime('%s','now') AS INTEGER) "
                "AND EXISTS (SELECT 1 FROM diagnosis_runs r WHERE r.diagnosis_id=diagnosis_leases.diagnosis_id "
                "AND r.owner_id=? AND r.actor_id=? AND r.status='running')",
                (self.lease_seconds, identifier, owner_id, actor_id))
            return updated.rowcount == 1

    def recover_expired(self) -> int:
        """Record expired leases as interrupted, without resubmitting model calls."""
        with connect_sqlite(self.path) as conn:
            updated = conn.execute(
                "UPDATE diagnosis_runs SET status='failed',finished_at=?,result_json=? "
                "WHERE status='running' AND diagnosis_id IN "
                "(SELECT diagnosis_id FROM diagnosis_leases WHERE expires_at<=CAST(strftime('%s','now') AS INTEGER))",
                (utc_iso(), json.dumps({"reason": "lease_expired", "interrupted": True})))
            conn.execute("DELETE FROM diagnosis_leases WHERE diagnosis_id IN "
                         "(SELECT diagnosis_id FROM diagnosis_runs WHERE status!='running')")
            return updated.rowcount

    def finish(self, identifier: str, owner_id: str, actor_id: str, status: str, result: dict) -> None:
        if not validate_transition("diagnosis", "running", status):
            raise ValueError("Invalid diagnosis transition")
        payload = json.dumps(result, ensure_ascii=False)
        with connect_sqlite(self.path) as conn:
            updated = conn.execute("UPDATE diagnosis_runs SET status=?,finished_at=?,result_json=? "
                                   "WHERE diagnosis_id=? AND owner_id=? AND actor_id=? AND status='running' "
                                   "AND EXISTS (SELECT 1 FROM diagnosis_leases l WHERE l.diagnosis_id=diagnosis_runs.diagnosis_id "
                                   "AND l.expires_at>CAST(strftime('%s','now') AS INTEGER))",
                                   (status, utc_iso(), payload, identifier, owner_id, actor_id))
            if updated.rowcount != 1:
                raise ValueError("Diagnosis receipt not running, not owned, or lease expired")
            conn.execute("DELETE FROM diagnosis_leases WHERE diagnosis_id=?", (identifier,))

    def reconcile_interrupted(self) -> int:
        """Called at Controller startup under the exclusive data-root lock.

        No diagnosis is resumed: the evidence providers and model invocation
        belonged to the previous process. Preserve completed receipts.
        """
        if not validate_transition("diagnosis", "running", "failed"):
            raise RuntimeError("Diagnosis recovery transition is not registered")
        with connect_sqlite(self.path) as conn:
            result = conn.execute(
                "UPDATE diagnosis_runs SET status='failed',finished_at=?,result_json=? "
                "WHERE status='running'",
                (utc_iso(), json.dumps({"reason": "controller_restart", "interrupted": True})),
            )
            conn.execute("DELETE FROM diagnosis_leases")
            return result.rowcount

    def find_reusable(
        self, owner_id: str, actor_id: str, fingerprint: str, *, subject_type: str = "report",
        max_age_seconds: float | None = None,
    ) -> dict | None:
        """Return this owner's completed diagnosis for the same input fingerprint.

        Evidence is only reused inside the same authorization boundary: the
        query is scoped to the owner (and the actor that ran it), only a
        ``completed`` receipt is a candidate, an interrupted/failed receipt is
        never returned, and ``max_age_seconds`` lets a caller refuse stale
        evidence. ``report_input`` receipts (free-form failure text) are kept
        actor-scoped because the actor is the only principal that supplied it.
        """
        clauses = ["owner_id=?", "status='completed'", "subject_type=?"]
        parameters: list[object] = [owner_id, subject_type]
        if subject_type == "report_input":
            clauses.append("actor_id=?")
            parameters.append(actor_id)
        if max_age_seconds is not None:
            clauses.append("finished_at IS NOT NULL")
        with connect_readonly(self.path) as conn:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(diagnosis_runs)")}
            if "input_fingerprint" not in columns:
                return None
            clauses.append("input_fingerprint=?")
            parameters.append(fingerprint)
            rows = conn.execute(
                f"SELECT * FROM diagnosis_runs WHERE {' AND '.join(clauses)} "
                "ORDER BY finished_at DESC LIMIT 20",
                parameters,
            ).fetchall()
        for row in rows:
            record = dict(row)
            record["result"] = json.loads(record.pop("result_json") or "{}")
            if max_age_seconds is not None and not _recent_enough(record.get("finished_at"), max_age_seconds):
                continue
            record["historical"] = True
            record["reused"] = True
            return record
        return None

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
