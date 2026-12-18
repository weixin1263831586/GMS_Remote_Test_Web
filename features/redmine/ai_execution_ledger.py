"""AI Execution Ledger：AI 逻辑调用账本（receipt）。

Daily Brief 已有 per-attempt 的执行轨迹审计
（``daily_brief_repository.record_ai_execution``，事后追加），但它回答不了
治理层面的问题：

- 同一逻辑调用（同一 issue + 同一证据快照 + 同一 prompt/analyzer/model）
  会不会因为页面重复点击 / job lease 丢失后的 worker 重试，而**重复发送
  第二次 AI 请求**？
- 进程在 AI 调用中途被杀死 / 断电 / 取消时，这次调用的结果处于
  **不确定态（unknown）**，而不是干净的 failed——后续重试必须显式知道
  前一次 outcome 未知。

本模块借鉴 AIHOT 的 execution receipt 状态机，给出唯一答案：

    pending ──► received ──► completed
       │            │
       │            ├──► failed
       │            └──► unknown
       └──► completed / failed（请求从未发出时，异常走 fail_early）

- ``logical_key`` = sha256(owner, **purpose, provider**, issue, input_hash,
  prompt_version, analyzer_version, model)。purpose/provider 区分不同调用方，
  防止共享 Ledger 时把不同 AI 操作误判为同一次调用。
- ``input_hash`` 落库前做 canonical sha256：调用方传原文材料
  （含较长的 analysis_hint 自由文本），begin() 只落 digest——字段名叫
  hash，存储也必须是 hash。
- ``analyzer_version``：调用方必须传 analyzer 实现版本；
  实现升级而 prompt/model 不变时逻辑键也必须变化。
- ``fail_early``：AI 请求**发出前**的确定性失败（证据预采集崩溃、
  prompt 构造失败）走 pending → failed。``unknown`` 只表示「请求可能
  已被 provider 接收/执行但结果未知」；提交前异常应标记为确定失败，
  避免把从未发出的请求记录为结果未知。
- pending/received 的 receipt 通过 ``touch`` 每分钟续租（静默分析也续租）；
  连续 ``RECEIPT_LEASE_SECONDS`` 无续租时置为 unknown 并允许新建 receipt，避免僵尸
  pending 永久阻塞重试。
- unknown 是**终态**：不允许改写，只允许新建 receipt（携带递增 attempt）。
  "诊断不设预算"（ADR 0013 相关决策）不受影响——本账本是操作安全层，
  不截断任何一次分析的取证深度。

存储：随 per-owner ``daily_brief.sqlite3``；建表用 ``BEGIN IMMEDIATE``
（进程安全/idempotent，Web/Worker/CLI 并发迁移安全）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from foundation.database import connect_sqlite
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
    quarantined_outbox_head,
    reconcile_task_outbox_conflict,
    require_task_identity,
    stage_task_mirror,
    summarize_task_outbox,
)
from foundation.tasks import renew_lease_until_lost
from foundation.timestamps import (
    elapsed_seconds,
    parse_utc,
    register_sqlite_time_functions,
    utc_iso,
)


logger = logging.getLogger(__name__)

#: receipt 活跃租约：连续超过该时长无续租的 pending/received 视为失活。
RECEIPT_LEASE_SECONDS = 4 * 3600
RECEIPT_HEARTBEAT_SECONDS = 60

STATUS_PENDING = "pending"
STATUS_RECEIVED = "received"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_UNKNOWN = "unknown"

# The receipt row stays the domain record. The same vocabulary is projected
# into the shared registry only after this database transaction commits.
AI_EXECUTION = register_task_kind(TaskKindContract(
    kind="ai_execution",
    scope=TaskScope.ACCOUNT,
    transitions={
        "pending": {"received", "completed", "failed", "unknown"},
        "received": {"completed", "failed", "unknown"},
    },
    phases={
        "pending": TaskPhase.QUEUED,
        "received": TaskPhase.RUNNING,
        "completed": TaskPhase.SUCCEEDED,
        "failed": TaskPhase.FAILED,
        "unknown": TaskPhase.FAILED,
    },
    terminal=frozenset({"completed", "failed", "unknown"}),
    resumable=frozenset({"pending", "received"}),
    cancellable=frozenset({"pending", "received"}),
))

_ACTIVE_STATUSES = (STATUS_PENDING, STATUS_RECEIVED)

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS redmine_ai_execution_receipts ("
    " receipt_id TEXT PRIMARY KEY,"
    " logical_key TEXT NOT NULL,"
    " owner_id TEXT NOT NULL,"
    " actor_id TEXT NOT NULL DEFAULT '',"
    " purpose TEXT NOT NULL,"
    " subject TEXT NOT NULL DEFAULT '',"
    " issue_id INTEGER NOT NULL DEFAULT 0,"
    " provider TEXT NOT NULL DEFAULT '',"
    " model TEXT NOT NULL DEFAULT '',"
    " prompt_version TEXT NOT NULL DEFAULT '',"
    " analyzer_version TEXT NOT NULL DEFAULT '',"
    " input_hash TEXT NOT NULL DEFAULT '',"
    " status TEXT NOT NULL,"
    " attempt INTEGER NOT NULL DEFAULT 1,"
    " session_id TEXT NOT NULL DEFAULT '',"
    " provider_request_id TEXT NOT NULL DEFAULT '',"
    " usage_json TEXT NOT NULL DEFAULT '',"
    " latency_ms INTEGER,"
    " error TEXT NOT NULL DEFAULT '',"
    " created_at TEXT NOT NULL,"
    " received_at TEXT NOT NULL DEFAULT '',"
    " finished_at TEXT NOT NULL DEFAULT '',"
    " updated_at TEXT NOT NULL"
    ")",
    "CREATE INDEX IF NOT EXISTS idx_ai_receipts_logical "
    "ON redmine_ai_execution_receipts(owner_id, logical_key, status)",
)


def logical_key(
    *,
    owner_id: str,
    purpose: str,
    provider: str,
    issue_id: int,
    input_hash: str,
    prompt_version: str,
    analyzer_version: str = "",
    model: str = "",
) -> str:
    """稳定派生逻辑调用键；任何输入变化都会产生新键。

    ``purpose`` / ``provider`` 显式入 key，防止多个调用方
    （daily_brief_issue / report_diagnosis / reply_draft / ...）共享
    Ledger 时不得互相 dedupe。保持关键字签名强制调用方写全参数，
    防止位置参数串位。
    """
    joined = "\x00".join(
        str(part)
        for part in (
            owner_id, purpose, provider, issue_id, input_hash,
            prompt_version, analyzer_version, model,
        )
    )
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def input_digest(material: Any) -> str:
    """canonical JSON → sha256 digest；不持久化原始输入材料。

    调用方把原始输入材料（快照 hash、设备 serial、analysis_hint 自由
    文本）交给 begin() 前，先用本函数折成 digest：``input_hash`` 字段
    名副其实，敏感自由文本不以明文持久化。
    """
    if isinstance(material, dict):
        payload = json.dumps(
            material, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
    else:
        payload = str(material)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _lease_expired(row: dict[str, Any], now: str) -> bool:
    """Compare the receipt lease by elapsed seconds, not ISO string order."""
    started = str(row.get("updated_at") or row.get("created_at") or "")
    try:
        current = parse_utc(now)
    except ValueError:
        return False
    age = elapsed_seconds(started, now=current)
    return age is not None and age > RECEIPT_LEASE_SECONDS


class AIExecutionLedger:
    """per-owner SQLite 账本。线程安全；所有写入走 BEGIN IMMEDIATE。"""

    def __init__(self, db_path: Any):
        self.db_path = db_path
        self._lock = threading.Lock()

    @contextmanager
    def _connect(self):
        with connect_sqlite(self.db_path) as conn:
            register_sqlite_time_functions(conn)
            yield conn

    def begin(
        self,
        *,
        owner_id: str,
        actor_id: str,
        purpose: str,
        issue_id: int,
        subject: str = "",
        provider: str = "kkagent",
        model: str = "",
        prompt_version: str = "",
        analyzer_version: str = "",
        input_hash: str = "",
    ) -> dict[str, Any]:
        """登记一次逻辑 AI 调用；活跃 receipt 已存在时返回 duplicate。

        返回的 dict 含 ``duplicate`` 布尔位：True 时调用方**不得**再次
        发送 AI 请求（防重复发送），并应把 ``receipt_id`` 记入日志。
        """
        owner_id, actor_id = require_task_identity("ai_execution", owner_id=owner_id, actor_id=actor_id)
        digest = input_digest(input_hash)
        key = logical_key(
            owner_id=owner_id,
            purpose=purpose,
            provider=provider,
            issue_id=issue_id,
            input_hash=digest,
            prompt_version=prompt_version,
            analyzer_version=analyzer_version,
            model=model,
        )
        now = utc_iso()
        try:
            with self._lock, self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                for statement in _SCHEMA:
                    conn.execute(statement)
                if "actor_id" not in {
                    row[1] for row in conn.execute(
                        "PRAGMA table_info(redmine_ai_execution_receipts)"
                    )
                }:
                    conn.execute(
                        "ALTER TABLE redmine_ai_execution_receipts "
                        "ADD COLUMN actor_id TEXT NOT NULL DEFAULT ''"
                    )
                ensure_task_outbox(conn)
                active = conn.execute(
                    "SELECT * FROM redmine_ai_execution_receipts "
                    "WHERE owner_id=? AND logical_key=? AND status IN (?, ?) "
                    "ORDER BY instant_key(created_at) DESC LIMIT 1",
                    (owner_id, key, STATUS_PENDING, STATUS_RECEIVED),
                ).fetchone()
                if active is not None:
                    row = dict(active)
                    if _lease_expired(row, now):
                        # 租约过期：持有进程已死。置 unknown（不确定态）并
                        # 继续新建，绝不复用僵尸 receipt。
                        self._transition(
                            conn, str(row["receipt_id"]), STATUS_UNKNOWN,
                            error=f"lease expired after {RECEIPT_LEASE_SECONDS}s",
                        )
                    else:
                        row["duplicate"] = True
                        return row
                attempt_row = conn.execute(
                    "SELECT COALESCE(MAX(attempt), 0) AS n FROM redmine_ai_execution_receipts "
                    "WHERE owner_id=? AND logical_key=?",
                    (owner_id, key),
                ).fetchone()
                attempt = int(attempt_row["n"]) + 1 if attempt_row is not None else 1
                receipt_id = "receipt_" + uuid.uuid4().hex
                conn.execute(
                    "INSERT INTO redmine_ai_execution_receipts "
                    "(receipt_id, logical_key, owner_id, actor_id, purpose, subject, issue_id, "
                    " provider, model, prompt_version, analyzer_version, input_hash, "
                    " status, attempt, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        receipt_id, key, owner_id, actor_id, purpose, subject, int(issue_id),
                        provider, model, prompt_version, analyzer_version, digest,
                        STATUS_PENDING, attempt, now, now,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM redmine_ai_execution_receipts WHERE receipt_id=?",
                    (receipt_id,),
                ).fetchone()
                result = dict(row) if row is not None else {"receipt_id": receipt_id}
                result["duplicate"] = False
                self._stage_receipt(conn, receipt_id, STATUS_PENDING)
                return result
        finally:
            self._deliver_receipt_outbox()

    def touch(self, receipt_id: str) -> bool:
        """Refresh only a live active receipt; a lost lease cannot renew itself."""
        now = utc_iso()
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if self._live_receipt(conn, receipt_id, now) is None:
                return False
            cursor = conn.execute(
                "UPDATE redmine_ai_execution_receipts SET updated_at=? "
                "WHERE receipt_id=? AND status IN (?, ?)",
                (now, receipt_id, *_ACTIVE_STATUSES),
            )
            return cursor.rowcount == 1

    async def keep_alive(self, receipt_id: str) -> None:
        """Renew while the owning analysis task is alive, including quiet streams."""
        await renew_lease_until_lost(
            lambda: self.touch(receipt_id),
            interval=RECEIPT_HEARTBEAT_SECONDS,
            on_error=lambda: logger.exception("receipt heartbeat failed for %s", receipt_id),
        )

    def mark_received(
        self, receipt_id: str, *, session_id: str = "", provider_request_id: str = ""
    ) -> None:
        """provider 已接受请求（pending → received）。终态后调用是 no-op 日志。"""
        now = utc_iso()
        try:
            with self._lock, self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                if self._live_receipt(conn, receipt_id, now) is None:
                    logger.info("receipt %s lost its lease; received write refused", receipt_id)
                    return
                changed = self._transition(
                    conn, receipt_id, STATUS_RECEIVED,
                    session_id=session_id,
                    provider_request_id=provider_request_id,
                    received_at=now,
                    allowed_from=(STATUS_PENDING,),
                )
                if not changed:
                    logger.info("receipt %s cannot move to received (terminal or missing)", receipt_id)
        finally:
            self._deliver_receipt_outbox()

    def finish(
        self,
        receipt_id: str,
        *,
        ok: bool,
        error: str = "",
        usage: dict[str, Any] | None = None,
        latency_ms: int | None = None,
        session_id: str = "",
    ) -> None:
        """确定终态（completed / failed）。unknown/completed/failed 不可改写。"""
        now = utc_iso()
        try:
            with self._lock, self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                if self._live_receipt(conn, receipt_id, now) is None:
                    logger.info("receipt %s lost its lease; terminal write refused", receipt_id)
                    return
                changed = self._transition(
                    conn, receipt_id,
                    STATUS_COMPLETED if ok else STATUS_FAILED,
                    error=str(error or ""),
                    usage_json=json.dumps(usage or {}, ensure_ascii=False, sort_keys=True),
                    latency_ms=int(latency_ms) if latency_ms is not None else None,
                    session_id=session_id,
                    finished_at=now,
                )
                if not changed:
                    logger.info("receipt %s already terminal; keeping first outcome", receipt_id)
        finally:
            self._deliver_receipt_outbox()

    def fail_early(self, receipt_id: str, *, error: str) -> None:
        """AI 请求发出前的确定性失败（pending → failed）。

        ``unknown`` 只属于「请求可能已被
        provider 执行但结果未知」；证据预采集崩溃、prompt 构造失败这类
        提交前异常是确定的 failed——AI 请求根本没发出去。请求一旦提交
        （``mark_received`` 之后），异常路径必须走 ``mark_unknown``。
        """
        now = utc_iso()
        try:
            with self._lock, self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                if self._live_receipt(conn, receipt_id, now) is None:
                    logger.info("receipt %s lost its lease; early failure refused", receipt_id)
                    return
                changed = self._transition(
                    conn, receipt_id, STATUS_FAILED,
                    error=str(error or "")[:1000],
                    finished_at=now,
                    allowed_from=(STATUS_PENDING,),
                )
                if not changed:
                    logger.info(
                        "receipt %s cannot fail_early (already submitted or terminal)",
                        receipt_id,
                    )
        finally:
            self._deliver_receipt_outbox()

    def mark_unknown(self, receipt_id: str, *, reason: str) -> None:
        """调用结果不确定（崩溃/取消/断电）时的终态。不可改写为其他终态。"""
        now = utc_iso()
        try:
            with self._lock, self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                if self._live_receipt(conn, receipt_id, now) is None:
                    logger.info("receipt %s lost its lease; unknown write refused", receipt_id)
                    return
                changed = self._transition(
                    conn, receipt_id, STATUS_UNKNOWN,
                    error=str(reason or "")[:1000],
                    finished_at=now,
                )
                if not changed:
                    logger.info("receipt %s already terminal; unknown not applied", receipt_id)
        finally:
            self._deliver_receipt_outbox()

    def get(self, receipt_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM redmine_ai_execution_receipts WHERE receipt_id=?",
                (receipt_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def stats(self, owner_id: str) -> dict[str, Any]:
        """治理视图：按状态计数 + 累计 usage（供后续 provider 预算扩展）。"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM redmine_ai_execution_receipts "
                "WHERE owner_id=? GROUP BY status",
                (owner_id,),
            ).fetchall()
            by_status = {str(row["status"]): int(row["n"]) for row in rows}
        return {
            "by_status": by_status,
            "total": sum(by_status.values()),
            "unknown": by_status.get(STATUS_UNKNOWN, 0),
        }

    def _live_receipt(self, conn: Any, receipt_id: str, now: str) -> dict[str, Any] | None:
        """Active receipt whose lease has not expired. Terminal and lost rows are absent."""
        row = conn.execute(
            "SELECT * FROM redmine_ai_execution_receipts WHERE receipt_id=?",
            (receipt_id,),
        ).fetchone()
        if row is None:
            return None
        payload = dict(row)
        if payload.get("status") not in _ACTIVE_STATUSES or _lease_expired(payload, now):
            return None
        return payload

    def _transition(
        self,
        conn: Any,
        receipt_id: str,
        to_status: str,
        *,
        allowed_from: tuple[str, ...] = _ACTIVE_STATUSES,
        **fields: Any,
    ) -> bool:
        columns = {
            "status": to_status,
            "updated_at": utc_iso(),
        }
        for name, value in fields.items():
            if value is not None:
                columns[name] = value
        assignments = ", ".join(f"{name}=?" for name in columns)
        cursor = conn.execute(
            f"UPDATE redmine_ai_execution_receipts SET {assignments} "
            f"WHERE receipt_id=? AND status IN ({', '.join('?' * len(allowed_from))})",
            [*columns.values(), receipt_id, *allowed_from],
        )
        changed = cursor.rowcount == 1
        if changed:
            self._stage_receipt(conn, receipt_id, to_status)
        return changed

    def _stage_receipt(self, conn: Any, receipt_id: str, status: str) -> None:
        ensure_task_outbox(conn)
        row = conn.execute(
            "SELECT owner_id, actor_id FROM redmine_ai_execution_receipts WHERE receipt_id=?",
            (receipt_id,),
        ).fetchone()
        # Creation records the requesting Actor, so every stored receipt can be
        # projected under the identity it recorded.
        stage_task_mirror(
            conn, "ai_execution", receipt_id,
            owner_id=str(row["owner_id"] if row is not None else "").strip(),
            actor_id=str(row["actor_id"] if row is not None else "").strip(),
            status=status,
        )

    def _deliver_receipt_outbox(self) -> None:
        """Flush new receipts, then repair a quarantined head this row can prove."""
        flush_task_outbox(Path(self.db_path))
        for item in summarize_task_outbox(Path(self.db_path)).get("conflicts") or []:
            if item.get("kind") != "ai_execution":
                continue
            self.repair_outbox_conflict(
                seq=int(item["seq"]),
                expected_reason=str(item.get("conflict_reason") or ""),
            )

    def repair_outbox_conflict(self, *, seq: int, expected_reason: str) -> bool:
        """Redeliver one quarantined receipt after the domain row proves it.

        The receipt itself is not edited. A reason that does not match the
        quarantine is refused. The projection is delivered only while the
        stored receipt still records the quarantined status under the same
        owner and actor it recorded at creation.
        """
        reason = str(expected_reason or "").strip()
        if not reason:
            return False
        row = quarantined_outbox_head(Path(self.db_path), seq=seq, expected_reason=reason)
        if row is None or row["kind"] != "ai_execution":
            return False
        with self._connect() as conn:
            receipt = conn.execute(
                "SELECT status, owner_id, actor_id FROM redmine_ai_execution_receipts WHERE receipt_id=?",
                (str(row["task_id"]),),
            ).fetchone()
        if (
            receipt is None
            or str(receipt["status"]) != str(row["status"])
            or str(receipt["owner_id"] or "").strip() != str(row["owner_id"] or "").strip()
            or str(receipt["actor_id"] or "").strip() != str(row["actor_id"] or "").strip()
        ):
            return False
        registry = bound_task_registry()
        if registry is None:
            return False
        durable_id = idempotency_key("ai_execution", row["task_id"], owner_id=row["owner_id"])
        record = registry.get(durable_id, owner_id=row["owner_id"])
        if record is None or record.actor_id != row["actor_id"]:
            return False
        target = str(row["status"])
        if record.status != target and not validate_transition("ai_execution", record.status, target):
            return False
        return reconcile_task_outbox_conflict(Path(self.db_path), seq=int(seq), expected_reason=reason)
