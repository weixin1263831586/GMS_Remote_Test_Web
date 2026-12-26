"""Account-scoped submission receipts and process-safe creation guards."""

from __future__ import annotations

import hashlib
import json
import re
from contextlib import contextmanager

from foundation.proc.sync import release_sync_lock, try_acquire_sync_lock
from foundation.web.error_model import ApiError


JOB_REQUEST_LOCK_STRIPES = 256


def request_fingerprint(payload: dict) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ClusterJobRequestRepositoryMixin:
    @contextmanager
    def job_request_guard(self, owner_id: str, key: str | None):
        """Serialize one key across Web processes; process exit releases the lock.

        A separate file lock avoids holding a SQLite write transaction across
        device claims and command commits. See ADR 0016.
        """
        if key is None:
            yield
            return
        if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", key):
            raise ApiError.malformed_request("Idempotency-Key must contain 1–128 ASCII letters, digits, or ._:-")
        lock_dir = self.db_path.parent / f".{self.db_path.name}.job-requests"
        lock_dir.mkdir(parents=True, exist_ok=True)
        digest = request_fingerprint({"owner_id": owner_id, "key": key})
        # Stable stripes bound inode growth without ever unlinking a live lock.
        lock_name = f"stripe-{int(digest, 16) % JOB_REQUEST_LOCK_STRIPES:03d}"
        descriptor = try_acquire_sync_lock(lock_dir / lock_name)
        if descriptor is None:
            raise ApiError.conflict(
                "Job submission is busy",
                next_actions=[{"action": "Retry with the same Idempotency-Key"}],
            )
        try:
            yield
        finally:
            release_sync_lock(descriptor)

    def find_job_request(self, owner_id: str, key: str, fingerprint: str) -> dict | None:
        with self.connect() as conn:
            receipt = conn.execute(
                "SELECT job_id,request_hash FROM cluster_job_requests WHERE owner_id=? AND request_key=?",
                (owner_id, key),
            ).fetchone()
        if receipt is None:
            return None
        if receipt["request_hash"] != fingerprint:
            raise ApiError.conflict("Idempotency-Key was already used with a different job request")
        job = self.get_job(receipt["job_id"])
        if job is None:
            raise ApiError.conflict("The job created by this Idempotency-Key has been deleted")
        return job

    def replay_job_command(self, job: dict) -> dict | None:
        with self.connect() as conn:
            row = conn.execute(
                """SELECT id FROM cluster_commands WHERE job_id=? AND attempt_id=?
                   AND command_type='start_test' ORDER BY created_at LIMIT 1""",
                (job["id"], job["current_attempt_id"]),
            ).fetchone()
            attempt = conn.execute(
                "SELECT attempt_number FROM cluster_job_attempts WHERE id=?", (job["current_attempt_id"],),
            ).fetchone()
        if row and job["status"] != "assigned":
            return self.get_command(row["id"])
        # dispatching 且无 start 命令 = "Job+回执已提交、派发命令未写"
        # 的崩溃窗口（attach 命令前 Controller 退出，命令行不存在）。
        # 与 assigned 一样允许 initial 恢复：重放请求据此补派发，
        # 而不是返回 None 让重试者拿到 deduplicated 却永不执行。
        if job["status"] not in {"assigned", "dispatching"} or not attempt \
                or attempt["attempt_number"] != 1:
            return self.get_command(row["id"]) if row else None
        # Resume only the initial job/command commit gap. Later attempts and
        # terminal states are owned by the lifecycle, not submission retries.
        data = job.get("request") or {}
        lease_generations = {
            lease["device_id"]: lease["generation"]
            for lease in job.get("leases") or [] if lease["status"] == "active"
        }
        worker_id = job["assigned_worker_id"]
        requested_keys = {
            value if value.startswith(f"{worker_id}:") else f"{worker_id}:{value}"
            for value in (str(item).strip() for item in data.get("devices") or []) if value
        }
        fenced = bool(requested_keys) and requested_keys.issubset(lease_generations)
        for device in self._claim_devices(job["assigned_worker_id"], data.get("devices") or []):
            key = device["device_key"]
            claim = self.claims.active_claim(key)
            if (not claim or claim["source_id"] != f"job:{job['id']}"
                    or claim["owner_id"] != job["owner_id"]
                    or (key in lease_generations and claim["generation"] != lease_generations[key])):
                fenced = False
                break
        if not fenced:
            compensated = self.compensate_failed_dispatch(
                job["id"], ValueError("device claim was lost before dispatch"),
                attempt_id=job["current_attempt_id"],
            )
            if not compensated:
                current = self.get_job(job["id"])
                if current and (current["status"] != job["status"]
                                or current["current_attempt_id"] != job["current_attempt_id"]):
                    return self.replay_job_command(current)
            raise ApiError.conflict(
                "The original job lost its device claim before dispatch",
                details={"job_id": job["id"]},
                next_actions=[{"action": "Inspect the failed job before submitting a new request"}],
            )
        try:
            if row:
                command = self.get_command(row["id"])
                if command is None:
                    raise ValueError("the original start command is missing")
                self.attach_command_to_job(job["id"], command)
                self.sync_job_from_command(command)
                return command
            return self.dispatch_job_start_command(
                job, argv=data["argv"], execution_spec=data.get("execution_spec"),
                env=data.get("env") or {}, devices=data.get("devices") or [],
            )
        except Exception as exc:
            compensated = self.compensate_failed_dispatch(job["id"], exc, attempt_id=job["current_attempt_id"])
            raise ApiError.dependency_unavailable(
                "Could not queue the original job" if compensated else
                "Original job delivery is unconfirmed; device claims remain held",
                details={"job_id": job["id"], "dispatch_uncertain": not compensated},
                next_actions=[{"action": "Inspect the original job and reuse the same Idempotency-Key",
                               "path": f"/api/cluster/jobs/{job['id']}"}],
            ) from exc
