"""Durable owner-scoped metadata for APK/JAR analysis tasks."""

from __future__ import annotations

import json
import logging
import shutil
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from foundation.database import open_write_sqlite, sqlite_transaction
from foundation.task_lifecycle import idempotency_key, validate_transition
from foundation.task_mirror import (
    bound_task_registry,
    ensure_task_outbox,
    flush_task_outbox,
    reconcile_task_outbox_conflict,
    register_task_outbox_path,
    stage_task_mirror,
    summarize_task_outbox,
)
from foundation.task_registry import TaskExecution

from .service import APK_ANALYSIS, apk_execution


logger = logging.getLogger(__name__)
register_task_outbox_path('apk_uploads/tasks.sqlite3')


def _recorded_claim_bridge(task: dict[str, Any], current: str, target: str) -> str | None:
    """Return the analyzing step only when this row recorded a claim.

    An upload cannot jump to a terminal analysis result. Claim is what stores
    a generation above zero, and it enters analyzing before a later result.
    Generation 0 never claimed, so that receipt stays quarantined.
    """
    if current != "uploaded" or target not in {"completed", "error"}:
        return None
    try:
        generation = int(task.get("generation") or 0)
    except (TypeError, ValueError):
        return None
    if generation < 1:
        return None
    if (
        validate_transition(APK_ANALYSIS.kind, "uploaded", "analyzing")
        and validate_transition(APK_ANALYSIS.kind, "analyzing", target)
    ):
        return "analyzing"
    return None


def _require_issued_fence(task_id: str, owner_id: str, execution: TaskExecution) -> None:
    """A generation step is valid only when the registry issued that token."""
    registry = bound_task_registry()
    if registry is None:
        raise ValueError("APK execution fence requires the task registry")
    registry_id = idempotency_key(APK_ANALYSIS.kind, task_id, owner_id=owner_id)
    if not registry.domain_fence_matches(
        registry_id,
        owner_id=owner_id,
        generation=execution.generation,
        token=execution.token,
    ):
        raise ValueError("APK execution fence was not issued by the task registry")

# 上传中断对账冷却期：目录 mtime 距今不足该值时跳过——分块上传可能
# 持续较久，冷却期内绝不删除，宁可让孤儿目录多活一个周期。
ORPHAN_UPLOAD_COOLDOWN_SECONDS = 24 * 60 * 60
# 带会话痕迹（upload_metadata.json / *.part 分块）的目录按续传 TTL 判定：
# 中断的分块上传最常见，但活跃会话由 metadata/.part 标记可续传；超过
# 该 TTL 仍无任务行即视为放弃，允许回收。
UPLOAD_SESSION_TTL_SECONDS = 7 * 24 * 60 * 60


