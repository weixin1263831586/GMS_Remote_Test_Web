"""Idempotent Worker command delivery and Cluster Job synchronization."""

from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from datetime import timedelta
from typing import Any, TypedDict

from foundation.aoa_profile import MAX_AOA_OPERATION_SECONDS
from foundation.error_model import ApiError
from foundation.log_setup import request_correlation
from foundation.remote_execution import device_result_unconfirmed
from foundation.system_event_port import record_run_system_event
from foundation.task_mirror import stage_task_mirror
from foundation.timestamps import utc_iso, utc_now

from ..operation_guards import release_current_operation_claim, require_same_request
from ..state_machine import (
    DEVICE_COMMAND,
    HOST_COMMANDS,
    WORKER_HOST_COMMAND,
    InvalidJobTransitionError,
    command_ack_applies,
    command_owner_id,
    require_command_transition,
)


logger = logging.getLogger(__name__)


def command_automation_run_id(
    payload: dict[str, Any] | None, request_json: str = '', operation_id: str = '',
) -> str:
    """Resolve the automation run a Worker command belongs to, if any."""
    payload = payload if isinstance(payload, dict) else {}
    for key in ('automation_run_id', 'wifi_run_id'):
        value = str(payload.get(key) or '').strip()
        if value:
            return value
    if request_json:
        try:
            request = json.loads(request_json)
        except (TypeError, ValueError):
            request = {}
        if isinstance(request, dict):
            value = str(request.get('automation_run_id') or '').strip()
            if value:
                return value
    operation = str(operation_id or '')
    if operation.startswith('automation:'):
        parts = operation.split(':')
        candidate = parts[1] if len(parts) >= 2 else ''
        if candidate.startswith('ats_'):
            return candidate
    return ''


def _stop_exit_confirmed(result: Any) -> bool:
    """A stop receipt confirms exit only when the process result says so."""
    if not isinstance(result, dict):
        return False
    if device_result_unconfirmed(result):
        return False
    if result.get("stop_confirmed") is False:
        return False
    return (
        result.get("remote_confirmation") == "stop_confirmed"
        or result.get("stop_confirmed") is True
        or result.get("remote_exit_confirmed") is True
        or result.get("exit_code") is not None
    )

# A legal durable-local AOA/device operation finishes well inside the AOA
# budget (sequence ≤ MAX_TOTAL_RUNTIME_MS + wait_adb). A local row still
# "running" after this window is an orphan from a Controller restart.
STALE_LOCAL_DEVICE_ACTION_SECONDS = MAX_AOA_OPERATION_SECONDS + 120


class AoaDebugQueueEntry(TypedDict):
    sequence: int
    request_id: str
    command: str


