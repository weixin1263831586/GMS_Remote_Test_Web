"""State transitions, correlation ids, and durable Cluster timelines."""

from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any

from foundation.remote_execution import device_result_unconfirmed
from foundation.task_mirror import stage_task_mirror
from foundation.timestamps import utc_iso

from ..state_machine import InvalidJobTransitionError, validate_job_transition


logger = logging.getLogger(__name__)
_TERMINAL_JOB_STATUSES = frozenset({"completed", "failed", "cancelled"})


class ClusterObservabilityRepositoryMixin:
    @staticmethod
    def _append_timeline_conn(
        conn: sqlite3.Connection,
        *,
        event_type: str,
        source: str,
        message: str,
        job_id: str = "",
        attempt_id: str = "",
        trace_id: str = "",
        operation_id: str = "",
        worker_id: str = "",
        level: str = "info",
        from_state: str = "",
        to_state: str = "",
        payload: dict[str, Any] | None = None,
    ) -> None:
        conn.execute(
            """INSERT INTO cluster_timeline_events
               (job_id,attempt_id,trace_id,operation_id,worker_id,event_type,
                source,level,from_state,to_state,message,payload_json,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                job_id,
                attempt_id,
                trace_id,
                operation_id,
                worker_id,
                event_type,
                source,
                level,
                from_state,
                to_state,
                message,
                json.dumps(payload or {}, ensure_ascii=False, separators=(",", ":")),
                utc_iso(),
            ),
        )

    def list_timeline(
        self,
        *,
        job_id: str = "",
        worker_id: str = "",
        trace_id: str = "",
        after: int = 0,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        where = ["id>?"]
        params: list[Any] = [max(0, int(after or 0))]
        if job_id:
            where.append("job_id=?")
            params.append(job_id)
        if worker_id:
            where.append("worker_id=?")
            params.append(worker_id)
        if trace_id:
            where.append("trace_id=?")
            params.append(trace_id)
        params.append(max(1, min(int(limit or 500), 2000)))
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM cluster_timeline_events WHERE {' AND '.join(where)} "
                "ORDER BY id LIMIT ?",
                params,
            ).fetchall()
        events = []
        for row in rows:
            event = dict(row)
            try:
                event["payload"] = json.loads(event.pop("payload_json") or "{}")
            except json.JSONDecodeError:
                event["payload"] = {}
            events.append(event)
        return events

    def _transition_job_conn(
        self,
        conn: sqlite3.Connection,
        job_id: str,
        to_status: str,
        *,
        source: str,
        message: str,
        error: str = "",
        operation_id: str = "",
        worker_id: str = "",
        payload: dict[str, Any] | None = None,
    ) -> bool:
        job = conn.execute(
            """SELECT status,current_attempt_id,trace_id,state_version,
                      assigned_worker_id,owner_id,actor_id FROM cluster_jobs WHERE id=?""",
            (job_id,),
        ).fetchone()
        if job is None:
            return False
        from_status = str(job["status"] or "")
        if from_status == to_status:
            return False
        validate_job_transition(from_status, to_status)
        now = utc_iso()
        terminal = to_status in {"completed", "failed", "cancelled"}
        cursor = conn.execute(
            """UPDATE cluster_jobs SET status=?,error=?,updated_at=?,
                      last_transition_at=?,state_version=state_version+1,
                      started_at=CASE WHEN ?='running' AND started_at='' THEN ? ELSE started_at END,
                      finished_at=CASE WHEN ? THEN ? ELSE finished_at END,
                      recovery_count=recovery_count+CASE
                          WHEN status='worker_lost' AND ?='running' THEN 1 ELSE 0 END
               WHERE id=? AND state_version=?""",
            (
                to_status,
                error,
                now,
                now,
                to_status,
                now,
                1 if terminal else 0,
                now,
                to_status,
                job_id,
                job["state_version"],
            ),
        )
        if cursor.rowcount != 1:
            return False
        self._append_timeline_conn(
            conn,
            job_id=job_id,
            attempt_id=job["current_attempt_id"],
            trace_id=job["trace_id"],
            operation_id=operation_id,
            worker_id=worker_id or job["assigned_worker_id"],
            event_type="job.transition",
            source=source,
            level="error" if to_status in {"failed", "worker_lost"} else "info",
            from_state=from_status,
            to_state=to_status,
            message=message,
            payload=payload,
        )
        stage_task_mirror(conn, "cluster_job", job_id, owner_id=job["owner_id"],
                          actor_id=job["actor_id"], status=to_status)
        return True

    @staticmethod
    def _abandoned_attempt_needs_review(conn: sqlite3.Connection, job_id: str, attempt_id: str) -> bool:
        attempt = conn.execute(
            "SELECT worker_job_id, result_json FROM cluster_job_attempts WHERE id=?", (attempt_id,),
        ).fetchone()
        start = conn.execute(
            """SELECT c.status,c.result_json,c.delivered_at,c.acknowledged_at,
                      EXISTS(SELECT 1 FROM cluster_timeline_events e
                             WHERE e.attempt_id=c.attempt_id AND e.event_type='command.delivered'
                               AND json_extract(e.payload_json,'$.command_id')=c.id) AS was_delivered
               FROM cluster_commands c WHERE c.job_id=? AND c.attempt_id=? AND c.command_type='start_test'
               ORDER BY c.created_at DESC LIMIT 1""", (job_id, attempt_id),
        ).fetchone()
        try:
            if start and start["status"] in _TERMINAL_JOB_STATUSES:
                return device_result_unconfirmed(json.loads(start["result_json"] or "{}"))
            if attempt and (attempt["worker_job_id"] or device_result_unconfirmed(json.loads(attempt["result_json"] or "{}"))):
                return True
        except (TypeError, ValueError):
            return True
        return bool(start and (start["delivered_at"] or start["acknowledged_at"] or start["was_delivered"]))

    def fail_abandoned_worker_lost_jobs(self, min_age_seconds: int = 3600) -> list[str]:
        """Fail ``worker_lost`` Cluster Jobs whose Worker never resumed them.

        ``worker_lost`` waits for the same Attempt to resume once the Worker
        reconnects.  A Worker that returns reports every persisted Attempt in
        its first heartbeat, so a Job still ``worker_lost`` long after the
        outage can never resume (the Worker lost it, or never received it).
        Close the job after the grace period. Dispatched attempts with no
        confirmed exit leave their physical claims for explicit review.
        """
        if min_age_seconds < 0:
            return []
        notified: list[tuple[str, str]] = []
        with self._lock, self.connect() as conn:
            rows = conn.execute(
                """SELECT id,owner_id,current_attempt_id FROM cluster_jobs
                   WHERE status='worker_lost' AND last_transition_at!=''
                     AND datetime(last_transition_at) <= datetime('now', ?)""",
                (f"-{int(min_age_seconds)} seconds",),
            ).fetchall()
            for row in rows:
                job_id = str(row["id"])
                error = "worker lost and did not reconnect in time"
                try:
                    transitioned = self._transition_job_conn(
                        conn,
                        job_id,
                        "failed",
                        source="controller-watchdog",
                        message=(
                            "Worker did not resume the lost Attempt in time; "
                            "failing the stale worker_lost Cluster Job"
                        ),
                        error=error,
                    )
                except InvalidJobTransitionError:
                    continue
                if not transitioned:
                    continue
                notified.append((job_id, str(row["owner_id"] or "")))
                now = utc_iso()
                attempt_id = str(row["current_attempt_id"] or "")
                if attempt_id:
                    conn.execute(
                        """UPDATE cluster_job_attempts SET status='failed',
                           finished_at=?, error=? WHERE id=?
                           AND status NOT IN ('completed','failed','cancelled')""",
                        (now, error, attempt_id),
                    )
                leases = conn.execute(
                    """SELECT device_id FROM device_leases
                       WHERE job_id=? AND status IN ('active','orphaned')""",
                    (job_id,),
                ).fetchall()
                conn.execute(
                    """UPDATE device_leases SET status='released',released_at=?
                       WHERE job_id=? AND status IN ('active','orphaned')""",
                    (now, job_id),
                )
                conn.executemany(
                    """UPDATE cluster_worker_devices SET state='available',updated_at=?
                       WHERE id=?""",
                    [(now, item["device_id"]) for item in leases],
                )
                held = [
                    (
                        str(item.get("device_key") or ""),
                        str(item.get("id") or ""),
                        int(item["generation"]),
                    )
                    for item in self.claims.list_by_source(f"job:{job_id}")
                    if item.get("owner_id") == str(row["owner_id"] or "")
                    and item.get("device_key") and item.get("id")
                    and item.get("generation") is not None
                ]
                if held and self._abandoned_attempt_needs_review(conn, job_id, attempt_id):
                    for device_key, lease_id, generation in held:
                        self.claims.mark_review_required(
                            f"job:{job_id}", lease_id=lease_id, generation=generation,
                            device_keys=[device_key], reason="Tradefed exit unconfirmed after Worker loss",
                        )
                elif held:
                    self.claims.release_source_if_current(
                        f"job:{job_id}", held, status="failed",
                    )
        # Mirror transition_job(): notify the owner's frontend after commit.
        if notified:
            from foundation.events import EVENT_JOB_TRANSITION, event_bus

            for job_id, owner_id in notified:
                if owner_id:
                    event_bus.emit(
                        EVENT_JOB_TRANSITION,
                        {
                            "job_id": job_id,
                            "status": "failed",
                            "worker_id": "",
                            "_target_client_id": owner_id,
                        },
                    )
        return [job_id for job_id, _ in notified]

    def transition_job(
        self,
        job_id: str,
        to_status: str,
        *,
        source: str = "controller",
        message: str = "",
        error: str = "",
        operation_id: str = "",
        worker_id: str = "",
        payload: dict[str, Any] | None = None,
    ) -> bool:
        with self._lock, self.connect() as conn:
            result = self._transition_job_conn(
                conn,
                job_id,
                to_status,
                source=source,
                message=message or f"Cluster Job entered {to_status}",
                error=error,
                operation_id=operation_id,
                worker_id=worker_id,
                payload=payload,
            )
        if result:
            from foundation.events import EVENT_JOB_TRANSITION, event_bus

            job = self.get_job(job_id) or {}
            if to_status in _TERMINAL_JOB_STATUSES:
                _record_cluster_job_receipt(job)
            owner_id = str(job.get("owner_id") or "")
            if owner_id:
                event_bus.emit(
                    EVENT_JOB_TRANSITION,
                    {
                        "job_id": job_id,
                        "status": to_status,
                        "worker_id": worker_id,
                        "_target_client_id": owner_id,
                    },
                )
        return result

    def validate_worker_session(
        self, worker_id: str, session_id: str = "", generation: int = 0
    ) -> bool:
        worker = self.get_worker(worker_id)
        if not worker:
            return False
        expected_session = str(worker.get("session_id") or "")
        expected_generation = int(worker.get("connection_generation") or 0)
        if not expected_session:
            return not session_id and not generation
        return (
            expected_session == str(session_id or "")
            and expected_generation == int(generation or 0)
        )


def _record_cluster_job_receipt(job: dict[str, Any]) -> None:
    """Best-effort diagnosis receipt after the job row has committed."""
    try:
        from features.diagnosis import bound_diagnosis_repository

        repository = bound_diagnosis_repository()
        if repository is None:
            return
        owner_id = str(job.get("owner_id") or "").strip()
        actor_id = str(job.get("actor_id") or "").strip()
        job_id = str(job.get("id") or "").strip()
        revision = str(job.get("state_version") or "").strip()
        if not owner_id or not actor_id or not job_id or not revision:
            return
        repository.record_observation(
            owner_id, actor_id, "cluster_job", job_id,
            fingerprint=job_id, evidence_revision=revision,
            result={
                "read_model": {
                    "kind": "cluster_job",
                    "job_id": job_id,
                    "status": job.get("status"),
                },
                "outcome": str(job.get("status") or ""),
            },
        )
    except Exception:
        logger.exception("Cluster job receipt was not stored for %s", job.get("id"))