class ApkTaskStore:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self._schema_lock = threading.RLock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _initialize(self) -> None:
        with self._schema_lock, sqlite_transaction(self._open_connection()) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS apk_analysis_tasks (
                    task_id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    timestamp REAL NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_apk_tasks_owner_timestamp
                    ON apk_analysis_tasks(owner_id, timestamp DESC);
                """
            )
            ensure_task_outbox(conn)
        self.db_path.chmod(0o600)

    def _open_connection(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        return open_write_sqlite(self.db_path)

    def _connect(self) -> sqlite3.Connection:
        conn = self._open_connection()
        schema_exists = conn.execute(
            """SELECT 1 FROM sqlite_master
               WHERE type='table' AND name='apk_analysis_tasks'"""
        ).fetchone() is not None
        if not schema_exists:
            conn.close()
            self._initialize()
            conn = self._open_connection()
        return conn

    @staticmethod
    def _serializable(task: dict[str, Any]) -> dict[str, Any]:
        return {
            key: value
            for key, value in dict(task or {}).items()
            if key != "symbol_index"
        }

    def upsert(self, task_id: str, task: dict[str, Any], *, replace_task_id: str | None = None,
               expected_execution: TaskExecution | None = None) -> None:
        payload = self._serializable(task)
        owner_id = str(payload.get("owner_id") or "").strip()
        if not owner_id:
            raise ValueError("APK task owner_id is required")
        payload["status"] = str(payload.get("status") or "uploaded")
        payload["owner_id"] = owner_id
        with sqlite_transaction(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            prior_row = conn.execute(
                "SELECT payload_json FROM apk_analysis_tasks WHERE task_id=?", (task_id,),
            ).fetchone()
            prior = json.loads(prior_row["payload_json"]) if prior_row else None
            if prior is None and expected_execution is not None:
                raise ValueError("APK execution task no longer exists")
            if prior is not None:
                current_execution = apk_execution(task_id, prior)
                if ((expected_execution is None and current_execution.generation != 0)
                        or (expected_execution is not None and current_execution != expected_execution)):
                    raise ValueError("APK execution generation no longer belongs to this attempt")
                next_execution = apk_execution(task_id, payload)
                if next_execution != current_execution and (
                    expected_execution is None or next_execution.generation != current_execution.generation + 1
                    or not next_execution.token or next_execution.token == current_execution.token
                    or payload["status"] != "analyzing"
                ):
                    raise ValueError("APK execution generation transition is invalid")
                if next_execution != current_execution:
                    _require_issued_fence(task_id, owner_id, next_execution)
            elif apk_execution(task_id, payload).generation != 0:
                _require_issued_fence(task_id, owner_id, apk_execution(task_id, payload))
            actor_id = str(payload.get("actor_id") or "").strip()
            if prior is not None and actor_id != str(prior.get("actor_id") or "").strip():
                actor_id = str(prior.get("actor_id") or "").strip()
            if prior and prior.get("owner_id") != owner_id:
                raise ValueError("APK task identity is immutable")
            if not actor_id:
                raise ValueError("APK task requires an explicit acting principal")
            payload["actor_id"] = actor_id
            conn.execute(
                """INSERT INTO apk_analysis_tasks
                       (task_id, owner_id, status, timestamp, payload_json)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(task_id) DO UPDATE SET
                       owner_id=excluded.owner_id,
                       status=excluded.status,
                       timestamp=excluded.timestamp,
                       payload_json=excluded.payload_json""",
                (
                    task_id,
                    owner_id,
                    str(payload.get("status") or "uploaded"),
                    float(payload.get("timestamp") or 0),
                    json.dumps(
                        payload,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                ),
            )
            if replace_task_id is not None:
                conn.execute(
                    "DELETE FROM apk_analysis_tasks WHERE task_id=? AND owner_id=? AND status!='analyzing'",
                    (replace_task_id, owner_id),
                )

            status = payload["status"]
            progress = payload.get("progress")
            if (prior is None or prior.get("status") != status
                    or (status == "analyzing" and isinstance(progress, int)
                        and progress != prior.get("progress"))):
                stage_task_mirror(
                    conn, APK_ANALYSIS.kind, task_id, owner_id=owner_id, actor_id=actor_id,
                    status=status, progress=progress if isinstance(progress, int) else None,
                )
        self._deliver_apk_outbox()

    def _deliver_apk_outbox(self) -> None:
        """Flush new receipts, then repair a head this task can prove."""
        flush_task_outbox(self.db_path)
        for item in summarize_task_outbox(self.db_path).get("conflicts") or []:
            if item.get("kind") != APK_ANALYSIS.kind:
                continue
            self.repair_outbox_conflict(
                seq=int(item["seq"]),
                expected_reason=str(item.get("conflict_reason") or ""),
            )

    def repair_outbox_conflict(self, *, seq: int, expected_reason: str) -> bool:
        """Redeliver one quarantined APK receipt after its claim is proven.

        The receipt is not edited. A reason that does not match the quarantine
        is refused. A terminal result is delivered from ``uploaded`` only when
        this row's generation shows claim already entered analyzing.
        """
        reason = str(expected_reason or "").strip()
        if not reason:
            return False
        with sqlite_transaction(self._connect()) as conn:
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
        if row is None or row["kind"] != APK_ANALYSIS.kind:
            return False
        task = self.get(str(row["task_id"]))
        if (
            task is None
            or task.get("status") != row["status"]
            or str(task.get("owner_id") or "") != row["owner_id"]
            or str(task.get("actor_id") or "") != row["actor_id"]
        ):
            return False
        registry = bound_task_registry()
        if registry is None:
            return False
        durable_id = idempotency_key(APK_ANALYSIS.kind, row["task_id"], owner_id=row["owner_id"])
        record = registry.get(durable_id, owner_id=row["owner_id"])
        if record is None or record.actor_id != row["actor_id"]:
            return False
        target = str(row["status"])
        if record.status != target and not validate_transition(APK_ANALYSIS.kind, record.status, target):
            bridge = _recorded_claim_bridge(task, record.status, target)
            if bridge is None:
                return False
            registry.project_committed_state(durable_id, owner_id=row["owner_id"], status=bridge)
        return reconcile_task_outbox_conflict(self.db_path, seq=int(seq), expected_reason=reason)

    def get(self, task_id: str) -> dict[str, Any] | None:
        with sqlite_transaction(self._connect()) as conn:
            row = conn.execute(
                "SELECT payload_json FROM apk_analysis_tasks WHERE task_id=?",
                (task_id,),
            ).fetchone()
        return json.loads(str(row["payload_json"])) if row else None

    def list(self) -> dict[str, dict[str, Any]]:
        with sqlite_transaction(self._connect()) as conn:
            rows = conn.execute(
                """SELECT task_id, payload_json FROM apk_analysis_tasks
                   ORDER BY timestamp DESC"""
            ).fetchall()
        return {
            str(row["task_id"]): json.loads(str(row["payload_json"]))
            for row in rows
        }

    def delete(self, task_id: str) -> bool:
        with sqlite_transaction(self._connect()) as conn:
            cursor = conn.execute(
                "DELETE FROM apk_analysis_tasks WHERE task_id=?",
                (task_id,),
            )
        return cursor.rowcount == 1

    def known_task_ids(self) -> set[str]:
        with sqlite_transaction(self._connect()) as conn:
            rows = conn.execute(
                "SELECT task_id FROM apk_analysis_tasks"
            ).fetchall()
        return {str(row["task_id"]) for row in rows}

    def reconcile_orphan_uploads(
        self, *, now: float | None = None,
    ) -> list[str]:
        """删除无任务行且无活跃上传会话的遗留目录，返回已清理的 task_id。

        目录在上传开始时创建、任务行在 finalize 时落库：进程在上传
        中途退出（或 finalize 前异常）会留下无 DB 行的目录，逐个累积
        可到数百 MB（2026-10 审核发现 378MB）。安全规则：
        - 目录名必须是合法 UUID（normalize_apk_task_id 只允许 UUID），
          其它名字一律不碰；
        - 目录里存在 ``upload_metadata.json`` 或 ``*.part*`` 分块视为
          活跃/可续传的上传会话，跳过；
        - 目录 mtime 在冷却期内的跳过（慢速分块上传保护）。
        单目录删除失败只记日志，不中断整体对账。
        """
        if now is None:
            now = time.time()
        root = self.db_path.parent
        if not root.is_dir():
            return []
        known = self.known_task_ids()
        cleaned: list[str] = []
        try:
            entries = list(root.iterdir())
        except OSError:
            return []
        for entry in entries:
            if not entry.is_dir():
                continue
            try:
                uuid.UUID(entry.name)
            except ValueError:
                continue  # 非任务目录（tasks.sqlite3 等）一律不碰
            if entry.name in known:
                continue
            try:
                has_session = (entry / "upload_metadata.json").is_file() or any(
                    entry.glob("*.part*")
                )
                # 目录 mtime 会被续传分块刷新；取目录与其内容的最晚
                # mtime 作为"最后活动时间"。
                age = now - max(
                    [entry.stat().st_mtime]
                    + [item.stat().st_mtime for item in entry.iterdir()]
                )
            except OSError:
                continue
            # 会话目录（可续传）按更长的续传 TTL 判定过期，而不是永久
            # 保留——分块上传中途断网/放弃是最常见的孤儿来源。
            ttl = (
                UPLOAD_SESSION_TTL_SECONDS if has_session
                else ORPHAN_UPLOAD_COOLDOWN_SECONDS
            )
            if age < ttl:
                continue
            try:
                shutil.rmtree(entry)
            except OSError:
                # rmtree 不带 ignore_errors：删除失败（权限/占用）必须
                # 如实报告，不能把失败目录计入 cleaned。
                logger.warning(
                    "Failed to clean orphan APK upload dir %s",
                    entry.name, exc_info=True,
                )
                continue
            if entry.exists():
                logger.warning(
                    "Orphan APK upload dir %s still present after rmtree",
                    entry.name,
                )
                continue
            cleaned.append(entry.name)
        if cleaned:
            logger.info(
                "Reconciled %d orphan APK upload dir(s): %s",
                len(cleaned), ", ".join(cleaned),
            )
        return cleaned
