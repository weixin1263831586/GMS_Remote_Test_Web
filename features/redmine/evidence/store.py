"""Evidence snapshot/artifact persistence (per-owner SQLite).

Evidence data is
kept strictly separate from the dashboard tables (``redmine_agent_issues``):
the dashboard keeps its summarized/2,000-char-truncated semantics, while this
store keeps byte-faithful raw evidence for the agent analysis chain.

Storage layout under ``owner_redmine_root(owner_id)``:

    evidence.sqlite3                                  (this store)
    evidence/<issue_id>/<snapshot_id>/issue.json      (raw Redmine JSON bytes)
    evidence/<issue_id>/<snapshot_id>/manifest.json   (normalized manifest)
    evidence/<issue_id>/<snapshot_id>/attachments/<artifact_id>/<name>
    evidence/<issue_id>/<snapshot_id>/derived/<artifact_id>.txt
    evidence/<issue_id>/<snapshot_id>/validators/<artifact_id>.json

The ``validators/`` sidecar records the strong entity-tag and a non-secret
fingerprint of the URL the original came from, used to revalidate that
original on a later refresh. It sits outside the ``attachments/`` member
namespace, so no stored filename can collide with it, and it is never exposed
by the artifact API.

Paths stored in the DB are relative to the owner evidence root; they are
server-internal and must never be returned to clients.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from foundation.database import open_write_sqlite
from foundation.files import sha256_file
from foundation.runtime_env import env_get
from foundation.task_lifecycle import (
    TaskKindContract,
    TaskPhase,
    TaskScope,
    idempotency_key,
    is_terminal,
    register_task_kind,
    validate_transition,
)
from foundation.task_mirror import (
    bound_task_registry,
    ensure_task_outbox,
    flush_task_outbox,
    quarantined_outbox_head,
    reconcile_task_outbox_conflict,
    register_task_outbox_glob,
    stage_task_mirror,
    summarize_task_outbox,
)
from foundation.timestamps import (
    as_utc,
    instant_time_key,
    register_sqlite_time_functions,
    utc_iso,
    utc_now,
)

from .. import users as _users


logger = logging.getLogger(__name__)
register_task_outbox_glob("redmine/by_user/*/evidence.sqlite3")


# 证据快照的生命周期由本契约声明：状态词汇、终态与可恢复性只有这一份来源，
# 保留策略与启动对账都从它派生，避免"新增状态忘了加进终态集合"这类漂移。
EVIDENCE_SNAPSHOT = register_task_kind(TaskKindContract(
    kind="evidence_snapshot",
    scope=TaskScope.ACCOUNT,
    transitions={
        "queued": {"fetching", "interrupted", "failed"},
        "fetching": {"downloading", "failed", "partial", "ready", "interrupted"},
        "downloading": {"ready", "partial", "failed", "interrupted"},
    },
    phases={
        "queued": TaskPhase.QUEUED,
        "fetching": TaskPhase.RUNNING,
        "downloading": TaskPhase.RUNNING,
        "ready": TaskPhase.SUCCEEDED,
        "partial": TaskPhase.PARTIAL,
        "failed": TaskPhase.FAILED,
        "interrupted": TaskPhase.FAILED,
    },
    terminal=frozenset({"ready", "partial", "failed", "interrupted"}),
    # 只有执行中的快照可被重启对账中断；终态永不复活。
    resumable=frozenset({"queued", "fetching", "downloading"}),
    cancellable=frozenset({"queued", "fetching", "downloading"}),
))

# 仅终态且非进行中的证据快照可回收：
#   - GMS_EVIDENCE_RETENTION_DAYS（默认 90）：按 created_at 年龄回收；
#   - GMS_EVIDENCE_MAX_SNAPSHOTS_PER_ISSUE（默认 10）：同一工单只保留最新 N 份。
# 进行中的快照（或崩溃后由启动对账处理者）永不回收。集合从契约派生，所以
# 重启对账写入的 interrupted 也在回收范围内，不会永久占用磁盘。
TERMINAL_SNAPSHOT_STATUSES = tuple(sorted(EVIDENCE_SNAPSHOT.terminal))
ORPHAN_SNAPSHOT_DIR_MIN_AGE_SECONDS = 24 * 60 * 60


def _evidence_retention_config() -> dict[str, int]:
    def _int_env(name: str, default: int, minimum: int) -> int:
        try:
            value = int(env_get(name, "") or default)
        except ValueError:
            value = default
        return max(minimum, value)

    return {
        "max_age_days": _int_env("GMS_EVIDENCE_RETENTION_DAYS", 90, 1),
        "keep_per_issue": _int_env("GMS_EVIDENCE_MAX_SNAPSHOTS_PER_ISSUE", 10, 1),
    }
# 派生文本状态与原件 status 正交：原件字节已完整下载即为 ready；派生
# （OCR/zip 索引/转码）是否可用由 derived_status 表达，避免一次 OCR
# 失败把"原件可用"误报成"证据不完整"。
#   ready   派生文本完整可用
#   partial 派生文本已生成但索引不完整（如 zip 成员超限被跳过）
#   missing 派生失败且无文本产出（OCR 依赖缺失/超时、解包失败）
#   empty   派生正常执行但零文本（无文字截图/照片），非证据缺口
# 空字符串表示该附件未参与派生（text/log 原件即 UTF-8、rejected/failed）。


def new_snapshot_id() -> str:
    return "ev_" + uuid.uuid4().hex


def new_artifact_id() -> str:
    return "art_" + uuid.uuid4().hex


class EvidenceStore:
    """SQLite persistence for one owner's evidence snapshots/artifacts."""

    def __init__(self, owner_root: Path):
        self.owner_root = Path(owner_root)
        self.evidence_dir = self.owner_root / "evidence"
        self.db_path = self.owner_root / "evidence.sqlite3"
        self._lock = threading.RLock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    # ------------------------------------------------------------------ schema

    def _connect(self) -> sqlite3.Connection:
        conn = open_write_sqlite(self.db_path)
        register_sqlite_time_functions(conn)
        return conn

    def _init_db(self) -> None:
        with self._lock, contextlib.closing(self._connect()) as conn, conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS redmine_evidence_snapshots (
                    snapshot_id TEXT PRIMARY KEY,
                    issue_id INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    source_updated_on TEXT DEFAULT '',
                    fetched_at TEXT DEFAULT '',
                    raw_json_path TEXT DEFAULT '',
                    manifest_json TEXT DEFAULT '{}',
                    content_sha256 TEXT DEFAULT '',
                    journal_count INTEGER DEFAULT 0,
                    attachment_count INTEGER DEFAULT 0,
                    downloaded_count INTEGER DEFAULT 0,
                    download_policy TEXT DEFAULT 'none',
                    error_json TEXT DEFAULT '[]',
                    actor_id TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_evidence_snapshots_issue
                    ON redmine_evidence_snapshots(issue_id, created_at);

                CREATE TABLE IF NOT EXISTS redmine_evidence_artifacts (
                    artifact_id TEXT PRIMARY KEY,
                    snapshot_id TEXT NOT NULL,
                    attachment_id TEXT DEFAULT '',
                    filename TEXT DEFAULT '',
                    original_filename TEXT DEFAULT '',
                    content_type TEXT DEFAULT '',
                    detected_content_type TEXT DEFAULT '',
                    size_bytes INTEGER DEFAULT 0,
                    declared_size INTEGER DEFAULT 0,
                    sha256 TEXT DEFAULT '',
                    stored_path TEXT DEFAULT '',
                    derived_text_path TEXT DEFAULT '',
                    derived_status TEXT DEFAULT '',
                    derived_budget INTEGER NOT NULL DEFAULT 0,
                    kind TEXT DEFAULT 'unknown',
                    status TEXT DEFAULT 'metadata',
                    error TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_evidence_artifacts_snapshot
                    ON redmine_evidence_artifacts(snapshot_id);
                CREATE INDEX IF NOT EXISTS idx_evidence_artifacts_attachment
                    ON redmine_evidence_artifacts(attachment_id);
                """
            )
            self._migrate_derived_status(conn)
            self._migrate_derived_budget(conn)
            self._migrate_snapshot_actor(conn)
            ensure_task_outbox(conn)

    def _migrate_derived_budget(self, conn: sqlite3.Connection) -> None:
        """Idempotent cross-process migration: add the derivation-budget record.

        ``derived_budget`` holds the derived-text character budget that was in
        force when the recorded derivation last ran. It is what makes "this
        index loss is only a budget effect" a checkable fact rather than a
        guess parsed out of an error string: the search-time rebuild (see
        ``fetch.repair_budget_indexes``) only re-derives after the budget
        actually changed. Historical rows keep 0 ("no attempt recorded") and
        are rebuilt once under the current budget.
        """
        conn.execute("BEGIN IMMEDIATE")
        try:
            columns = {
                str(row["name"])
                for row in conn.execute(
                    "PRAGMA table_info(redmine_evidence_artifacts)"
                )
            }
            if "derived_budget" not in columns:
                conn.execute(
                    "ALTER TABLE redmine_evidence_artifacts "
                    "ADD COLUMN derived_budget INTEGER NOT NULL DEFAULT 0"
                )
        except Exception:
            conn.rollback()
            raise
        conn.commit()

    def _migrate_snapshot_actor(self, conn: sqlite3.Connection) -> None:
        """Idempotent cross-process migration: add the snapshot actor column.

        A snapshot table created before actor attribution has no ``actor_id``
        while the registry projection reads it on every status change, so the
        legacy column is added under the same write lock used by the other
        migrations. Historical rows keep an empty actor and stay out of the
        shared registry rather than borrowing the owner's identity.
        """
        conn.execute("BEGIN IMMEDIATE")
        try:
            columns = {
                str(row["name"])
                for row in conn.execute(
                    "PRAGMA table_info(redmine_evidence_snapshots)"
                )
            }
            if "actor_id" not in columns:
                conn.execute(
                    "ALTER TABLE redmine_evidence_snapshots "
                    "ADD COLUMN actor_id TEXT NOT NULL DEFAULT ''"
                )
        except Exception:
            conn.rollback()
            raise
        conn.commit()

    def _migrate_derived_status(self, conn: sqlite3.Connection) -> None:
        """Idempotent cross-process migration: add derived_status, backfill.

        Process-safe per the repo architecture rule: BEGIN IMMEDIATE before
        reading the schema, then ALTER TABLE. Legacy rows marked partial
        because of a derivation failure are backfilled so historical
        snapshots keep accurate index warnings.
        """
        conn.execute("BEGIN IMMEDIATE")
        try:
            columns = {
                str(row["name"])
                for row in conn.execute(
                    "PRAGMA table_info(redmine_evidence_artifacts)"
                )
            }
            if "derived_status" not in columns:
                conn.execute(
                    "ALTER TABLE redmine_evidence_artifacts "
                    "ADD COLUMN derived_status TEXT DEFAULT ''"
                )
                # 旧语义里 status=partial 只由派生失败产生（下载失败是
                # failed），回填为 partial 保留检索索引警告的准确性。
                conn.execute(
                    "UPDATE redmine_evidence_artifacts SET derived_status = 'partial' "
                    "WHERE status = 'partial' AND derived_text_path != ''"
                )
                conn.execute(
                    "UPDATE redmine_evidence_artifacts SET derived_status = 'missing' "
                    "WHERE status = 'partial' AND derived_text_path = ''"
                )
            # 历史修复与新增列迁移解耦：0.22.62 升级库已带 derived_status
            # 列，只看列存在性会永远跳过恢复（升级部署恰恰是最需要修复的
            # 场景）。meta 标记保证任意数据库只执行一次。
            self._restore_legacy_partial_originals_once(conn)
        except Exception:
            conn.rollback()
            raise
        conn.commit()

    def _restore_legacy_partial_originals_once(self, conn: sqlite3.Connection) -> None:
        """一次性执行历史 partial 原件恢复，与新增列迁移解耦。

        标记存在即跳过；标记与恢复在同一 BEGIN IMMEDIATE 事务内读写，
        并发进程不会重复执行。恢复本身也幂等（磁盘校验通过才翻 ready），
        标记只是避免每次启动都全表校验。
        """
        conn.execute(
            "CREATE TABLE IF NOT EXISTS redmine_evidence_meta ("
            "key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        done = conn.execute(
            "SELECT value FROM redmine_evidence_meta "
            "WHERE key = 'legacy_partial_originals_restored'"
        ).fetchone()
        if done:
            return
        self._restore_legacy_partial_originals(conn)
        conn.execute(
            "INSERT INTO redmine_evidence_meta(key, value) "
            "VALUES ('legacy_partial_originals_restored', '1')"
        )

    def _restore_legacy_partial_originals(self, conn: sqlite3.Connection) -> None:
        """旧语义 status=partial 记录的原件重判定。

        新契约是"原件保存成功即 ready"，派生失败只落在 derived_status；
        历史 partial 记录必须先通过磁盘原件校验才能恢复 ready——
        摘要不符或原件缺失的记录保持 partial，绝不无条件翻绿。
        旧记录 error 字段里的派生错误原样保留，与新版"派生告警独立于
        原件状态"的语义一致。
        """
        rows = conn.execute(
            "SELECT artifact_id, stored_path, sha256, size_bytes "
            "FROM redmine_evidence_artifacts WHERE status = 'partial' AND stored_path != ''"
        ).fetchall()
        for row in rows:
            path = self.evidence_dir / str(row["stored_path"])
            if not self._original_file_verified(path, row):
                continue
            conn.execute(
                "UPDATE redmine_evidence_artifacts SET status = 'ready' "
                "WHERE artifact_id = ?",
                (str(row["artifact_id"]),),
            )

    @staticmethod
    def _original_file_verified(path: Path, row: sqlite3.Row) -> bool:
        """磁盘原件校验：优先 SHA-256，旧记录无摘要时退回字节数核对。"""
        if not path.is_file():
            return False
        expected_digest = str(row["sha256"] or "")
        if expected_digest:
            try:
                return sha256_file(path) == expected_digest
            except OSError:
                return False
        expected_size = int(row["size_bytes"] or 0)
        if expected_size <= 0:
            return False
        try:
            return path.stat().st_size == expected_size
        except OSError:
            return False

    # ---------------------------------------------------------------- retention

    def apply_retention(
        self, *, now: datetime | None = None
    ) -> dict[str, int]:
        """执行保留策略并回收磁盘，返回 {deleted_snapshots, removed_dirs}。

        回收对象（同时满足）：
        - 终态快照（ready/partial/failed）；进行中状态永不回收；
        - 按 created_at 年龄超过 GMS_EVIDENCE_RETENTION_DAYS，或同一工单
          编号超出 GMS_EVIDENCE_MAX_SNAPSHOTS_PER_ISSUE 的较旧快照。

        文件先删、DB 行后删（单事务）：中断最多留下无 DB 引用的孤儿目录，
        由 _sweep_orphan_snapshot_dirs 兜底，绝不出现 DB 行指向已删文件。
        """
        policy = _evidence_retention_config()
        now = as_utc(now, naive_timezone=None) if now is not None else utc_now()
        cutoff = (now - timedelta(days=policy["max_age_days"])).timestamp()
        with self._lock, contextlib.closing(self._connect()) as conn, conn:
            rows = conn.execute(
                f"""
                SELECT snapshot_id, issue_id, created_at
                FROM redmine_evidence_snapshots
                WHERE status IN ({", ".join("?" for _ in TERMINAL_SNAPSHOT_STATUSES)})
                ORDER BY issue_id, instant_key(created_at) DESC, rowid DESC
                """,
                list(TERMINAL_SNAPSHOT_STATUSES),
            ).fetchall()
        victims: list[tuple[str, int]] = []
        seen_per_issue: dict[int, int] = {}
        for row in rows:
            issue_id = int(row["issue_id"])
            seen_per_issue[issue_id] = seen_per_issue.get(issue_id, 0) + 1
            created = instant_time_key(row["created_at"])
            too_old = created is not None and created < cutoff
            beyond_limit = seen_per_issue[issue_id] > policy["keep_per_issue"]
            if too_old or beyond_limit:
                victims.append((str(row["snapshot_id"]), issue_id))
        removed_dirs = 0
        for snapshot_id, issue_id in victims:
            snapshot = {"issue_id": issue_id, "snapshot_id": snapshot_id}
            with contextlib.suppress(OSError):
                shutil.rmtree(self.snapshot_dir(snapshot))
            removed_dirs += 1
        if victims:
            victim_ids = [item[0] for item in victims]
            with self._lock, contextlib.closing(self._connect()) as conn, conn:
                placeholders = ", ".join("?" for _ in victim_ids)
                conn.execute(
                    f"DELETE FROM redmine_evidence_artifacts "
                    f"WHERE snapshot_id IN ({placeholders})",
                    victim_ids,
                )
                conn.execute(
                    f"DELETE FROM redmine_evidence_snapshots "
                    f"WHERE snapshot_id IN ({placeholders})",
                    victim_ids,
                )
                conn.commit()
            logger.info(
                "Evidence retention removed %d snapshots (%d dirs)",
                len(victims), removed_dirs,
            )
        removed_dirs += self._sweep_orphan_snapshot_dirs(now=now)
        return {"deleted_snapshots": len(victims), "removed_dirs": removed_dirs}

    def _sweep_orphan_snapshot_dirs(self, *, now: datetime) -> int:
        """删除无 DB 引用的快照目录（文件先删/DB 后删之间的崩溃残留）。

        mtime 未满 24h 的目录跳过，避免与正在创建中的快照竞态。
        """
        removed = 0
        cutoff = now.timestamp() - ORPHAN_SNAPSHOT_DIR_MIN_AGE_SECONDS
        try:
            issue_entries = list(os.scandir(self.evidence_dir))
        except OSError:
            return 0
        with self._lock, contextlib.closing(self._connect()) as conn, conn:
            for issue_entry in issue_entries:
                try:
                    if not issue_entry.is_dir(follow_symlinks=False):
                        continue
                    snapshot_entries = list(os.scandir(issue_entry.path))
                except OSError:
                    continue
                for entry in snapshot_entries:
                    try:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                        if entry.stat(follow_symlinks=False).st_mtime >= cutoff:
                            continue
                        referenced = conn.execute(
                            "SELECT 1 FROM redmine_evidence_snapshots "
                            "WHERE snapshot_id = ?",
                            (entry.name,),
                        ).fetchone()
                        if referenced:
                            continue
                        shutil.rmtree(entry.path)
                        removed += 1
                    except OSError:
                        logger.debug(
                            "Failed to sweep orphan evidence dir %s", entry.path
                        )
        return removed

    # --------------------------------------------------------------- snapshots

    def create_snapshot(
        self,
        *,
        issue_id: int,
        download_policy: str = "none",
        actor_id: str = "",
    ) -> dict[str, Any]:
        # A snapshot nobody acted on cannot be addressed by the shared registry,
        # and the fetch it starts would have no principal to attribute its
        # downloads to. Refuse it here rather than committing an anonymous row.
        actor = str(actor_id or "").strip()
        if not actor:
            raise ValueError("Evidence snapshot requires an explicit acting principal")
        snapshot_id = new_snapshot_id()
        created = utc_iso()
        with self._lock, contextlib.closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO redmine_evidence_snapshots (
                    snapshot_id, issue_id, status, download_policy, actor_id, created_at
                ) VALUES (?, ?, 'queued', ?, ?, ?)
                """,
                (snapshot_id, int(issue_id), str(download_policy or "none"), actor, created),
            )
            self._stage_snapshot(conn, snapshot_id, "queued")
        flush_task_outbox(self.db_path)
        maybe_apply_retention(self)
        return self.get_snapshot(snapshot_id) or {"snapshot_id": snapshot_id, "status": "queued"}

    def update_snapshot(self, snapshot_id: str, **fields: Any) -> None:
        allowed = {
            "status",
            "source_updated_on",
            "fetched_at",
            "raw_json_path",
            "manifest_json",
            "content_sha256",
            "journal_count",
            "attachment_count",
            "downloaded_count",
            "download_policy",
            "error_json",
        }
        updates: dict[str, Any] = {}
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key in ("manifest_json", "error_json") and not isinstance(value, str):
                value = json.dumps(value, ensure_ascii=False)
            updates[key] = value
        if not updates:
            return
        assignments = ", ".join(f"{key} = ?" for key in updates)
        values = [*list(updates.values()), snapshot_id]
        with self._lock, contextlib.closing(self._connect()) as conn, conn:
            if "status" in updates:
                self._reject_terminal_revival(conn, snapshot_id, str(updates["status"]))
            conn.execute(
                f"UPDATE redmine_evidence_snapshots SET {assignments} WHERE snapshot_id = ?",
                values,
            )
            if "status" in updates:
                self._stage_snapshot(conn, snapshot_id, str(updates["status"]))
        if "status" in updates:
            self._deliver_snapshot_outbox()

    def _stage_snapshot(self, conn: sqlite3.Connection, snapshot_id: str, status: str) -> None:
        owner_id = self.owner_root.name
        row = conn.execute(
            "SELECT actor_id FROM redmine_evidence_snapshots WHERE snapshot_id=?", (snapshot_id,),
        ).fetchone()
        actor_id = str(row["actor_id"] if row is not None else "").strip()
        # A legacy snapshot has no acting principal. The domain update still
        # commits, and the row stays out of the shared registry.
        if not str(owner_id or "").strip() or not actor_id:
            return
        stage_task_mirror(
            conn, "evidence_snapshot", str(snapshot_id),
            owner_id=owner_id,
            actor_id=actor_id,
            status=str(status or ""),
        )

    def _deliver_snapshot_outbox(self) -> None:
        """Flush new receipts, then repair a quarantined head this row can prove."""
        flush_task_outbox(self.db_path)
        for item in summarize_task_outbox(self.db_path).get("conflicts") or []:
            if item.get("kind") != "evidence_snapshot":
                continue
            self.repair_outbox_conflict(
                seq=int(item["seq"]),
                expected_reason=str(item.get("conflict_reason") or ""),
            )

    def repair_outbox_conflict(self, *, seq: int, expected_reason: str) -> bool:
        """Redeliver one quarantined snapshot receipt after the row proves it.

        The receipt itself is not edited. A reason that does not match the
        quarantine is refused. The projection is delivered only while the
        stored snapshot still records the quarantined status and the actor
        recorded at creation; a legacy snapshot without an acting principal
        stays out of the shared registry.
        """
        reason = str(expected_reason or "").strip()
        if not reason:
            return False
        row = quarantined_outbox_head(self.db_path, seq=seq, expected_reason=reason)
        if row is None or row["kind"] != "evidence_snapshot":
            return False
        with self._lock, contextlib.closing(self._connect()) as conn, conn:
            snapshot = conn.execute(
                "SELECT status, actor_id FROM redmine_evidence_snapshots WHERE snapshot_id=?",
                (str(row["task_id"]),),
            ).fetchone()
        owner_id = self.owner_root.name
        if (
            snapshot is None
            or str(snapshot["status"]) != str(row["status"])
            or not str(owner_id or "").strip()
            or str(snapshot["actor_id"] or "").strip() != str(row["actor_id"] or "").strip()
            or not str(snapshot["actor_id"] or "").strip()
        ):
            return False
        registry = bound_task_registry()
        if registry is None:
            return False
        durable_id = idempotency_key("evidence_snapshot", row["task_id"], owner_id=owner_id)
        record = registry.get(durable_id, owner_id=owner_id)
        if record is None or record.actor_id != str(row["actor_id"] or ""):
            return False
        target = str(row["status"])
        if record.status != target and not validate_transition("evidence_snapshot", record.status, target):
            return False
        return reconcile_task_outbox_conflict(self.db_path, seq=int(seq), expected_reason=reason)

    @staticmethod
    def _reject_terminal_revival(conn: sqlite3.Connection, snapshot_id: str, target: str) -> None:
        """A finished snapshot may only be rewritten as itself.

        Late writers (a retry racing the retention sweep, a re-run reusing a
        ready snapshot) must not move a terminal snapshot back into an active
        status: the retention policy would then delete evidence that a waiter
        is still polling, and the dashboard would report completion that never
        happened.
        """
        row = conn.execute(
            "SELECT status FROM redmine_evidence_snapshots WHERE snapshot_id = ?",
            (snapshot_id,),
        ).fetchone()
        current = str(row["status"]) if row is not None else ""
        if current and current != target and is_terminal(EVIDENCE_SNAPSHOT.kind, current):
            raise ValueError(
                f"evidence snapshot {snapshot_id} is {current} and cannot become {target}"
            )

    def get_snapshot(self, snapshot_id: str) -> dict[str, Any] | None:
        with self._lock, contextlib.closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT * FROM redmine_evidence_snapshots WHERE snapshot_id = ?",
                (str(snapshot_id or ""),),
            ).fetchone()
        if row is None:
            return None
        return self._snapshot_from_row(row)

    def latest_snapshot_for_issue(self, issue_id: int) -> dict[str, Any] | None:
        with self._lock, contextlib.closing(self._connect()) as conn, conn:
            row = conn.execute(
                """
                SELECT * FROM redmine_evidence_snapshots
                WHERE issue_id = ?
                ORDER BY instant_key(created_at) DESC, rowid DESC
                LIMIT 1
                """,
                (int(issue_id),),
            ).fetchone()
        if row is None:
            return None
        return self._snapshot_from_row(row)

    def list_snapshots_for_issue(
        self, issue_id: int, limit: int = 20
    ) -> list[dict[str, Any]]:
        """某 issue 的快照列表，最新在前（latest 端点用）。"""

        with self._lock, contextlib.closing(self._connect()) as conn, conn:
            rows = conn.execute(
                """
                SELECT * FROM redmine_evidence_snapshots
                WHERE issue_id = ?
                ORDER BY instant_key(created_at) DESC, rowid DESC
                LIMIT ?
                """,
                (int(issue_id), int(limit)),
            ).fetchall()
        return [self._snapshot_from_row(row) for row in rows]

    def list_snapshots_by_status(self, statuses: set[str]) -> list[dict[str, Any]]:
        """全部处于给定状态的快照（启动中断对账用）。"""

        if not statuses:
            return []
        placeholders = ", ".join("?" for _ in statuses)
        with self._lock, contextlib.closing(self._connect()) as conn, conn:
            rows = conn.execute(
                f"""
                SELECT * FROM redmine_evidence_snapshots
                WHERE status IN ({placeholders})
                """,
                [str(item) for item in statuses],
            ).fetchall()
        return [self._snapshot_from_row(row) for row in rows]

    @staticmethod
    def _snapshot_from_row(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        try:
            item["manifest"] = json.loads(item.pop("manifest_json") or "{}")
        except ValueError:
            item["manifest"] = {}
        try:
            item["errors"] = json.loads(item.pop("error_json") or "[]")
        except ValueError:
            item["errors"] = []
        # raw_json_path is server-internal; drop it before any API exposure.
        item.pop("raw_json_path", None)
        return item

    # --------------------------------------------------------------- artifacts

    def create_artifact(
        self,
        *,
        snapshot_id: str,
        attachment_id: str,
        filename: str,
        original_filename: str,
        content_type: str,
        kind: str,
        declared_size: int = 0,
    ) -> dict[str, Any]:
        artifact_id = new_artifact_id()
        created = utc_iso()
        with self._lock, contextlib.closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO redmine_evidence_artifacts (
                    artifact_id, snapshot_id, attachment_id, filename,
                    original_filename, content_type, kind, declared_size,
                    status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'metadata', ?)
                """,
                (
                    artifact_id,
                    str(snapshot_id),
                    str(attachment_id or ""),
                    str(filename or ""),
                    str(original_filename or ""),
                    str(content_type or ""),
                    str(kind or "unknown"),
                    int(declared_size or 0),
                    created,
                ),
            )
        return self.get_artifact(artifact_id) or {"artifact_id": artifact_id, "status": "metadata"}

    def update_artifact(self, artifact_id: str, **fields: Any) -> None:
        allowed = {
            "filename",
            "content_type",
            "detected_content_type",
            "size_bytes",
            "declared_size",
            "sha256",
            "stored_path",
            "derived_text_path",
            "derived_status",
            "derived_budget",
            "kind",
            "status",
            "error",
        }
        updates = {key: value for key, value in fields.items() if key in allowed}
        if not updates:
            return
        assignments = ", ".join(f"{key} = ?" for key in updates)
        values = [*list(updates.values()), str(artifact_id)]
        with self._lock, contextlib.closing(self._connect()) as conn, conn:
            conn.execute(
                f"UPDATE redmine_evidence_artifacts SET {assignments} WHERE artifact_id = ?",
                values,
            )

    def get_artifact(self, artifact_id: str) -> dict[str, Any] | None:
        with self._lock, contextlib.closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT * FROM redmine_evidence_artifacts WHERE artifact_id = ?",
                (str(artifact_id or ""),),
            ).fetchone()
        if row is None:
            return None
        return self._artifact_from_row(row)

    def get_artifact_by_attachment_id(
        self, attachment_id: str, *, snapshot_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Map a numeric Redmine attachment id to its latest artifact row.

        Models occasionally pass the Redmine numeric id where an ``art_*``
        evidence id is expected; resolving the alias server-side saves a
        wasted round trip (2026-09-24 brief run). Multiple snapshots of the
        same issue can register the same attachment id: the newest row wins.
        ``snapshot_id`` scopes the lookup to one snapshot. Otherwise use the
        same creation order as latest_snapshot_for_issue(), including ties;
        late artifact registration in an older snapshot must not win.
        """
        with self._lock, contextlib.closing(self._connect()) as conn, conn:
            if snapshot_id:
                row = conn.execute(
                    """
                    SELECT * FROM redmine_evidence_artifacts
                    WHERE attachment_id = ? AND snapshot_id = ?
                    ORDER BY instant_key(created_at) DESC, rowid DESC
                    LIMIT 1
                    """,
                    (str(attachment_id or ""), str(snapshot_id)),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT a.* FROM redmine_evidence_artifacts AS a
                    JOIN redmine_evidence_snapshots AS s
                      ON s.snapshot_id = a.snapshot_id
                    WHERE a.attachment_id = ?
                    ORDER BY instant_key(s.created_at) DESC, s.rowid DESC,
                             instant_key(a.created_at) DESC, a.rowid DESC
                    LIMIT 1
                    """,
                    (str(attachment_id or ""),),
                ).fetchone()
        if row is None:
            return None
        return self._artifact_from_row(row)

    def prior_ready_artifacts(
        self,
        *,
        issue_id: int,
        attachment_id: str,
        exclude_snapshot_id: str,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        """Retained, complete originals of the same issue and attachment.

        The caller decides whether one of them may be revalidated instead of
        re-sending a body; this lookup only narrows the candidates to ready
        artifacts of the same owner's store and the same issue, newest first.
        A snapshot that is still active is excluded: its bytes may still be
        changing. ``stored_path``/``redmine_source`` are returned for that
        server-side decision and inherit the internal-only contract of this
        store.
        """
        with self._lock, contextlib.closing(self._connect()) as conn, conn:
            rows = conn.execute(
                """
                SELECT a.*,
                       s.issue_id AS issue_id,
                       s.manifest_json AS snapshot_manifest_json,
                       s.status AS snapshot_status
                FROM redmine_evidence_artifacts AS a
                JOIN redmine_evidence_snapshots AS s
                  ON s.snapshot_id = a.snapshot_id
                WHERE a.attachment_id = ?
                  AND a.snapshot_id != ?
                  AND a.status = 'ready'
                  AND s.issue_id = ?
                  AND s.status IN ('ready', 'partial')
                ORDER BY instant_key(s.created_at) DESC, s.rowid DESC,
                         instant_key(a.created_at) DESC, a.rowid DESC
                LIMIT ?
                """,
                (
                    str(attachment_id or ""),
                    str(exclude_snapshot_id or ""),
                    int(issue_id),
                    int(limit),
                ),
            ).fetchall()
        candidates: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            try:
                manifest = json.loads(item.pop("snapshot_manifest_json") or "{}")
            except ValueError:
                manifest = {}
            item["redmine_source"] = str((manifest or {}).get("redmine_source") or "")
            item["snapshot_status"] = str(item.get("snapshot_status") or "")
            candidates.append(item)
        return candidates

    def ready_artifacts_by_digest(
        self,
        *,
        issue_id: int,
        attachment_id: str,
        sha256: str,
        exclude_snapshot_id: str = "",
        limit: int = 4,
    ) -> list[dict[str, Any]]:
        """Retained complete originals of one issue/attachment carrying this digest.

        Selection is content-addressed: the caller passes the digest of the
        bytes it holds, so only snapshots that retained those exact bytes can
        answer. Candidate rows must be ready artifacts of *terminal* snapshots
        (``ready``/``partial``) other than the excluded one — an active snapshot
        may still be replacing its file, and a failed one has nothing to prove.
        ``stored_path``/``derived_text_path`` are returned for trusted
        in-process callers and inherit the internal-only contract of this store.
        """
        digest = str(sha256 or "").strip().lower()
        if not digest:
            return []
        with self._lock, contextlib.closing(self._connect()) as conn, conn:
            rows = conn.execute(
                """
                SELECT a.*,
                       s.issue_id AS issue_id,
                       s.status AS snapshot_status
                FROM redmine_evidence_artifacts AS a
                JOIN redmine_evidence_snapshots AS s
                  ON s.snapshot_id = a.snapshot_id
                WHERE a.attachment_id = ?
                  AND lower(a.sha256) = ?
                  AND a.status = 'ready'
                  AND s.issue_id = ?
                  AND s.status IN ('ready', 'partial')
                  AND (? = '' OR a.snapshot_id != ?)
                ORDER BY instant_key(s.created_at) DESC, s.rowid DESC,
                         instant_key(a.created_at) DESC, a.rowid DESC
                LIMIT ?
                """,
                (
                    str(attachment_id or ""),
                    digest,
                    int(issue_id),
                    str(exclude_snapshot_id or ""),
                    str(exclude_snapshot_id or ""),
                    max(1, int(limit)),
                ),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_artifacts(self, snapshot_id: str) -> list[dict[str, Any]]:
        with self._lock, contextlib.closing(self._connect()) as conn, conn:
            rows = conn.execute(
                """
                SELECT * FROM redmine_evidence_artifacts
                WHERE snapshot_id = ?
                ORDER BY instant_key(created_at), artifact_id
                """,
                (str(snapshot_id or ""),),
            ).fetchall()
        return [self._artifact_from_row(row) for row in rows]

    def _internal_artifact_paths(self, snapshot_id: str) -> dict[str, dict[str, Any]]:
        """Server-internal stored/derived paths for one snapshot, in one query.

        Search and index repair need the on-disk location of every artifact of
        a snapshot, plus the budget its recorded derivation ran under.
        ``list_artifacts`` deliberately strips those fields so no
        API/MCP/CLI response can leak them, so this private read exposes them
        to trusted in-process callers only: per-owner store, snapshot-scoped
        query, and row order identical to ``list_artifacts`` so callers that
        walk a snapshot keep their stable ordering. Never return it to a
        client, and never join it onto an artifact payload.
        """
        with self._lock, contextlib.closing(self._connect()) as conn, conn:
            rows = conn.execute(
                """
                SELECT artifact_id, stored_path, derived_text_path, derived_budget
                FROM redmine_evidence_artifacts
                WHERE snapshot_id = ?
                ORDER BY instant_key(created_at), artifact_id
                """,
                (str(snapshot_id or ""),),
            ).fetchall()
        return {
            str(row["artifact_id"]): {
                "stored_path": str(row["stored_path"] or ""),
                "derived_text_path": str(row["derived_text_path"] or ""),
                "derived_budget": int(row["derived_budget"] or 0),
            }
            for row in rows
        }

    @staticmethod
    def _artifact_from_row(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["text_available"] = bool(item.get("derived_text_path")) or (
            item.get("kind") in {"text", "log"} and item.get("status") in {"ready", "partial"}
        )
        # Server-internal absolute paths never leave the Controller.
        item.pop("stored_path", None)
        item.pop("derived_text_path", None)
        # The recorded derivation budget is repair bookkeeping; only
        # _internal_artifact_paths exposes it to trusted in-process callers.
        item.pop("derived_budget", None)
        return item
    # -------------------------------------------------------------- file paths

    def snapshot_dir(self, snapshot: dict[str, Any]) -> Path:
        return self.evidence_dir / str(snapshot["issue_id"]) / str(snapshot["snapshot_id"])

    def resolve_internal(self, relative_path: str) -> Path:
        """Resolve a stored internal path, refusing escapes from evidence_dir."""
        base = self.evidence_dir.resolve()
        candidate = (base / str(relative_path or "")).resolve()
        if candidate != base and base not in candidate.parents:
            raise ValueError("evidence path escapes owner evidence directory")
        return candidate


_STORE_CACHE: dict[str, EvidenceStore] = {}
_STORE_LOCK = threading.Lock()

RETENTION_SWEEP_MIN_INTERVAL_SECONDS = 6 * 60 * 60
_retention_sweep_lock = threading.Lock()
_last_retention_sweep = 0.0


def maybe_apply_retention(
    store: EvidenceStore,
    *,
    min_interval: int | None = None,
) -> dict[str, int] | None:
    """限频触发保留策略（默认 6 小时一次，随新快照创建顺带执行）。

    返回 apply_retention 统计；未到限频间隔返回 None。测试可通过
    min_interval=0 强制执行。
    """
    global _last_retention_sweep
    interval = (
        RETENTION_SWEEP_MIN_INTERVAL_SECONDS
        if min_interval is None
        else min_interval
    )
    now = time.monotonic()
    with _retention_sweep_lock:
        if now - _last_retention_sweep < interval:
            return None
        _last_retention_sweep = now
    with contextlib.suppress(Exception):
        return store.apply_retention()
    return None


def owner_evidence_store(owner_id: str) -> EvidenceStore:
    """Return (and cache) the evidence store for one platform owner."""
    key = str(owner_id or "anonymous")
    with _STORE_LOCK:
        store = _STORE_CACHE.get(key)
        if store is None:
            # 动态经 users 模块解析 owner 根：测试通过 patch
            # users.owner_redmine_root 隔离数据目录，直接绑定会让
            # patch 失效、测试写进真实 data/（评审确认的泄漏路径）。
            store = EvidenceStore(_users.owner_redmine_root(key))
            _STORE_CACHE[key] = store
        return store