class ClusterCommandRepositoryMixin:
    def get_command(self, command_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            return self._decode(conn.execute(
                "SELECT * FROM cluster_commands WHERE id=?", (command_id,)
            ).fetchone())

    def latest_image_command(self, worker_id: str, device_id: str) -> dict[str, Any] | None:
        """Latest image mutation, including failed and in-flight commands."""
        with self.connect() as conn:
            return self._decode(conn.execute(
                """SELECT c.* FROM cluster_commands c
                   WHERE c.worker_id=? AND c.command_type IN ('flash_firmware','flash_gsi')
                     AND EXISTS (SELECT 1 FROM json_each(c.payload_json, '$.devices') d WHERE d.value=?)
                   ORDER BY c.created_at DESC, c.rowid DESC LIMIT 1""",
                (worker_id, device_id),
            ).fetchone())

    def get_command_by_operation(
        self, worker_id: str, operation_id: str
    ) -> dict[str, Any] | None:
        """按 (worker_id, operation_id) 查既有命令（幂等重放的先读路径）。"""
        with self.connect() as conn:
            return self._decode(conn.execute(
                """SELECT * FROM cluster_commands
                   WHERE worker_id=? AND operation_id=?""",
                (worker_id, operation_id),
            ).fetchone())

    def command_owner(self, command_id: str) -> str:
        """Resource owner of one command, for its shared task record."""
        with self.connect() as conn:
            owner_id, _actor_id = self._command_identity_conn(conn, command_id)
            return owner_id

    def _command_identity_conn(self, conn, command_id: str) -> tuple[str, str]:
        row = conn.execute(
            """SELECT c.payload_json, c.job_id, c.actor_id, j.owner_id AS job_owner
               FROM cluster_commands c LEFT JOIN cluster_jobs j ON j.id=c.job_id
               WHERE c.id=?""",
            (command_id,),
        ).fetchone()
        if row is None:
            return "", ""
        return self._command_identity(row)

    def _stage_command_status_conn(self, conn, command_id: str, status: str) -> None:
        """Journal the command state while its domain transaction is still open.

        Creation already refuses a command that names no identity, so this reads
        the persisted row and projects it under the contract that row belongs to.
        A Worker host command carries no account identity and is projected as a
        deployment task instead.
        """
        row = conn.execute(
            """SELECT c.payload_json, c.job_id, c.actor_id, c.command_type,
                      j.owner_id AS job_owner
               FROM cluster_commands c LEFT JOIN cluster_jobs j ON j.id=c.job_id
               WHERE c.id=?""",
            (command_id,),
        ).fetchone()
        if row is None:
            return
        owner_id, actor_id = self._command_identity(row)
        if owner_id or actor_id:
            # Creation refused every incomplete identity, so a half-identified
            # row can only pre-date that rule. Projecting it would invent the
            # missing half; refusing keeps the corrupt row visible and rolls the
            # status change back for an operator to clean up.
            stage_task_mirror(
                conn, DEVICE_COMMAND.kind, command_id,
                owner_id=owner_id, actor_id=actor_id, status=status,
            )
            return
        if row["command_type"] in HOST_COMMANDS and not row["job_id"]:
            stage_task_mirror(
                conn, WORKER_HOST_COMMAND.kind, command_id,
                owner_id="", actor_id="", status=status,
            )

    @staticmethod
    def _command_identity(row) -> tuple[str, str]:
        """Owner and acting principal of one persisted command row."""
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (TypeError, ValueError):
            payload = {}
        # Match command API authorization: a job-linked command belongs only
        # to its owning job, even if its payload claims a different account.
        owner_id = (str(row["job_owner"] or "").strip() if row["job_id"]
                    else command_owner_id(payload))
        return owner_id, str(row["actor_id"] or "").strip()

    def prune_terminal_command_events(
        self, retention_hours: int = 24, limit: int = 500
    ) -> int:
        """删除已到终态且超过保留期的命令的过程事件。

        ``delete_job`` 只覆盖 job 关联命令；device_action/flash 等无 job
        命令的事件会永久累积（烧写一条可产生数千行日志）。终态命令的
        实时日志在完成通知触达后即失去价值，按 updated_at 定期清理。
        """
        cutoff_str = utc_iso(utc_now() - timedelta(hours=retention_hours))
        deleted = 0
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT c.id FROM cluster_commands c
                   WHERE c.status IN ('completed','failed','cancelled')
                     AND c.updated_at < ?
                     AND EXISTS (
                        SELECT 1 FROM cluster_command_events e
                        WHERE e.command_id=c.id
                     )
                   ORDER BY c.updated_at LIMIT ?""",
                (cutoff_str, limit),
            ).fetchall()
            for row in rows:
                cursor = conn.execute(
                    "DELETE FROM cluster_command_events WHERE command_id=?",
                    (row["id"],),
                )
                deleted += cursor.rowcount
        return deleted

    def find_correlated_command(
        self, worker_id: str, command_type: str, key: str, value: str
    ) -> dict[str, Any] | None:
        if not value or key not in {"automation_run_id", "transfer_id", "wifi_run_id", "automation_recovery_id"}:
            return None
        with self.connect() as conn:
            row = conn.execute(
                """SELECT * FROM cluster_commands
                   WHERE worker_id=? AND command_type=?
                     AND json_extract(payload_json, ?) = ?
                   ORDER BY created_at DESC LIMIT 1""",
                (worker_id, command_type, f"$.{key}", value),
            ).fetchone()
        return self._decode(row)

    def compact_command_result(
        self, command_id: str, result: dict[str, Any]
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE cluster_commands SET result_json=?,updated_at=? WHERE id=?",
                (json.dumps(result, separators=(",", ":")), utc_iso(), command_id),
            )

    def dispatch_job_start_command(
        self,
        job: dict[str, Any],
        *,
        argv: list[str],
        execution_spec: dict[str, Any] | None,
        env: dict[str, Any],
        devices: list[str],
    ) -> dict[str, Any]:
        """Queue the start_test command for a freshly leased job.

        Command insertion and the assigned → dispatching transition share one
        SQLite transaction, so Workers cannot poll an unattached command.
        Operation IDs reuse an existing command on retries (ADR 0016).
        """
        command = self.create_command({
            "worker_id": job["assigned_worker_id"],
            "command_type": "start_test",
            "job_id": job["id"],
            "actor_id": job["actor_id"],
            "attempt_id": job["current_attempt_id"],
            "operation_id": f"{job['current_attempt_id']}:start_test",
            "payload": {
                "worker_job_id": f"wj-{job['id']}",
                "argv": argv,
                "execution_spec": execution_spec,
                "env": env,
                "devices": devices,
                "trace_id": job.get("trace_id", ""),
                "lease_tokens": [
                    {
                        "lease_id": lease["id"],
                        "device_id": lease["device_id"],
                        "generation": lease["generation"],
                        "attempt_id": lease["attempt_id"],
                    }
                    for lease in job.get("leases") or []
                    if lease.get("status") == "active"
                ],
            },
        }, attach_to_job=True)
        return command

    def compensate_failed_dispatch(
        self, job_id: str, exc: Exception, *, attempt_id: str = "",
    ) -> bool:
        """Fail only an attempt whose start has never reached a Worker.

        Recovery must not fail an attempt already advanced by a Worker or
        release its claims when the failure transition itself could not commit.
        """
        now = utc_iso()
        error = f"dispatch command failed: {exc}"
        release_tokens: list[tuple[str, str, int]] = []
        try:
            with self._lock, self.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                job = conn.execute("SELECT * FROM cluster_jobs WHERE id=?", (job_id,)).fetchone()
                if (not job or job["status"] not in {"assigned", "dispatching"}
                        or (attempt_id and job["current_attempt_id"] != attempt_id)):
                    return False
                delivered = conn.execute(
                    """SELECT id FROM cluster_commands
                       WHERE job_id=? AND attempt_id=? AND command_type='start_test'
                         AND (status != 'queued' OR delivered_at != '' OR acknowledged_at != '')
                       LIMIT 1""", (job_id, job["current_attempt_id"]),
                ).fetchone()
                if delivered:
                    # Poll and compensation hold the same SQLite write lock.
                    # delivered_at remains evidence even after redelivery has
                    # requeued a command; only Worker lifecycle confirmation
                    # may release resources once execution is possible.
                    self._append_timeline_conn(
                        conn, job_id=job_id, attempt_id=job["current_attempt_id"],
                        trace_id=job["trace_id"], worker_id=job["assigned_worker_id"],
                        event_type="command.dispatch_unconfirmed", source="controller",
                        level="warning", message="派发响应异常，命令已交付；保留设备锁等待 Worker 确认",
                        payload={"command_id": delivered["id"]},
                    )
                    return False
                self._transition_job_conn(
                    conn, job_id, "failed", error=error, source="controller",
                    message="任务派发命令写入失败，任务已置为失败",
                )
                conn.execute(
                    "UPDATE cluster_job_attempts SET status='failed',finished_at=?,error=? WHERE id=?",
                    (now, error, job["current_attempt_id"]),
                )
                require_command_transition("queued", "cancelled")
                cancelled_ids = [row[0] for row in conn.execute(
                    """SELECT id FROM cluster_commands
                       WHERE job_id=? AND attempt_id=? AND command_type='start_test'
                       AND status='queued' AND delivered_at='' AND acknowledged_at=''""",
                    (job_id, job["current_attempt_id"]),
                )]
                conn.execute(
                    """UPDATE cluster_commands SET status='cancelled',error=?,updated_at=?
                       WHERE job_id=? AND attempt_id=? AND command_type='start_test'
                       AND status='queued' AND delivered_at='' AND acknowledged_at=''""",
                    (error, now, job_id, job["current_attempt_id"]),
                )
                for command_id in cancelled_ids:
                    self._stage_command_status_conn(conn, command_id, "cancelled")
                leases = conn.execute(
                    "SELECT device_id FROM device_leases WHERE job_id=? AND status='active'", (job_id,),
                ).fetchall()
                conn.execute(
                    "UPDATE device_leases SET status='released',released_at=? WHERE job_id=? AND status='active'",
                    (now, job_id),
                )
                conn.executemany(
                    "UPDATE cluster_worker_devices SET state='available',updated_at=? WHERE id=? AND state='allocated'",
                    [(now, lease["device_id"]) for lease in leases],
                )
                release_tokens = [
                    (str(item.get("device_key") or ""), str(item.get("id") or ""), int(item["generation"]))
                    for item in self.claims.list_by_source(f"job:{job_id}")
                    if item.get("device_key") and item.get("id") and item.get("generation") is not None
                ]
        except Exception:
            logger.warning(
                "failed to transition job %s to failed after dispatch error", job_id,
                exc_info=True,
            )
            return False
        self.flush_task_status_events()
        if release_tokens:
            try:
                self.claims.release_source_if_current(
                    f"job:{job_id}", release_tokens, status="failed",
                )
            except Exception:
                logger.warning("failed to release claim for job %s", job_id, exc_info=True)
        from foundation.events import EVENT_JOB_TRANSITION, event_bus

        if job["owner_id"]:
            event_bus.emit(EVENT_JOB_TRANSITION, {
                "job_id": job_id, "status": "failed", "worker_id": job["assigned_worker_id"],
                "_target_client_id": job["owner_id"],
            })
        return True

    @staticmethod
    def _require_command_identity(
        *, command_type: str, job, actor_id: str, payload: dict[str, Any],
    ) -> None:
        """Refuse a command whose audit identity is incomplete.

        A job-linked command inherits the job's identity: the job owns the work
        and recorded who started it. Every other device command must name the
        resource owner and the acting principal itself. Worker host commands act
        on the Worker, so they carry no account identity at all.
        """
        owner_id = command_owner_id(payload, job["owner_id"] if job else "")
        if job is not None:
            if not (owner_id and actor_id):
                raise ApiError.forbidden("任务缺少发起人身份，无法创建关联命令")
            return
        if owner_id and actor_id:
            return
        if owner_id or actor_id:
            # Half an identity is an audit gap in either direction: an Owner
            # without an Actor would become an owner-owned task, and an Actor
            # without an Owner has no resource to attribute the work to.
            raise ApiError.forbidden(f"{command_type} 的资源归属与发起人必须同时提供")
        if command_type in HOST_COMMANDS:
            return
        raise ApiError.forbidden(f"{command_type} 缺少资源归属或发起人身份")

    def create_command(self, data: dict[str, Any], *, attach_to_job: bool = False) -> dict[str, Any]:
        now = utc_iso()
        command_id = f"cmd-{uuid.uuid4().hex}"
        token = uuid.uuid4().hex
        requested_operation_id = str(data.get("operation_id") or "")
        operation_id = requested_operation_id or command_id
        job_id = str(data.get("job_id") or "")
        attempt_id = str(data.get("attempt_id") or "")
        with self._lock, self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if requested_operation_id:
                existing = conn.execute(
                    """SELECT * FROM cluster_commands
                       WHERE worker_id=? AND operation_id=?""",
                    (data["worker_id"], requested_operation_id),
                ).fetchone()
                if existing is not None:
                    command = self._decode(existing) or {}
                    if data.get("command_type") == "device_action":
                        incoming = data.get("payload") or {}
                        require_same_request(command, incoming.get("owner_id", ""), incoming.get("request_sha256", ""))
                    if attach_to_job:
                        self._attach_command_to_job_conn(conn, job_id, command)
                    return command
            playback_id = (data.get("payload") or {}).get("playback_control_id")
            if playback_id:
                bound = conn.execute(
                    """SELECT 1 FROM cluster_commands WHERE worker_id=?
                       AND json_extract(payload_json,'$.playback_control_id')=? LIMIT 1""",
                    (data["worker_id"], playback_id),
                ).fetchone()
                if bound:
                    raise ApiError.conflict("playback control handle is already bound to an operation")
            job = conn.execute(
                "SELECT trace_id,actor_id,owner_id,request_json FROM cluster_jobs WHERE id=?", (job_id,)
            ).fetchone() if job_id else None
            payload = data.get("payload") or {}
            # Implicitly inheriting job actor identity is restricted to
            # lifecycle-derived job dispatches (attach_to_job=True). Direct
            # callers targeting a job must carry an explicit acting principal.
            actor_id = str(
                data.get("actor_id")
                or (
                    job["actor_id"]
                    if (job is not None and (attach_to_job or data.get("inherit_job_identity")))
                    else ""
                )
            ).strip()
            self._require_command_identity(
                command_type=data["command_type"],
                job=job,
                actor_id=actor_id,
                payload=payload,
            )
            correlation = request_correlation.get()
            trace_id = str(
                data.get("trace_id")
                or (job["trace_id"] if job else "")
                or (data.get("payload") or {}).get("automation_run_id")
                or (correlation[1] if correlation else "")
                or f"trace-{uuid.uuid4().hex}"
            )
            stored_payload = dict(payload)
            if stored_payload.get("action") == "wifi" and stored_payload.get("verify_wifi") and stored_payload.get("password"):
                from foundation.secrets import encrypt_secret

                stored_payload["wifi_password_ciphertext"] = encrypt_secret(stored_payload.pop("password"))
            conn.execute("""
                INSERT INTO cluster_commands
                    (id,worker_id,command_type,job_id,attempt_id,dispatch_token,
                     payload_json,operation_id,trace_id,actor_id,status,result_json,error,created_at,
                     delivered_at,acknowledged_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,'{}','',?,'','',?)
            """, (
                command_id, data["worker_id"], data["command_type"], job_id,
                attempt_id, token,
                json.dumps(stored_payload, separators=(",", ":")),
                operation_id, trace_id, actor_id,
                data.get("initial_status", "queued"), now, now,
            ))
            self._append_timeline_conn(
                conn,
                job_id=job_id,
                attempt_id=attempt_id,
                trace_id=trace_id,
                operation_id=operation_id,
                worker_id=data["worker_id"],
                event_type="command.queued",
                source="controller",
                from_state="",
                to_state=data.get("initial_status", "queued"),
                message=f"Persisted Worker command {data['command_type']}",
                payload={"command_id": command_id, "command_type": data["command_type"]},
            )
            if attach_to_job:
                command = self._decode(conn.execute(
                    "SELECT * FROM cluster_commands WHERE id=?", (command_id,),
                ).fetchone()) or {}
                self._attach_command_to_job_conn(conn, job_id, command, newly_created=True)
            self._stage_command_status_conn(conn, command_id, data.get("initial_status", "queued"))
        self.flush_task_status_events()
        command = self.get_command(command_id) or {}
        automation_run_id = command_automation_run_id(
            command.get('payload') or payload,
            str(job['request_json'] or '') if job is not None else '',
            str(command.get('operation_id') or operation_id),
        )
        if automation_run_id:
            record_run_system_event(
                run_id=automation_run_id,
                component='controller',
                stage=str(command.get('command_type') or data.get('command_type') or 'command'),
                level='info',
                source='command_queue',
                message=(
                    f"已派发 Worker 命令 {command.get('command_type') or data.get('command_type')}"
                    f" 到 {command.get('worker_id') or data.get('worker_id')}"
                ),
                payload={
                    'command_id': command.get('id') or command_id,
                    'command_type': command.get('command_type') or data.get('command_type'),
                    'worker_id': command.get('worker_id') or data.get('worker_id'),
                    'operation_id': command.get('operation_id') or operation_id,
                    'trace_id': command.get('trace_id') or trace_id,
                },
                trace_id=str(command.get('trace_id') or trace_id),
                dedup_key=f"command:{command.get('id') or command_id}:queued",
            )
        return command

    def enqueue_aoa_debug_command(
        self, command_id: str, owner_id: str, request_id: str, text: str,
    ) -> int:
        with self._lock, self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM cluster_commands WHERE id=?", (command_id,)).fetchone()
            payload = json.loads(row["payload_json"]) if row else {}
            if not payload.get("aoa_debug_session_id") or payload.get("owner_id") != owner_id:
                raise ApiError.not_found("AOA debug session not found")
            queue = payload.get("aoa_debug_queue") or []
            for entry in queue:
                if entry["request_id"] == request_id:
                    if entry["command"] != text:
                        raise ApiError.conflict("debug request id is bound to another command")
                    return entry["sequence"]
            if (row["status"] not in {"accepted", "running"} or payload.get("aoa_debug_closed")
                    or payload.get("aoa_control_action") == "cancel"):
                raise ApiError.conflict("调试连接已结束，请结束调试后重新连接")
            if len(queue) >= 256:
                raise ApiError.conflict("调试会话已达到 256 条上限，请结束调试后重新连接")
            sequence = len(queue) + 1
            queue.append({"sequence": sequence, "request_id": request_id, "command": text})
            payload["aoa_debug_queue"] = queue
            conn.execute("UPDATE cluster_commands SET payload_json=?,updated_at=? WHERE id=?",
                         (json.dumps(payload, separators=(",", ":")), utc_iso(), command_id))
            return sequence

    def read_aoa_debug_command(
        self, command_id: str, cursor: int, *, close: bool = False,
    ) -> AoaDebugQueueEntry | None:
        # Closing and enqueueing share a write lock: no accepted input can fall
        # between the idle timeout's last poll and marking the session closed.
        with self._lock, self.connect() as conn:
            if close:
                conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT payload_json FROM cluster_commands WHERE id=?", (command_id,)).fetchone()
            if not row:
                raise RuntimeError("AOA debug operation disappeared")
            payload = json.loads(row["payload_json"])
            entry = next((item for item in payload.get("aoa_debug_queue", []) if item["sequence"] > cursor), None)
            if close and entry is None:
                payload["aoa_debug_closed"] = True
                conn.execute("UPDATE cluster_commands SET payload_json=? WHERE id=?",
                             (json.dumps(payload, separators=(",", ":")), command_id))
            return entry

    def request_aoa_playback_control(
        self, worker_id: str, control_id: str, owner_id: str, action: str,
    ) -> tuple[dict[str, Any] | None, int]:
        if action not in {"pause", "resume", "cancel"}:
            raise ValueError("invalid AOA playback control")
        with self._lock, self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """SELECT * FROM cluster_commands WHERE worker_id=? AND command_type='device_action'
                   AND json_extract(payload_json,'$.playback_control_id')=?
                   AND json_extract(payload_json,'$.owner_id')=?
                   AND json_extract(payload_json,'$.action')='aoa_sequence'
                   AND status IN ('queued','delivered','accepted','running')
                   ORDER BY created_at DESC LIMIT 1""", (worker_id, control_id, owner_id),
            ).fetchone()
            if row is None:
                return None, 0
            payload = json.loads(row["payload_json"])
            if payload.get("aoa_control_action") == "cancel":
                action = "cancel"
            revision = int(payload.get("aoa_control_revision") or 0) + 1
            payload.update(aoa_control_action=action, aoa_control_revision=revision)
            if action == "cancel":
                payload["stop_requested"] = True
            conn.execute("UPDATE cluster_commands SET payload_json=?,updated_at=? WHERE id=?",
                         (json.dumps(payload, separators=(",", ":")), utc_iso(), row["id"]))
            command = self._decode(row)
            command["payload"] = payload
            return command, revision

    def fail_stale_local_device_actions(
        self, max_age_seconds: int | None = None,
    ) -> list[dict[str, Any]]:
        """Fail durable-local device_action commands orphaned by a restart.

        本机（durable_local）device_action 在 Controller 线程内执行：行
        状态直接 running 且 delivered_at/acknowledged_at 恒为空——远端
        Worker 命令一经 poll 必带 delivered_at。Controller 进程在执行中
        途重启会杀死执行线程，行与 claim（operation:<id>）一起卡死到
        claim TTL。超过 AOA 预算窗口仍 accepted/running 的本地行按重启
        孤儿处理：置 failed，运行过的操作保留原始资源组待审核，
        不把 Controller 线程退出当成设备端命令退出证明。accepted 行只由
        durable_local 派发产生（远程行 delivered_at 非空被排除），涵盖
        “start_local_command/线程启动失败”的派发即孤儿场景。

        ``max_age_seconds=0`` 收口本次启动前留下的全部本地行：新进程尚未
        派发过任何本地操作，此刻仍 running 的行必然属于上一个进程，等待
        完整 AOA 预算只会让设备白白锁住十几分钟。
        """
        threshold = (
            STALE_LOCAL_DEVICE_ACTION_SECONDS if max_age_seconds is None
            else max(0, int(max_age_seconds))
        )
        now = utc_iso()
        failed: list[dict[str, Any]] = []
        with self._lock, self.connect() as conn:
            rows = conn.execute(
                """SELECT * FROM cluster_commands
                   WHERE command_type='device_action'
                   AND status IN ('accepted','running')
                   AND delivered_at='' AND acknowledged_at=''
                   AND datetime(updated_at) <= datetime('now', ?)""",
                (f"-{threshold} seconds",),
            ).fetchall()
            for row in rows:
                try:
                    payload = json.loads(row["payload_json"] or "{}")
                except (TypeError, ValueError):
                    payload = {}
                if not payload.get("release_claim_on_terminal"):
                    # 本地执行回执的识别签名：缺字段的一律不动（例如
                    # 远端路径理论上不会带空 delivered_at，但保守起见）。
                    continue
                message = (
                    "local device_action interrupted by a Controller restart; "
                    "remote exit unconfirmed; review original claims before any replay"
                )
                require_command_transition(row["status"], "failed")
                claimed = conn.execute(
                    """UPDATE cluster_commands SET status='failed',error=?,
                       updated_at=? WHERE id=? AND status=?""",
                    (message, now, row["id"], row["status"]),
                )
                if claimed.rowcount != 1:
                    # 另一进程（Web/Worker/CLI watchdog 同库并发）已处置：
                    # 不重复记账、不重复释放 claim，避免重复告警与失真返回。
                    continue
                self._stage_command_status_conn(conn, row["id"], "failed")
                failed.append({
                    "command_id": row["id"],
                    "owner_id": command_owner_id(payload),
                    "payload": payload,
                    "operation_id": str(row["operation_id"] or ""),
                    "previous_status": row["status"],
                })
        if failed:
            self.flush_task_status_events()
        for item in failed:
            payload = item["payload"]
            run_id = command_automation_run_id(
                payload, '', str(item.get('operation_id') or ''),
            )
            if run_id:
                record_run_system_event(
                    run_id=run_id,
                    component='controller',
                    stage='device_action',
                    level='error',
                    source='stale_command',
                    message='Controller 重启中断了本地设备命令，远端退出未确认',
                    payload={
                        'command_id': item['command_id'],
                        'operation_id': item['operation_id'],
                        'previous_status': item['previous_status'],
                    },
                    dedup_key=f"command:{item['command_id']}:stale",
                )
            source = payload.get("claim_source_id")
            if source and item["previous_status"] == "accepted":
                # An accepted local command has not started execution.
                release_current_operation_claim(self, payload, status="failed")
            elif source:
                tokens = payload.get("release_claim_fences", payload.get("lease_tokens")) or []
                anchors = []
                for token in tokens:
                    if (not isinstance(token, dict) or not token.get("device_id")
                            or not token.get("lease_id") or type(token.get("generation")) is not int):
                        anchors = []
                        break
                    anchors.append((token["device_id"], token["lease_id"], token["generation"]))
                self.claims.isolate_task_anchors(
                    anchors, owner_id=item["owner_id"], source_id=source,
                    reason="Controller restart: local device operation exit unconfirmed",
                )
            logger.warning(
                "failed stale local device_action %s (operation %s)",
                item["command_id"], item["operation_id"],
            )
        return failed

    def start_local_command(self, command_id: str) -> bool:
        require_command_transition("accepted", "running")
        with self._lock, self.connect() as conn:
            changed = conn.execute(
                "UPDATE cluster_commands SET status='running',updated_at=? WHERE id=? AND status='accepted'",
                (utc_iso(), command_id),
            ).rowcount == 1
            if changed:
                self._stage_command_status_conn(conn, command_id, "running")
        if changed:
            self.flush_task_status_events()
        return changed

    def append_command_events(
        self, worker_id: str, command_id: str, events: list[dict[str, Any]], *,
        expected_generation: int | None = None,
    ) -> int:
        """Worker 命令过程日志（实时日志通道）。

        与 job events 平行：烧写/device_action 等长命令把 fastboot/
        upgrade_tool 逐行输出上报到这里；sequence 由 Worker 维护，
        UNIQUE(command_id, sequence) 幂等去重。调用方给出连接世代时，
        旧会话不能在重新注册之后继续写入。省略世代的本机进度上报保持原行为。
        """
        inserted = 0
        now = utc_iso()
        recorded: list[dict[str, Any]] = []
        with self._lock, self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if (
                expected_generation is not None
                and not self._connection_generation_matches(
                    conn, worker_id, expected_generation,
                )
            ):
                return 0
            owner = conn.execute(
                "SELECT worker_id FROM cluster_commands WHERE id=?", (command_id,)
            ).fetchone()
            if owner is None or str(owner["worker_id"]) != worker_id:
                return 0
            command_row = conn.execute(
                """SELECT c.id,c.command_type,c.payload_json,c.trace_id,c.operation_id,
                          j.request_json AS job_request_json
                   FROM cluster_commands c
                   LEFT JOIN cluster_jobs j ON j.id=c.job_id
                   WHERE c.id=?""",
                (command_id,),
            ).fetchone()
            for event in events:
                cursor = conn.execute(
                    """INSERT OR IGNORE INTO cluster_command_events
                        (command_id,worker_id,sequence,event_type,source,level,
                         message,payload_json,created_at)
                        VALUES(?,?,?,?,?,?,?,?,?)""",
                    (
                        command_id,
                        worker_id,
                        int(event.get("sequence", 0)),
                        str(event.get("event_type", "log")),
                        str(event.get("source", "worker")),
                        str(event.get("level", "info")),
                        str(event.get("message", "")),
                        json.dumps(event.get("payload", {}), separators=(",", ":")),
                        now,
                    ),
                )
                inserted += cursor.rowcount
                if cursor.rowcount == 1 and str(event.get("level", "info")).lower() in {
                    'warning', 'warn', 'error', 'critical', 'failed',
                }:
                    recorded.append({
                        'sequence': int(event.get('sequence', 0)),
                        'event_type': str(event.get('event_type', 'log')),
                        'source': str(event.get('source', 'worker')),
                        'level': str(event.get('level', 'info')),
                        'message': str(event.get('message', '')),
                        'command_type': str(command_row['command_type'] or 'command')
                        if command_row is not None else 'command',
                        'trace_id': str(command_row['trace_id'] or '')
                        if command_row is not None else '',
                    })
        if recorded and command_row is not None:
            try:
                command_payload = json.loads(command_row['payload_json'] or '{}')
            except (TypeError, ValueError):
                command_payload = {}
            run_id = command_automation_run_id(
                command_payload, str(command_row['job_request_json'] or ''),
                str(command_row['operation_id'] or ''),
            )
            if run_id:
                for item in recorded[:20]:
                    record_run_system_event(
                        run_id=run_id,
                        component='worker',
                        stage=item['command_type'],
                        level=item['level'],
                        source=f"worker_log:{item['source']}",
                        message=item['message'],
                        payload={
                            'command_id': command_id,
                            'command_type': item['command_type'],
                            'event_type': item['event_type'],
                            'sequence': item['sequence'],
                        },
                        trace_id=item['trace_id'],
                        dedup_key=f"command:{command_id}:log:{item['sequence']}",
                    )
        return inserted

    def list_command_events(
        self, command_id: str, after: int = -1, limit: int = 500
    ) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT * FROM cluster_command_events
                   WHERE command_id=? AND sequence>? ORDER BY sequence LIMIT ?""",
                (command_id, after, limit),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item.pop("payload_json") or "{}")
            result.append(item)
        return result

    def poll_commands(
        self, worker_id: str, limit: int = 5, redelivery_seconds: int = 120, *,
        expected_generation: int | None = None,
    ) -> list[dict[str, Any]]:
        now = utc_iso()
        with self._lock, self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if (
                expected_generation is not None
                and not self._connection_generation_matches(conn, worker_id, expected_generation)
            ):
                return []
            require_command_transition("delivered", "queued")
            stale_ids = [row[0] for row in conn.execute(
                """SELECT id FROM cluster_commands
                   WHERE worker_id=? AND status='delivered'
                     AND datetime(delivered_at) <= datetime('now', ?)""",
                (worker_id, f"-{max(1, redelivery_seconds)} seconds"),
            )]
            conn.execute(
                """UPDATE cluster_commands SET status='queued',updated_at=?
                   WHERE worker_id=? AND status='delivered'
                     AND datetime(delivered_at) <= datetime('now', ?)""",
                (now, worker_id, f"-{max(1, redelivery_seconds)} seconds"),
            )
            for command_id in stale_ids:
                self._stage_command_status_conn(conn, command_id, "queued")
            rows = conn.execute(
                """SELECT c.*, j.owner_id AS job_owner FROM cluster_commands c
                   LEFT JOIN cluster_jobs j ON j.id=c.job_id
                   WHERE c.worker_id=? AND c.status='queued'
                   ORDER BY c.created_at LIMIT ?""",
                (worker_id, limit),
            ).fetchall()
            ids = [row["id"] for row in rows]
            if ids:
                require_command_transition("queued", "delivered")
                conn.executemany(
                    """UPDATE cluster_commands SET status='delivered',
                       delivered_at=?,updated_at=? WHERE id=?""",
                    [(now, now, item) for item in ids],
                )
                for row in rows:
                    self._stage_command_status_conn(conn, row["id"], "delivered")
                    self._append_timeline_conn(
                        conn,
                        job_id=row["job_id"],
                        attempt_id=row["attempt_id"],
                        trace_id=row["trace_id"],
                        operation_id=row["operation_id"],
                        worker_id=worker_id,
                        event_type="command.delivered",
                        source="controller",
                        from_state="queued",
                        to_state="delivered",
                        message=f"Delivered Worker command {row['command_type']}",
                        payload={"command_id": row["id"]},
                    )
            commands = [self._decode(row) or {} for row in rows]
        if stale_ids or commands:
            self.flush_task_status_events()
        return commands

    def ack_command(
        self, worker_id: str, command_id: str, data: dict[str, Any], *,
        expected_generation: int | None = None,
    ) -> dict[str, Any] | None:
        now = utc_iso()
        with self._lock, self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                """SELECT c.*, j.owner_id AS job_owner,
                          j.request_json AS job_request_json
                   FROM cluster_commands c
                   LEFT JOIN cluster_jobs j ON j.id=c.job_id
                   WHERE c.id=? AND c.worker_id=?""",
                (command_id, worker_id),
            ).fetchone()
            if current is None:
                return None
            if (
                expected_generation is not None
                and not self._connection_generation_matches(conn, worker_id, expected_generation)
            ):
                return self._decode(current)
            current_status = current["status"]
            incoming_status = data["status"]
            if not command_ack_applies(current_status, incoming_status):
                return self._decode(current)
            conn.execute("""
                UPDATE cluster_commands SET status=?,result_json=?,error=?,
                    acknowledged_at=?,updated_at=? WHERE id=? AND worker_id=?
            """, (
                incoming_status,
                json.dumps(data.get("result", {}), separators=(",", ":")),
                data.get("error", ""), now, now, command_id, worker_id,
            ))
            self._append_timeline_conn(
                conn,
                job_id=current["job_id"],
                attempt_id=current["attempt_id"],
                trace_id=current["trace_id"],
                operation_id=current["operation_id"],
                worker_id=worker_id,
                event_type="command.acknowledged",
                source="worker",
                level="error" if incoming_status == "failed" else "info",
                from_state=current_status,
                to_state=incoming_status,
                message=f"Worker command {current['command_type']} is {incoming_status}",
                payload={"command_id": command_id, "error": data.get("error", "")},
            )
            self._stage_command_status_conn(conn, command_id, incoming_status)
        self.flush_task_status_events()
        command = self.get_command(command_id)
        try:
            command_payload = json.loads(current['payload_json'] or '{}')
        except (TypeError, ValueError):
            command_payload = {}
        run_id = command_automation_run_id(
            command_payload, str(current['job_request_json'] or ''),
            str(current['operation_id'] or ''),
        )
        if run_id and incoming_status in {'running', 'completed', 'failed', 'cancelled'}:
            level = 'error' if incoming_status == 'failed' else 'info'
            stage = str(current['command_type'] or 'command')
            message = f"Worker 命令 {stage} {incoming_status}"
            error = str(data.get('error') or '').strip()
            if error:
                message = f"{message}: {error}"
            record_run_system_event(
                run_id=run_id,
                component='worker',
                stage=stage,
                level=level,
                source='command_ack',
                message=message,
                payload={
                    'command_id': command_id,
                    'command_type': stage,
                    'status': incoming_status,
                    'error': error,
                    'worker_id': worker_id,
                },
                trace_id=str(current['trace_id'] or ''),
                dedup_key=f"command:{command_id}:ack:{incoming_status}",
            )
        return command

    @staticmethod
    def _connection_generation_matches(
        conn: sqlite3.Connection, worker_id: str, generation: int,
    ) -> bool:
        """The ack or poll generation must still be the worker's current session."""
        row = conn.execute(
            "SELECT connection_generation FROM cluster_workers WHERE id=?",
            (worker_id,),
        ).fetchone()
        return row is not None and int(row["connection_generation"] or 0) == int(generation)

    def claim_terminal_notification(self, command_id: str) -> bool:
        """Atomically reserve the one terminal notification for a command."""
        now = utc_iso()
        with self._lock, self.connect() as conn:
            updated = conn.execute(
                """UPDATE cluster_commands
                   SET terminal_notified_at=?
                   WHERE id=? AND terminal_notified_at=''
                     AND status IN ('completed','failed','cancelled')""",
                (now, command_id),
            )
            return updated.rowcount == 1

    def attach_command_to_job(self, job_id: str, command: dict[str, Any]) -> None:
        with self._lock, self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._attach_command_to_job_conn(conn, job_id, command)

    def _attempt_has_no_start_command(
        self, conn: sqlite3.Connection, job_id: str, attempt_id: str, *,
        exclude_command_id: str = "",
    ) -> bool:
        query = """SELECT 1 FROM cluster_commands
                   WHERE job_id=? AND attempt_id=? AND command_type='start_test'"""
        params: list[str] = [job_id, attempt_id]
        if exclude_command_id:
            query += " AND id != ?"
            params.append(exclude_command_id)
        query += " LIMIT 1"
        return conn.execute(query, params).fetchone() is None

    def _attach_command_to_job_conn(
        self, conn: sqlite3.Connection, job_id: str, command: dict[str, Any], *, newly_created: bool = False,
    ) -> None:
        job = conn.execute(
            "SELECT current_attempt_id,assigned_worker_id,status FROM cluster_jobs WHERE id=?", (job_id,),
        ).fetchone()
        if not job:
            raise ValueError("job not found")
        if (command.get("job_id") != job_id
                or command.get("worker_id") != job["assigned_worker_id"]
                or (command.get("attempt_id") and command["attempt_id"] != job["current_attempt_id"])):
            raise ValueError("start command does not match the current job attempt")
        if job["status"] != "assigned":
            if newly_created and job["status"] == "dispatching" and \
                    self._attempt_has_no_start_command(
                        conn, job_id, job["current_attempt_id"],
                        exclude_command_id=str(command.get("id") or ""),
                    ):
                # 崩溃窗口恢复：Job 已推进到 dispatching 但 start 命令行
                # 从未写入（两段提交之间退出）。本次重放刚 INSERT 的命令
                # 行不计入（exclude 当前 id）——补插后状态已是 dispatching，
                # 无需也不能回退重放 assigned→dispatching。
                pass
            elif newly_created:
                raise ValueError("job is no longer awaiting dispatch")
            # A replay racing a Worker ack must never rewind its state.
            return
        self._transition_job_conn(
            conn, job_id, "dispatching", source="controller",
            message="Start command attached to Cluster Job",
            operation_id=str(command.get("operation_id") or command.get("id") or ""),
            worker_id=str(command.get("worker_id") or ""),
            payload={"command_id": command.get("id", "")},
        )
        conn.execute(
            "UPDATE cluster_job_attempts SET status='dispatching' WHERE id=? AND status='assigned'",
            (job["current_attempt_id"],),
        )

    def sync_job_from_command(self, command: dict[str, Any]) -> None:
        job_id = command.get("job_id", "")
        status = command["status"]
        if not job_id or status not in {"running", "completed", "failed", "cancelled"}:
            return
        result = command.get("result", {})
        job_status = "running" if status == "running" else status
        if command.get("command_type") == "start_test" and status != "running" and device_result_unconfirmed(result):
            # A failed monitor or recovery command does not prove Tradefed exited.
            job_status = status = "worker_lost"
        if command.get("command_type") == "stop_test":
            # A failed stop, or a terminal status without an observed exit,
            # says nothing about whether the process has left. Keep the lease.
            job_status = result.get("status")
            exit_confirmed = _stop_exit_confirmed(result)
            exec_id = str((command.get("payload") or {}).get("remote_execution_id") or "")
            if exec_id:
                from foundation.command_result import CommandResult
                from foundation.remote_execution import (
                    load_remote_execution,
                    observe_remote_execution,
                    reconcile_remote_execution,
                    request_remote_stop,
                )

                loaded = load_remote_execution(exec_id)
                if loaded is not None:
                    loaded = request_remote_stop(loaded)
                    if (
                        status == "completed"
                        and exit_confirmed
                        and job_status in {"cancelled", "completed", "failed"}
                    ):
                        observe_remote_execution(loaded, CommandResult(code=0, remote_exit_confirmed=True))
                    else:
                        reconcile_remote_execution(loaded)
            if (
                status != "completed"
                or not exit_confirmed
                or job_status not in {"cancelled", "completed", "failed"}
            ):
                return
            status = job_status
        now = utc_iso()
        release_claim = False
        release_tokens: list[dict[str, Any]] = []
        with self._lock, self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            job = conn.execute(
                "SELECT current_attempt_id FROM cluster_jobs WHERE id=?", (job_id,)
            ).fetchone()
            if not job:
                return
            if command.get("attempt_id") and command["attempt_id"] != job["current_attempt_id"]:
                self._append_timeline_conn(
                    conn,
                    job_id=job_id,
                    attempt_id=str(command.get("attempt_id") or ""),
                    trace_id=str(command.get("trace_id") or ""),
                    operation_id=str(command.get("operation_id") or ""),
                    worker_id=str(command.get("worker_id") or ""),
                    event_type="command.stale_attempt",
                    source="controller",
                    level="warning",
                    message="Ignored command result from a stale Attempt",
                    payload={"command_id": command.get("id", "")},
                )
                return
            try:
                self._transition_job_conn(
                    conn,
                    job_id,
                    job_status,
                    source="worker-ack",
                    message=f"Worker command moved Cluster Job to {job_status}",
                    error=str(command.get("error") or ""),
                    operation_id=str(command.get("operation_id") or ""),
                    worker_id=str(command.get("worker_id") or ""),
                    payload={
                        "command_id": command.get("id", ""),
                        "command_type": command.get("command_type", ""),
                    },
                )
            except InvalidJobTransitionError:
                return
            worker_job_id = result.get("worker_job_id", "")
            conn.execute("""UPDATE cluster_job_attempts SET status=?,worker_job_id=COALESCE(NULLIF(?,''),worker_job_id),
                result_json=?,error=?,
                started_at=CASE WHEN ?='running' AND started_at='' THEN ? ELSE started_at END,
                finished_at=CASE WHEN ? IN ('completed','failed','cancelled') AND finished_at=''
                    THEN ? ELSE finished_at END WHERE id=?""", (
                status, worker_job_id, json.dumps(result, separators=(",", ":")),
                command.get("error", ""), status, now, status, now,
                job["current_attempt_id"],
            ))
            if status in {"completed", "failed", "cancelled"}:
                release_claim = True
                release_tokens = [
                    {
                        "lease_id": item.get("id"),
                        "device_id": item.get("device_key"),
                        "generation": item.get("generation"),
                    }
                    for item in self.claims.list_by_source(f"job:{job_id}")
                    if isinstance(item, dict)
                ]
                leases = conn.execute(
                    """SELECT device_id FROM device_leases
                       WHERE job_id=? AND status='active'""",
                    (job_id,),
                ).fetchall()
                conn.execute(
                    """UPDATE device_leases SET status='released',released_at=?
                       WHERE job_id=? AND status='active'""",
                    (now, job_id),
                )
                conn.executemany(
                    """UPDATE cluster_worker_devices
                       SET state='available',updated_at=? WHERE id=?""",
                    [(now, item["device_id"]) for item in leases],
                )
        if release_claim and release_tokens:
            release_current_operation_claim(
                self,
                {
                    "claim_source_id": f"job:{job_id}",
                    "lease_tokens": release_tokens,
                },
                status="cancelled" if status == "cancelled" else "released",
                whole_source=True,
            )
