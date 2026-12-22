"""SQLite persistence for autonomous convergence sessions and iterations."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from .models import utc_now_iso


def initialize_convergence_schema(conn: sqlite3.Connection) -> None:
    """Create convergence tables in the automation SQLite database.

    Caller holds the process-safe schema write lock inside AutomationStore._init_schema.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS automation_convergence_sessions (
            id TEXT PRIMARY KEY,
            created_by TEXT NOT NULL,
            created_by_username TEXT NOT NULL DEFAULT '',
            name TEXT NOT NULL,
            status TEXT NOT NULL,
            base_run_id TEXT NOT NULL,
            latest_run_id TEXT NOT NULL DEFAULT '',
            latest_report_id TEXT NOT NULL DEFAULT '',
            policy_json TEXT NOT NULL DEFAULT '{}',
            baseline_failures_json TEXT NOT NULL DEFAULT '[]',
            current_failures_json TEXT NOT NULL DEFAULT '[]',
            failure_history_json TEXT NOT NULL DEFAULT '[]',
            flaky_cases_json TEXT NOT NULL DEFAULT '[]',
            active_patch_stack_json TEXT NOT NULL DEFAULT '[]',
            rolled_back_patches_json TEXT NOT NULL DEFAULT '[]',
            latest_clusters_json TEXT NOT NULL DEFAULT '[]',
            iteration_count INTEGER NOT NULL DEFAULT 0,
            stagnant_rounds INTEGER NOT NULL DEFAULT 0,
            consecutive_build_failures INTEGER NOT NULL DEFAULT 0,
            halt_reason TEXT NOT NULL DEFAULT '',
            version INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            finished_at TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS automation_convergence_iterations (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            iteration_index INTEGER NOT NULL,
            phase TEXT NOT NULL,
            status TEXT NOT NULL,
            run_id TEXT NOT NULL DEFAULT '',
            report_id TEXT NOT NULL DEFAULT '',
            verification_scope_json TEXT NOT NULL DEFAULT '{}',
            clusters_json TEXT NOT NULL DEFAULT '[]',
            patch_proposal_json TEXT NOT NULL DEFAULT '{}',
            diff_json TEXT NOT NULL DEFAULT '{}',
            decision TEXT NOT NULL DEFAULT '',
            proposed_by TEXT NOT NULL DEFAULT '',
            approved_by TEXT NOT NULL DEFAULT '',
            approved_at TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (session_id) REFERENCES automation_convergence_sessions(id)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_conv_sessions_owner ON automation_convergence_sessions(created_by, created_at DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_conv_sessions_status ON automation_convergence_sessions(status, updated_at DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_conv_iters_session ON automation_convergence_iterations(session_id, iteration_index ASC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_conv_iters_run ON automation_convergence_iterations(run_id)"
    )


def _json_loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class ConvergenceStore:
    """Thin SQLite store backed by AutomationStore's database."""

    def __init__(self, automation_store):
        self.store = automation_store

    @staticmethod
    def _decode_session(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        d = dict(row)
        return {
            "id": d["id"],
            "created_by": d["created_by"],
            "created_by_username": d.get("created_by_username", ""),
            "name": d["name"],
            "status": d["status"],
            "base_run_id": d["base_run_id"],
            "latest_run_id": d.get("latest_run_id", ""),
            "latest_report_id": d.get("latest_report_id", ""),
            "policy": _json_loads(d.get("policy_json"), {}),
            "baseline_failures": _json_loads(d.get("baseline_failures_json"), []),
            "current_failures": _json_loads(d.get("current_failures_json"), []),
            "failure_history": _json_loads(d.get("failure_history_json"), []),
            "flaky_cases": _json_loads(d.get("flaky_cases_json"), []),
            "active_patch_stack": _json_loads(d.get("active_patch_stack_json"), []),
            "rolled_back_patches": _json_loads(d.get("rolled_back_patches_json"), []),
            "latest_clusters": _json_loads(d.get("latest_clusters_json"), []),
            "iteration_count": int(d.get("iteration_count") or 0),
            "stagnant_rounds": int(d.get("stagnant_rounds") or 0),
            "consecutive_build_failures": int(d.get("consecutive_build_failures") or 0),
            "halt_reason": d.get("halt_reason", ""),
            "version": int(d.get("version") or 1),
            "created_at": d["created_at"],
            "updated_at": d["updated_at"],
            "finished_at": d.get("finished_at", ""),
        }

    @staticmethod
    def _decode_iteration(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        d = dict(row)
        return {
            "id": d["id"],
            "session_id": d["session_id"],
            "iteration_index": int(d.get("iteration_index") or 0),
            "phase": d["phase"],
            "status": d["status"],
            "run_id": d.get("run_id", ""),
            "report_id": d.get("report_id", ""),
            "verification_scope": _json_loads(d.get("verification_scope_json"), {}),
            "clusters": _json_loads(d.get("clusters_json"), []),
            "patch_proposal": _json_loads(d.get("patch_proposal_json"), {}),
            "diff": _json_loads(d.get("diff_json"), {}),
            "decision": d.get("decision", ""),
            "proposed_by": d.get("proposed_by", ""),
            "approved_by": d.get("approved_by", ""),
            "approved_at": d.get("approved_at", ""),
            "created_at": d["created_at"],
            "updated_at": d["updated_at"],
        }

    def create_session(self, session: dict[str, Any]) -> dict[str, Any]:
        now = session.get("created_at") or utc_now_iso()
        with self.store._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO automation_convergence_sessions (
                    id, created_by, created_by_username, name, status,
                    base_run_id, latest_run_id, latest_report_id,
                    policy_json, baseline_failures_json, current_failures_json,
                    failure_history_json, flaky_cases_json,
                    active_patch_stack_json, rolled_back_patches_json, latest_clusters_json,
                    iteration_count, stagnant_rounds, consecutive_build_failures,
                    halt_reason, version, created_at, updated_at, finished_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    session["id"],
                    session["created_by"],
                    session.get("created_by_username", ""),
                    session["name"],
                    session["status"],
                    session["base_run_id"],
                    session.get("latest_run_id", ""),
                    session.get("latest_report_id", ""),
                    _json_dumps(session.get("policy", {})),
                    _json_dumps(session.get("baseline_failures", [])),
                    _json_dumps(session.get("current_failures", [])),
                    _json_dumps(session.get("failure_history", [])),
                    _json_dumps(session.get("flaky_cases", [])),
                    _json_dumps(session.get("active_patch_stack", [])),
                    _json_dumps(session.get("rolled_back_patches", [])),
                    _json_dumps(session.get("latest_clusters", [])),
                    int(session.get("iteration_count", 0)),
                    int(session.get("stagnant_rounds", 0)),
                    int(session.get("consecutive_build_failures", 0)),
                    session.get("halt_reason", ""),
                    1,
                    now,
                    now,
                    session.get("finished_at", ""),
                ),
            )
            conn.commit()
        return self.get_session(session["id"])  # type: ignore[return-value]

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self.store._connect() as conn:
            row = conn.execute(
                "SELECT * FROM automation_convergence_sessions WHERE id=?",
                (session_id,),
            ).fetchone()
        return self._decode_session(row) if row else None

    def list_sessions(
        self,
        *,
        owner: str = "",
        status: str = "",
        active_only: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if owner:
            where.append("created_by=?")
            params.append(owner)
        if status:
            where.append("status=?")
            params.append(status)
        if active_only:
            where.append("status NOT IN ('converged', 'halted', 'cancelled')")
        sql = "SELECT * FROM automation_convergence_sessions"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 500)))
        with self.store._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._decode_session(r) for r in rows]

    def update_session(self, session_id: str, **fields: Any) -> dict[str, Any]:
        json_map = {
            "policy": "policy_json",
            "baseline_failures": "baseline_failures_json",
            "current_failures": "current_failures_json",
            "failure_history": "failure_history_json",
            "flaky_cases": "flaky_cases_json",
            "active_patch_stack": "active_patch_stack_json",
            "rolled_back_patches": "rolled_back_patches_json",
            "latest_clusters": "latest_clusters_json",
        }
        scalar_allowed = {
            "name",
            "status",
            "latest_run_id",
            "latest_report_id",
            "iteration_count",
            "stagnant_rounds",
            "consecutive_build_failures",
            "halt_reason",
            "finished_at",
        }
        assignments: list[str] = []
        params: list[Any] = []
        for key, value in fields.items():
            if key in json_map:
                assignments.append(f"{json_map[key]}=?")
                params.append(_json_dumps(value))
            elif key in scalar_allowed:
                assignments.append(f"{key}=?")
                params.append(value)
        if not assignments:
            existing = self.get_session(session_id)
            if existing is None:
                raise LookupError(f"Convergence session not found: {session_id}")
            return existing
        now = utc_now_iso()
        assignments.extend(["updated_at=?", "version=version+1"])
        params.extend([now, session_id])
        with self.store._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                f"UPDATE automation_convergence_sessions SET {', '.join(assignments)} WHERE id=?",
                params,
            )
            if cur.rowcount != 1:
                raise LookupError(f"Convergence session not found: {session_id}")
            conn.commit()
        return self.get_session(session_id)  # type: ignore[return-value]

    def create_iteration(self, iteration: dict[str, Any]) -> dict[str, Any]:
        now = iteration.get("created_at") or utc_now_iso()
        with self.store._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO automation_convergence_iterations (
                    id, session_id, iteration_index, phase, status,
                    run_id, report_id, verification_scope_json,
                    clusters_json, patch_proposal_json, diff_json,
                    decision, proposed_by, approved_by, approved_at,
                    created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    iteration["id"],
                    iteration["session_id"],
                    int(iteration["iteration_index"]),
                    iteration["phase"],
                    iteration["status"],
                    iteration.get("run_id", ""),
                    iteration.get("report_id", ""),
                    _json_dumps(iteration.get("verification_scope", {})),
                    _json_dumps(iteration.get("clusters", [])),
                    _json_dumps(iteration.get("patch_proposal", {})),
                    _json_dumps(iteration.get("diff", {})),
                    iteration.get("decision", ""),
                    iteration.get("proposed_by", ""),
                    iteration.get("approved_by", ""),
                    iteration.get("approved_at", ""),
                    now,
                    now,
                ),
            )
            conn.commit()
        return self.get_iteration(iteration["id"])  # type: ignore[return-value]

    def get_iteration(self, iteration_id: str) -> dict[str, Any] | None:
        with self.store._connect() as conn:
            row = conn.execute(
                "SELECT * FROM automation_convergence_iterations WHERE id=?",
                (iteration_id,),
            ).fetchone()
        return self._decode_iteration(row) if row else None

    def list_iterations(self, session_id: str) -> list[dict[str, Any]]:
        with self.store._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM automation_convergence_iterations WHERE session_id=? ORDER BY iteration_index ASC, created_at ASC",
                (session_id,),
            ).fetchall()
        return [self._decode_iteration(r) for r in rows]

    def update_iteration(self, iteration_id: str, **fields: Any) -> dict[str, Any]:
        json_map = {
            "verification_scope": "verification_scope_json",
            "clusters": "clusters_json",
            "patch_proposal": "patch_proposal_json",
            "diff": "diff_json",
        }
        scalar_allowed = {
            "phase",
            "status",
            "run_id",
            "report_id",
            "decision",
            "approved_by",
            "approved_at",
        }
        assignments: list[str] = []
        params: list[Any] = []
        for key, value in fields.items():
            if key in json_map:
                assignments.append(f"{json_map[key]}=?")
                params.append(_json_dumps(value))
            elif key in scalar_allowed:
                assignments.append(f"{key}=?")
                params.append(value)
        if not assignments:
            existing = self.get_iteration(iteration_id)
            if existing is None:
                raise LookupError(f"Convergence iteration not found: {iteration_id}")
            return existing
        now = utc_now_iso()
        assignments.append("updated_at=?")
        params.extend([now, iteration_id])
        with self.store._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                f"UPDATE automation_convergence_iterations SET {', '.join(assignments)} WHERE id=?",
                params,
            )
            if cur.rowcount != 1:
                raise LookupError(f"Convergence iteration not found: {iteration_id}")
            conn.commit()
        return self.get_iteration(iteration_id)  # type: ignore[return-value]
