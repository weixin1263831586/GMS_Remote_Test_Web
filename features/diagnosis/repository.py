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
    def __init__(self, path: Path):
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

    def begin(self, owner_id: str, actor_id: str, report_id: str) -> str:
        if not owner_id or not actor_id or not report_id:
            raise ValueError("Diagnosis receipt requires owner, actor and report")
        identifier = uuid.uuid4().hex
        with connect_sqlite(self.path) as conn:
            conn.execute("INSERT INTO diagnosis_runs "
                         "(diagnosis_id,owner_id,actor_id,report_id,status,created_at) "
                         "VALUES (?,?,?,?,?,?)",
                         (identifier, owner_id, actor_id, report_id, "running", utc_iso()))
        return identifier

    def finish(self, identifier: str, owner_id: str, actor_id: str, status: str, result: dict) -> None:
        if not validate_transition("diagnosis", "running", status):
            raise ValueError("Invalid diagnosis transition")
        payload = json.dumps(result, ensure_ascii=False)
        with connect_sqlite(self.path) as conn:
            updated = conn.execute("UPDATE diagnosis_runs SET status=?,finished_at=?,result_json=? "
                                   "WHERE diagnosis_id=? AND owner_id=? AND actor_id=? AND status='running'",
                                   (status, utc_iso(), payload, identifier, owner_id, actor_id))
            if updated.rowcount != 1:
                raise ValueError("Diagnosis receipt not running or not owned")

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
            return result.rowcount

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
