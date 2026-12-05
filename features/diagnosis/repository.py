"""Owner/actor-scoped durable diagnostic receipts, without raw evidence duplication."""
from __future__ import annotations

import json
import uuid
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


class DiagnosisRepository:
    def __init__(self, path: Path, *, lease_seconds: int = 180):
        if lease_seconds <= 0:
            raise ValueError("Positive diagnosis lease required")
        self.lease_seconds = lease_seconds
        self.path = path
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.parent.chmod(0o700)
        with connect_sqlite(path) as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS diagnosis_runs (
                diagnosis_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL,
                actor_id TEXT NOT NULL, report_id TEXT NOT NULL,
                status TEXT NOT NULL, created_at TEXT NOT NULL,
                finished_at TEXT, result_json TEXT NOT NULL DEFAULT '{}'
            )""")
            conn.execute("""CREATE TABLE IF NOT EXISTS diagnosis_leases (
                diagnosis_id TEXT PRIMARY KEY REFERENCES diagnosis_runs(diagnosis_id) ON DELETE CASCADE,
                expires_at INTEGER NOT NULL
            )""")

    def begin(self, owner_id: str, actor_id: str, report_id: str) -> str:
        if not owner_id or not actor_id or not report_id:
            raise ValueError("Diagnosis receipt requires owner, actor and report")
        identifier = uuid.uuid4().hex
        with connect_sqlite(self.path) as conn:
            conn.execute("INSERT INTO diagnosis_runs "
                         "(diagnosis_id,owner_id,actor_id,report_id,status,created_at) "
                         "VALUES (?,?,?,?,?,?)",
                         (identifier, owner_id, actor_id, report_id, "running", utc_iso()))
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

    def recover_expired(self, owner_id: str, actor_id: str) -> int:
        """Record expired leases as interrupted, without resubmitting model calls."""
        with connect_sqlite(self.path) as conn:
            updated = conn.execute(
                "UPDATE diagnosis_runs SET status='failed',finished_at=?,result_json=? "
                "WHERE owner_id=? AND actor_id=? AND status='running' AND diagnosis_id IN "
                "(SELECT diagnosis_id FROM diagnosis_leases WHERE expires_at<=CAST(strftime('%s','now') AS INTEGER))",
                (utc_iso(), json.dumps({"reason": "lease_expired", "interrupted": True}), owner_id, actor_id))
            conn.execute("DELETE FROM diagnosis_leases WHERE diagnosis_id IN "
                         "(SELECT diagnosis_id FROM diagnosis_runs WHERE owner_id=? AND actor_id=? AND status!='running')",
                         (owner_id, actor_id))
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

    def get(self, identifier: str, owner_id: str, actor_id: str) -> dict | None:
        self.recover_expired(owner_id, actor_id)
        with connect_readonly(self.path) as conn:
            row = conn.execute("SELECT * FROM diagnosis_runs WHERE diagnosis_id=? AND owner_id=? AND actor_id=?",
                               (identifier, owner_id, actor_id)).fetchone()
        if row is None:
            return None
        record = dict(row)
        record["result"] = json.loads(record.pop("result_json"))
        record["historical"] = True
        return record
