"""Daily Brief 持久化（per-owner SQLite，独立于 evidence/dashboard 库）。

表结构（见 _init_db）：
- redmine_daily_brief_runs：一次晨报运行的元数据与最终报告；
- redmine_daily_brief_issues：run 内每个 issue 的分析状态与结构化结果。

幂等约束：owner_id + brief_date + mode 唯一——同一天同模式只允许一个
有效 nightly run（重复触发按状态复用/重试，见 service 层）。
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import uuid
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from typing import Any

from foundation.config_paths import sanitize_owner_id
from foundation.database import open_write_sqlite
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
    register_task_outbox_glob,
    stage_task_mirror,
    summarize_task_outbox,
)
from foundation.timestamps import register_sqlite_time_functions, utc_iso, utc_now

from ..users import owner_redmine_root
from .models import (
    DailyBriefIssue,
    DailyBriefRun,
)


register_task_outbox_glob("redmine/by_user/*/daily_brief.sqlite3")


RUN_COLUMNS = (
    "run_id", "owner_id", "actor_id", "brief_date", "mode", "status",
    "started_at", "finished_at", "snapshot_at", "snapshot_hash",
    "source_sync_status", "data_quality", "last_sync_at",
    "issue_count", "waiting_my_reply_count", "no_reply_3_days_count",
    "urgent_count", "analysis_backend", "model_name", "device_serial", "analysis_hint", "prompt_version",
    "report_json", "report_markdown", "error",
)
ISSUE_COLUMNS = (
    "run_id", "issue_id", "buckets", "priority", "priority_score",
    "fingerprint", "subject", "status", "started_at", "finished_at",
    "duration_ms", "attempt_count", "error", "error_type", "raw_response",
    "result",
)
TERMINAL_RUN_STATUSES = frozenset({"completed", "partial", "failed", "cancelled"})
# The same run id is reused when a finished report is queued again, so none of
# these statuses is immutable in the shared registry. The run row remains the
# domain record; the registry only receives the committed status.
DAILY_BRIEF_RUN = register_task_kind(TaskKindContract(
    kind="daily_brief_run",
    scope=TaskScope.ACCOUNT,
    transitions={
        "pending": {"snapshotting", "analyzing", "completed", "partial"},
        "snapshotting": {"analyzing", "completed", "partial"},
        "analyzing": {"snapshotting", "completed", "partial"},
        "completed": set(),
        "partial": set(),
        "failed": set(),
        "cancelled": set(),
    },
    global_targets=frozenset({"pending", "failed", "cancelled"}),
    phases={
        "pending": TaskPhase.QUEUED,
        "snapshotting": TaskPhase.RUNNING,
        "analyzing": TaskPhase.RUNNING,
        "completed": TaskPhase.SUCCEEDED,
        "partial": TaskPhase.PARTIAL,
        "failed": TaskPhase.FAILED,
        "cancelled": TaskPhase.CANCELLED,
    },
    terminal=frozenset(),
    resumable=frozenset({"pending", "snapshotting", "analyzing"}),
    cancellable=frozenset({"pending", "snapshotting", "analyzing"}),
    idempotent_updates=True,
))
JOB_KINDS = frozenset({"run", "issue"})
# 租约过期/Worker 中断只把任务放回队列，attempt_count 在 claim 时递增。
# 没有上限时，一个每次都让进程崩溃的问题工单会被无限重试并独占 Worker。
MAX_JOB_ATTEMPTS = 5


def canonical_owner_id(owner_id: str) -> str:
    """owner 身份统一收敛为 sanitize 后的目录名（与库所在目录一致）。

    历史上 Web 匿名会话以原始 display id（``user@ip``）写 runs，而
    systemd/CLI 以 sanitize 后的目录名写入——同一 per-owner 库出现两种
    owner_id 字符串，按 owner_id 过滤的读端点因此查不到定时任务写入的
    晨报（UI 显示「暂无每日晨报」）。所有读写一律先经此函数规范化。
    """
    return sanitize_owner_id(owner_id)


def _new_job_id() -> str:
    return "dbj_" + uuid.uuid4().hex


def new_run_id() -> str:
    return "db_" + uuid.uuid4().hex


def _stage_daily_brief_run(
    conn: sqlite3.Connection, run_id: str, status: str, owner_id: str, actor_id: str,
) -> None:
    owner = str(owner_id or "").strip()
    actor = str(actor_id or "").strip()
    target = str(status or "").strip()
    if run_id and owner and actor and target in DAILY_BRIEF_RUN.phases:
        stage_task_mirror(conn, "daily_brief_run", str(run_id), owner_id=owner,
                          actor_id=actor, status=target)


def _project_run_status(conn: sqlite3.Connection, run_id: str, expected: str) -> None:
    row = conn.execute(
        "SELECT owner_id, actor_id, status FROM redmine_daily_brief_runs WHERE run_id=?",
        (run_id,),
    ).fetchone()
    if row is not None and str(row["status"]) == expected:
        _stage_daily_brief_run(
            conn, run_id, expected, str(row["owner_id"] or ""), str(row["actor_id"] or ""),
        )


class DailyBriefIssueHistoryActiveError(RuntimeError):
    """该单号仍有排队/执行中的分析任务，禁止删除其历史记录。"""


class DailyBriefRepository:
    """一个 owner 一个实例；线程安全由 RLock + SQLite 自身保证。"""

    # 当前 schema 版本（PRAGMA user_version）：每次改 _init_db 表结构必须 +1，
    # 旧库下次启动重放迁移；版本历史见 docs/redmine-daily-brief.md。
    # runs 表从 schema 6 起包含 actor_id（account task 必须带显式 actor）。
    _SCHEMA_VERSION = 6

    def __init__(self, owner_root: Path):
        self.owner_root = Path(owner_root)
        self.db_path = self.owner_root / "daily_brief.sqlite3"
        self._lock = threading.RLock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    # ------------------------------------------------------------------ schema

    # 连接时自检（契约同 knowledge_schema/repository.schema）：data/ 清空或
    # 旧备份恢复后，缓存的仓库实例仍指向同名路径，重开连接必须能重建表，
    # 而不是让后续查询以 "no such table" 失败。
    _REQUIRED_TABLES = frozenset({
        'redmine_daily_brief_runs',
        'redmine_daily_brief_issues',
        'redmine_daily_brief_snapshots',
        'redmine_daily_brief_jobs',
        'redmine_daily_brief_ai_executions',
    })

    def _open_connection(self) -> sqlite3.Connection:
        conn = open_write_sqlite(self.db_path)
        register_sqlite_time_functions(conn)
        return conn

    def _connect(self) -> sqlite3.Connection:
        conn = self._open_connection()
        existing_tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        if not self._REQUIRED_TABLES.issubset(existing_tables):
            conn.close()
            self._init_db()
            conn = self._open_connection()
        return conn

    def _init_db(self) -> None:
        with self._lock, closing(self._open_connection()) as conn, conn:
            conn.execute("PRAGMA journal_mode=WAL")
            # 跨进程 schema 迁移必须持有 SQLite 写锁：Web/worker/systemd/CLI
            # 可能并发初始化同一库，进程内 _lock 覆盖不了 TOCTOU（并发
            # ALTER TABLE 会以 duplicate column name 失败）。先 BEGIN IMMEDIATE
            # 拿写锁，再读 schema、再迁移，每步幂等（列存在检查在写锁内进行）。
            # 版本用 PRAGMA user_version：当前版本直接走快路径跳过全部 DDL；
            # 意外回退/丢失也能安全重放。
            conn.execute("BEGIN IMMEDIATE")
            current_version = conn.execute("PRAGMA user_version").fetchone()[0]
            if current_version == self._SCHEMA_VERSION:
                ensure_task_outbox(conn)
                conn.commit()
                return
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS redmine_daily_brief_runs (
                    run_id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    actor_id TEXT NOT NULL DEFAULT '',
                    brief_date TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    started_at TEXT NOT NULL DEFAULT '',
                    finished_at TEXT NOT NULL DEFAULT '',
                    snapshot_at TEXT NOT NULL DEFAULT '',
                    snapshot_hash TEXT NOT NULL DEFAULT '',
                    source_sync_status TEXT NOT NULL DEFAULT '',
                    issue_count INTEGER NOT NULL DEFAULT 0,
                    waiting_my_reply_count INTEGER NOT NULL DEFAULT 0,
                    no_reply_3_days_count INTEGER NOT NULL DEFAULT 0,
                    urgent_count INTEGER NOT NULL DEFAULT 0,
                    analysis_backend TEXT NOT NULL DEFAULT '',
                    model_name TEXT NOT NULL DEFAULT '',
                    device_serial TEXT NOT NULL DEFAULT '',
                    analysis_hint TEXT NOT NULL DEFAULT '',
                    prompt_version TEXT NOT NULL DEFAULT '',
                    report_json TEXT NOT NULL DEFAULT '{}',
                    report_markdown TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_brief_runs_identity
                ON redmine_daily_brief_runs(owner_id, brief_date, mode)
                """
            )
            # 协作式取消：API 写标志位，执行循环轮询后收敛为 cancelled。
            # 幂等迁移——旧库补列，新库建表语句本身也不含此列（控制面
            # 状态不属于 RUN_COLUMNS 数据面，避免经 update_run 被覆写）。
            try:
                conn.execute(
                    "ALTER TABLE redmine_daily_brief_runs "
                    "ADD COLUMN cancel_requested INTEGER NOT NULL DEFAULT 0"
                )
            except sqlite3.OperationalError:
                pass  # column already exists
            if "actor_id" not in {
                row["name"] for row in conn.execute("PRAGMA table_info(redmine_daily_brief_runs)")
            }:
                conn.execute(
                    "ALTER TABLE redmine_daily_brief_runs "
                    "ADD COLUMN actor_id TEXT NOT NULL DEFAULT ''"
                )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS redmine_daily_brief_issues (
                    run_id TEXT NOT NULL,
                    issue_id INTEGER NOT NULL,
                    buckets TEXT NOT NULL DEFAULT '[]',
                    priority TEXT NOT NULL DEFAULT 'P3',
                    priority_score INTEGER NOT NULL DEFAULT 0,
                    fingerprint TEXT NOT NULL DEFAULT '',
                    subject TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    started_at TEXT NOT NULL DEFAULT '',
                    finished_at TEXT NOT NULL DEFAULT '',
                    duration_ms INTEGER NOT NULL DEFAULT 0,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    error TEXT NOT NULL DEFAULT '',
                    error_type TEXT NOT NULL DEFAULT '',
                    raw_response TEXT NOT NULL DEFAULT '',
                    result TEXT NOT NULL DEFAULT '{}',
                    PRIMARY KEY (run_id, issue_id)
                )
                """
            )
            # 旧库迁移：subject 列（2026-09 新增，供 UI 单行标题展示）。
            issue_cols = {row[1] for row in conn.execute(
                "PRAGMA table_info(redmine_daily_brief_issues)"
            )}
            if "subject" not in issue_cols:
                conn.execute(
                    "ALTER TABLE redmine_daily_brief_issues "
                    "ADD COLUMN subject TEXT NOT NULL DEFAULT ''"
                )
            # 冻结快照持久化：快照 JSON 与 run 分表存储，进程崩溃后重试
            # 复用同一份输入事实（冻结快照持久化修复）。
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS redmine_daily_brief_snapshots (
                    run_id TEXT PRIMARY KEY,
                    snapshot_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                )
                """
            )
            # 旧库迁移：source_sync_status 列（pre-sync 失败可见性）。
            run_cols = {row[1] for row in conn.execute(
                "PRAGMA table_info(redmine_daily_brief_runs)"
            )}
            if "source_sync_status" not in run_cols:
                conn.execute(
                    "ALTER TABLE redmine_daily_brief_runs "
                    "ADD COLUMN source_sync_status TEXT NOT NULL DEFAULT ''"
                )
            # 旧库迁移：数据新鲜度拆分（execution status ≠ data quality）。
            for column in ("data_quality", "last_sync_at"):
                if column not in run_cols:
                    conn.execute(
                        f"ALTER TABLE redmine_daily_brief_runs "
                        f"ADD COLUMN {column} TEXT NOT NULL DEFAULT ''"
                    )
            if "device_serial" not in run_cols:
                conn.execute(
                    "ALTER TABLE redmine_daily_brief_runs "
                    "ADD COLUMN device_serial TEXT NOT NULL DEFAULT ''"
                )
            if "analysis_hint" not in run_cols:
                conn.execute(
                    "ALTER TABLE redmine_daily_brief_runs "
                    "ADD COLUMN analysis_hint TEXT NOT NULL DEFAULT ''"
                )
            # 历史取消只收敛了 run，遗留 issue 仍为 pending/running，UI 会
            # 优先展示成“排队中”。一次性收敛这些不可能再执行的条目。
            now = utc_iso()
            conn.execute(
                "UPDATE redmine_daily_brief_issues SET status='cancelled', "
                "finished_at=CASE WHEN finished_at='' THEN ? ELSE finished_at END, "
                "error='', error_type='' "
                "WHERE status IN ('pending','running') AND EXISTS ("
                "SELECT 1 FROM redmine_daily_brief_runs AS run "
                "WHERE run.run_id=redmine_daily_brief_issues.run_id "
                "AND run.status='cancelled')",
                (now,),
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS redmine_daily_brief_jobs (
                    job_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    issue_id INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'queued',
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    worker_id TEXT NOT NULL DEFAULT '',
                    lease_token TEXT NOT NULL DEFAULT '',
                    lease_expires_at TEXT NOT NULL DEFAULT '',
                    requested_at TEXT NOT NULL DEFAULT '',
                    started_at TEXT NOT NULL DEFAULT '',
                    finished_at TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT ''
                )
                """
            )
            # 旧库迁移：lease_token 列（2026-09 加入，防旧 Worker 在租约
            # 被新 Worker 重新获取后覆盖新状态）。
            job_cols = {row[1] for row in conn.execute(
                "PRAGMA table_info(redmine_daily_brief_jobs)"
            )}
            if "lease_token" not in job_cols:
                conn.execute(
                    "ALTER TABLE redmine_daily_brief_jobs "
                    "ADD COLUMN lease_token TEXT NOT NULL DEFAULT ''"
                )
            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_brief_jobs_active
                ON redmine_daily_brief_jobs(run_id, kind, issue_id)
                WHERE status IN ('queued', 'running')
                """
            )
            # AI 执行轨迹（每次 attempt 一行）：session_id / tool trace 摘要 /
            # token usage。完整输出留在 kkagent session，本表只存证据索引。
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS redmine_daily_brief_ai_executions (
                    execution_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    issue_id INTEGER NOT NULL,
                    attempt_no INTEGER NOT NULL DEFAULT 1,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL DEFAULT '',
                    finished_at TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_brief_ai_exec_run_issue
                ON redmine_daily_brief_ai_executions(run_id, issue_id)
                """
            )
            # owner 身份规范化回填。per-owner 库可能同时存在原始 display
            # id（user@ip，Web 写入）与 sanitize 目录名（systemd/CLI 写入）两种
            # owner_id，按 owner 过滤会丢对方写入的 run。统一改写为 canonical；
            # 与既有 canonical 行冲突的 legacy run 连同子表记录一起删除。
            for (raw_owner,) in conn.execute(
                "SELECT DISTINCT owner_id FROM redmine_daily_brief_runs"
            ).fetchall():
                canon = sanitize_owner_id(raw_owner)
                if canon == raw_owner:
                    continue
                stale_run_ids = [
                    row[0] for row in conn.execute(
                        "SELECT run_id FROM redmine_daily_brief_runs AS legacy "
                        "WHERE legacy.owner_id=? AND EXISTS ("
                        "SELECT 1 FROM redmine_daily_brief_runs AS twin "
                        "WHERE twin.owner_id=? "
                        "AND twin.brief_date=legacy.brief_date "
                        "AND twin.mode=legacy.mode)",
                        (raw_owner, canon),
                    )
                ]
                for stale_run_id in stale_run_ids:
                    for table in (
                        "redmine_daily_brief_issues",
                        "redmine_daily_brief_snapshots",
                        "redmine_daily_brief_jobs",
                        "redmine_daily_brief_ai_executions",
                    ):
                        conn.execute(
                            f"DELETE FROM {table} WHERE run_id=?", (stale_run_id,)
                        )
                    conn.execute(
                        "DELETE FROM redmine_daily_brief_runs WHERE run_id=?",
                        (stale_run_id,),
                    )
                conn.execute(
                    "UPDATE redmine_daily_brief_runs SET owner_id=? WHERE owner_id=?",
                    (canon, raw_owner),
                )
            # 全部迁移完成后盖章：后续启动走快路径，不再重复 DDL。
            # user_version 在同一写事务内设置，崩溃回滚后自然重放迁移。
            ensure_task_outbox(conn)
            conn.execute(f"PRAGMA user_version = {self._SCHEMA_VERSION}")
            conn.commit()

    # ------------------------------------------------------------------ runs

    def create_run(self, run: DailyBriefRun) -> DailyBriefRun | None:
        """插入 run；同 owner+date+mode 已存在时返回既有记录（幂等）。

        跨进程一致性由 SQLite 承担：ON CONFLICT DO NOTHING 的原子插入
        代替 SELECT→判断→INSERT（Web 进程、Worker、nightly/delta CLI 可能
        并发创建同一 owner+date+mode 的 run，Python 进程内锁无法覆盖）。
        """
        run.owner_id = canonical_owner_id(run.owner_id)
        now = utc_iso()
        try:
            with self._lock, closing(self._connect()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                cursor = conn.execute(
                    f"INSERT INTO redmine_daily_brief_runs ({', '.join(RUN_COLUMNS)}, created_at, updated_at) "
                    f"VALUES ({', '.join('?' * len(RUN_COLUMNS))}, ?, ?) "
                    "ON CONFLICT(owner_id, brief_date, mode) DO NOTHING",
                    [*self._run_params(run), now, now],
                )
                if cursor.rowcount == 1:
                    _stage_daily_brief_run(
                        conn, run.run_id, run.status, run.owner_id, run.actor_id,
                    )
                    return run
                row = conn.execute(
                    "SELECT * FROM redmine_daily_brief_runs WHERE owner_id=? AND brief_date=? AND mode=?",
                    (run.owner_id, run.brief_date, run.mode),
                ).fetchone()
                return self._row_to_run(row) if row else None
        finally:
            self._deliver_outbox()

    def get_run(self, run_id: str) -> DailyBriefRun | None:
        with closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT * FROM redmine_daily_brief_runs WHERE run_id=?", (run_id,)
            ).fetchone()
            return self._row_to_run(row) if row else None

    def find_run(self, owner_id: str, brief_date: str, mode: str) -> DailyBriefRun | None:
        owner_id = canonical_owner_id(owner_id)
        with closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT * FROM redmine_daily_brief_runs WHERE owner_id=? AND brief_date=? AND mode=?",
                (owner_id, brief_date, mode),
            ).fetchone()
            return self._row_to_run(row) if row else None

    def latest_run(self, owner_id: str, brief_date: str | None = None) -> DailyBriefRun | None:
        """The run the dashboard should display for the latest brief date.

        Display priority within the latest date: in-flight manual run
        （重新分析全部 must stay visible while running）> terminal manual run
        （replacement report, not an incremental refresh）> full nightly run
        （a delta must never hide it）> delta; cancelled/failed manual never
        outranks nightly.
        """
        owner_id = canonical_owner_id(owner_id)
        display_rank = (
            "CASE "
            "WHEN mode='manual' AND status IN ('pending','snapshotting','analyzing') THEN 0 "
            "WHEN mode='manual' AND status IN ('completed','partial') THEN 1 "
            "WHEN mode='nightly' THEN 2 "
            "ELSE 3 END"
        )
        with closing(self._connect()) as conn, conn:
            if brief_date:
                row = conn.execute(
                    "SELECT * FROM redmine_daily_brief_runs WHERE owner_id=? AND brief_date=? "
                    f"AND mode NOT LIKE 'issue:%' ORDER BY {display_rank}, "
                    "started_at DESC, rowid DESC LIMIT 1",
                    (owner_id, brief_date),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM redmine_daily_brief_runs WHERE owner_id=? AND mode NOT LIKE 'issue:%' "
                    f"ORDER BY brief_date DESC, {display_rank}, "
                    "started_at DESC, rowid DESC LIMIT 1",
                    (owner_id,),
                ).fetchone()
            return self._row_to_run(row) if row else None

    def latest_active_issue_run(self, owner_id: str) -> DailyBriefRun | None:
        """Return the owner's newest in-flight standalone issue analysis."""
        owner_id = canonical_owner_id(owner_id)
        with closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT * FROM redmine_daily_brief_runs WHERE owner_id=? "
                "AND mode LIKE 'issue:%' "
                "AND status IN ('pending', 'snapshotting', 'analyzing') "
                "AND EXISTS (SELECT 1 FROM redmine_daily_brief_jobs AS job "
                "WHERE job.run_id=redmine_daily_brief_runs.run_id "
                "AND job.status IN ('queued','running')) "
                "ORDER BY instant_key(started_at) DESC, rowid DESC LIMIT 1",
                (owner_id,),
            ).fetchone()
            return self._row_to_run(row) if row else None

    def latest_issue_runs(self, owner_id: str, limit: int = 30) -> list[DailyBriefRun]:
        """Return the newest saved standalone analysis for each Redmine issue.

        Standalone full analyses have a versioned mode (``issue:<id>:full:…``)
        while earlier installations used ``issue:<id>``.  Grouping here keeps
        both formats visible as one history entry per Redmine number.
        """
        owner_id = canonical_owner_id(owner_id)
        with closing(self._connect()) as conn, conn:
            rows = conn.execute(
                "SELECT * FROM redmine_daily_brief_runs WHERE owner_id=? "
                "AND mode LIKE 'issue:%' "
                "ORDER BY instant_key(started_at) DESC, rowid DESC",
                (owner_id,),
            ).fetchall()
        latest: dict[int, DailyBriefRun] = {}
        for row in rows:
            match = re.match(r"^issue:(\d+)(?::|$)", str(row["mode"] or ""))
            if not match:
                continue
            issue_id = int(match.group(1))
            if issue_id not in latest:
                latest[issue_id] = self._row_to_run(row)
            if len(latest) >= max(1, min(int(limit), 100)):
                break
        return list(latest.values())

    def latest_issue_run(
        self, owner_id: str, issue_id: int, *, output_style: str | None = None,
    ) -> DailyBriefRun | None:
        """Newest standalone analysis for one issue, including legacy runs."""
        # Do not route this through the bounded history view: an older issue
        # must still be found when a user enters its exact Redmine number.
        owner_id = canonical_owner_id(owner_id)
        with closing(self._connect()) as conn, conn:
            rows = conn.execute(
                "SELECT * FROM redmine_daily_brief_runs WHERE owner_id=? "
                "AND mode LIKE ? ORDER BY instant_key(started_at) DESC, rowid DESC",
                (owner_id, f"issue:{int(issue_id)}%"),
            ).fetchall()
        for row in rows:
            run = self._row_to_run(row)
            match = re.match(r"^issue:(\d+)(?::|$)", run.mode)
            if match and int(match.group(1)) == int(issue_id) and (
                output_style is None or run.output_style == output_style
            ):
                return run
        return None

    def delete_issue_history(self, owner_id: str, issue_id: int) -> int:
        """Delete every standalone-analysis record of one Redmine issue.

        覆盖版本化（``issue:<id>:full:…``）与旧格式（``issue:<id>``）的全部
        run 及其 issues/snapshots/jobs/AI 执行明细；返回删除的 run 数。
        仍处于 queued/running 的分析任务必须先停止——活跃 Job 的终态回写
        会重建记录（外部删除请求随后表现为「任务已完成但记录消失」的
        竞态），因此这里显式拒绝而不是静默部分删除。
        """
        owner_id = canonical_owner_id(owner_id)
        run_ids: list[str] = []
        with self._lock, closing(self._connect()) as conn, conn:
            # Serialize the active-job check with enqueue/claim across
            # independent Web and Worker connections.
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT * FROM redmine_daily_brief_runs WHERE owner_id=? "
                "AND mode LIKE ?",
                # 前缀 LIKE 预筛（命中 issue:<id> 与 issue:<id>:...），
                # issue:<id>0 这类更长的单号由下方正则按完整段排除。
                (owner_id, f"issue:{int(issue_id)}%"),
            ).fetchall()
            for row in rows:
                run = self._row_to_run(row)
                match = re.match(r"^issue:(\d+)(?::|$)", run.mode)
                if match and int(match.group(1)) == int(issue_id):
                    run_ids.append(run.run_id)
            if not run_ids:
                return 0
            active = conn.execute(
                "SELECT COUNT(*) FROM redmine_daily_brief_jobs "
                f"WHERE run_id IN ({', '.join('?' * len(run_ids))}) "
                "AND status IN ('queued','running')",
                run_ids,
            ).fetchone()[0]
            if int(active or 0) > 0:
                raise DailyBriefIssueHistoryActiveError(
                    f"issue {int(issue_id)} still has a queued or running analysis"
                )
            for run_id in run_ids:
                for table in (
                    "redmine_daily_brief_issues",
                    "redmine_daily_brief_snapshots",
                    "redmine_daily_brief_jobs",
                    "redmine_daily_brief_ai_executions",
                ):
                    conn.execute(f"DELETE FROM {table} WHERE run_id=?", (run_id,))
                conn.execute(
                    "DELETE FROM redmine_daily_brief_runs WHERE run_id=?", (run_id,)
                )
            return len(run_ids)

    def latest_issue_run_with_report(
        self, owner_id: str, issue_id: int, *, exclude_run_id: str = ""
    ) -> tuple[DailyBriefRun, DailyBriefIssue] | None:
        """Return the newest standalone run that still has a displayable report.

        A cancelled retry may be newer than a prior completed conclusion. Keep
        the retry as the row's execution state, but allow the UI to retain the
        earlier report rather than making the conclusion appear deleted.
        """
        owner_id = canonical_owner_id(owner_id)
        with closing(self._connect()) as conn, conn:
            rows = conn.execute(
                "SELECT * FROM redmine_daily_brief_runs WHERE owner_id=? "
                "AND mode LIKE ? ORDER BY instant_key(started_at) DESC, rowid DESC",
                (owner_id, f"issue:{int(issue_id)}%"),
            ).fetchall()
            for row in rows:
                run = self._row_to_run(row)
                if run.run_id == exclude_run_id:
                    continue
                match = re.match(r"^issue:(\d+)(?::|$)", run.mode)
                if not match or int(match.group(1)) != int(issue_id):
                    continue
                issue_row = conn.execute(
                    "SELECT * FROM redmine_daily_brief_issues "
                    "WHERE run_id=? AND issue_id=?",
                    (run.run_id, issue_id),
                ).fetchone()
                if issue_row is None:
                    continue
                issue = self._row_to_issue(issue_row)
                if str((issue.result or {}).get("detailed_report") or "").strip():
                    return run, issue
        return None

    def update_run(self, run: DailyBriefRun, *, lease_token: str | None = None) -> bool:
        """Persist a run. A terminal status needs the live lease after a job is claimed."""
        run.owner_id = canonical_owner_id(run.owner_id)
        now = utc_iso()
        try:
            with self._lock, closing(self._connect()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                if (
                    run.status in TERMINAL_RUN_STATUSES
                    and not self._terminal_status_holds_lease(conn, run.run_id, lease_token)
                ):
                    return False
                cursor = conn.execute(
                    f"UPDATE redmine_daily_brief_runs SET {', '.join(f'{c}=?' for c in RUN_COLUMNS)}, "
                    "updated_at=? WHERE run_id=?",
                    [*self._run_params(run), now, run.run_id],
                )
                if cursor.rowcount:
                    _stage_daily_brief_run(
                        conn, run.run_id, run.status, run.owner_id, run.actor_id,
                    )
                return bool(cursor.rowcount)
        finally:
            self._deliver_outbox()

    @staticmethod
    def _terminal_status_holds_lease(
        conn: sqlite3.Connection, run_id: str, lease_token: str | None,
    ) -> bool:
        """A claimed generation is the only writer of a terminal run status.

        A queued job that has never been claimed does not fence an in-process
        execution. Once a lease exists, a lost or older token cannot commit.
        """
        rows = conn.execute(
            """SELECT status, lease_token, lease_expires_at, attempt_count
               FROM redmine_daily_brief_jobs
               WHERE run_id=? AND status IN ('queued', 'running')""",
            (run_id,),
        ).fetchall()
        if not rows:
            return True
        now = utc_iso()
        presented = str(lease_token or "")
        execution_issued = False
        for row in rows:
            token = str(row["lease_token"] or "")
            expiry = str(row["lease_expires_at"] or "")
            live = row["status"] == "running" and token != "" and expiry > now
            if live and presented == token:
                return True
            if int(row["attempt_count"] or 0) > 0 or token or row["status"] == "running":
                execution_issued = True
        return not execution_issued

    @staticmethod
    def _fail_run_for_job(
        conn: sqlite3.Connection, run_id: str, kind: str, issue_id: int, error: str
    ) -> None:
        """收敛放弃重试的 job 所属 run/issue（调用方持有写事务）。

        run-job 与单号 run 的 issue-job 拥有 run 终态收敛权；批量 run 中的
        issue-job 只收敛自身 issue 行，避免和 run-job 竞争 run 终态。
        """
        if kind == "run":
            conn.execute(
                "UPDATE redmine_daily_brief_runs SET status='failed',error=?,"
                "finished_at=?,updated_at=? WHERE run_id=? AND status NOT IN "
                "('completed','partial','failed','cancelled')",
                (error[:1000], utc_iso(), utc_iso(), run_id),
            )
            conn.execute(
                "UPDATE redmine_daily_brief_issues SET status='failed',finished_at=?,error=? "
                "WHERE run_id=? AND status IN ('pending','snapshotting','analyzing','running')",
                (utc_iso(), error[:1000], run_id),
            )
            _project_run_status(conn, run_id, "failed")
            return
        conn.execute(
            "UPDATE redmine_daily_brief_issues SET status='failed',finished_at=?,error=? "
            "WHERE run_id=? AND issue_id=? AND status IN "
            "('pending','snapshotting','analyzing','running')",
            (utc_iso(), error[:1000], run_id, int(issue_id or 0)),
        )
        conn.execute(
            "UPDATE redmine_daily_brief_runs SET status='failed',error=?,"
            "finished_at=?,updated_at=? WHERE run_id=? AND status='pending' "
            "AND mode LIKE 'issue:%'",
            (error[:1000], utc_iso(), utc_iso(), run_id),
        )
        _project_run_status(conn, run_id, "failed")

    # ------------------------------------------------------------------ cancel

    def request_cancel(self, run_id: str) -> bool:
        """Request cooperative cancellation; no-op for terminal runs.

        独立于 update_run 走专用语句：cancel_requested 是控制面标志，
        不进 RUN_COLUMNS，避免执行循环每次 upsert run 时把它写回 0。
        """
        with self._lock, closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                "UPDATE redmine_daily_brief_runs SET cancel_requested=1, "
                f"updated_at=? WHERE run_id=? AND status NOT IN "
                f"({', '.join('?' * len(TERMINAL_RUN_STATUSES))})",
                (utc_iso(), run_id, *TERMINAL_RUN_STATUSES),
            )
            return bool(cursor.rowcount)

    def cancel_queued_issue_run(self, run_id: str) -> bool:
        """Immediately converge an unclaimed standalone issue run to cancelled.

        A queued job has no Worker process to observe ``cancel_requested`` yet.
        Leaving it pending makes the UI revert to “排队中” after refresh and
        can let a later Worker run work the user already stopped. Running jobs
        remain cooperative: their Worker owns the final transition.
        """
        try:
            with self._lock, closing(self._connect()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                run = conn.execute(
                    "SELECT mode, status FROM redmine_daily_brief_runs WHERE run_id=?",
                    (run_id,),
                ).fetchone()
                if run is None or not str(run["mode"] or "").startswith("issue:"):
                    return False
                if run["status"] in TERMINAL_RUN_STATUSES:
                    return False
                running = conn.execute(
                    "SELECT 1 FROM redmine_daily_brief_jobs "
                    "WHERE run_id=? AND status='running' LIMIT 1",
                    (run_id,),
                ).fetchone()
                if running is not None:
                    return False
                now = utc_iso()
                conn.execute(
                    "UPDATE redmine_daily_brief_jobs SET status='cancelled', "
                    "finished_at=?, error='cancelled before execution' "
                    "WHERE run_id=? AND status='queued'",
                    (now, run_id),
                )
                conn.execute(
                    "UPDATE redmine_daily_brief_issues SET status='cancelled', "
                    "finished_at=?, error='', error_type='' "
                    "WHERE run_id=? AND status IN ('pending','running')",
                    (now, run_id),
                )
                cursor = conn.execute(
                    "UPDATE redmine_daily_brief_runs SET status='cancelled', error='', "
                    "finished_at=?, updated_at=? WHERE run_id=?",
                    (now, now, run_id),
                )
                if cursor.rowcount:
                    _project_run_status(conn, run_id, "cancelled")
                return bool(cursor.rowcount)
        finally:
            self._deliver_outbox()

    def is_cancel_requested(self, run_id: str) -> bool:
        with closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT cancel_requested FROM redmine_daily_brief_runs WHERE run_id=?",
                (run_id,),
            ).fetchone()
            return bool(row and row["cancel_requested"])

    def clear_cancel(self, run_id: str) -> None:
        """复用 run 重新执行前清除取消标志（见 _reset_run_for_retry）。"""
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE redmine_daily_brief_runs SET cancel_requested=0, "
                "updated_at=? WHERE run_id=?",
                (utc_iso(), run_id),
            )

    # ------------------------------------------------------------------ issues

    def upsert_issue(self, issue: DailyBriefIssue) -> None:
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                f"INSERT OR REPLACE INTO redmine_daily_brief_issues ({', '.join(ISSUE_COLUMNS)}) "
                f"VALUES ({', '.join('?' * len(ISSUE_COLUMNS))})",
                self._issue_params(issue),
            )

    def list_issues(self, run_id: str) -> list[DailyBriefIssue]:
        with closing(self._connect()) as conn, conn:
            rows = conn.execute(
                "SELECT * FROM redmine_daily_brief_issues WHERE run_id=? "
                "ORDER BY priority_score DESC, issue_id ASC",
                (run_id,),
            ).fetchall()
            return [self._row_to_issue(row) for row in rows]

    def update_issue_display_subjects(self, subjects: dict[int, str]) -> int:
        """刷新展示层标题（当前 owner 库内该单号的全部展示记录）。

        晨报/单号分析条目按 run 各存一份 subject；同一单号可能出现在多个
        历史 run 里，这里一次全部换新。返回更新的行数。
        """
        changed = 0
        with self._lock, closing(self._connect()) as conn, conn:
            for issue_id, subject in subjects.items():
                subject = str(subject or "").strip()
                if not subject:
                    continue
                cursor = conn.execute(
                    "UPDATE redmine_daily_brief_issues SET subject=? "
                    "WHERE issue_id=? AND TRIM(subject)<>?",
                    (subject, int(issue_id), subject),
                )
                changed += max(cursor.rowcount, 0)
        return changed

    def get_issue(self, run_id: str, issue_id: int) -> DailyBriefIssue | None:
        with closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT * FROM redmine_daily_brief_issues WHERE run_id=? AND issue_id=?",
                (run_id, issue_id),
            ).fetchone()
            return self._row_to_issue(row) if row else None

    def settle_pending_issues(self, run_id: str, status: str, error: str = "") -> int:
        """收敛仍停留在进行中的 issue 行，与终态 run 保持一致。

        一次 run 以 failed 终止时若 issue 行停在 pending/running，前端读到
        「run 失败 + issue 进行中」的矛盾组合，会一直渲染「停止分析」按钮，
        而停止端点对该 run 只返回 already_terminal —— 用户看到的就是点了
        没反应。终态由 run 决定，issue 必须跟着收敛。
        """
        with self._lock, closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                "UPDATE redmine_daily_brief_issues SET status=?, finished_at=?, error=? "
                "WHERE run_id=? AND status IN ('pending', 'snapshotting', 'analyzing', 'running')",
                (status, utc_iso(), error, run_id),
            )
            return max(cursor.rowcount, 0)

    def delete_issues(self, run_id: str) -> int:
        """清空一次 run 的旧 issue，供人工强制重跑时替换冻结快照。"""
        with self._lock, closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                "DELETE FROM redmine_daily_brief_issues WHERE run_id=?", (run_id,)
            )
            return cursor.rowcount

    def reset_stale_running(self, older_than_iso: str) -> int:
        """Recover orphan runs only; live jobs remain active regardless of age."""
        try:
            with self._lock, closing(self._connect()) as conn, conn:
                stale = conn.execute(
                    "SELECT run_id, owner_id, actor_id FROM redmine_daily_brief_runs "
                    "WHERE status IN ('pending','snapshotting','analyzing') AND instant_key(started_at) < instant_key(?) "
                    "AND NOT EXISTS (SELECT 1 FROM redmine_daily_brief_jobs AS job "
                    "WHERE job.run_id=redmine_daily_brief_runs.run_id "
                    "AND job.status IN ('queued','running'))",
                    (older_than_iso,),
                ).fetchall()
                cursor = conn.execute(
                    "UPDATE redmine_daily_brief_runs SET status='failed', "
                    "error='interrupted by process restart', updated_at=? "
                    "WHERE status IN ('pending','snapshotting','analyzing') AND instant_key(started_at) < instant_key(?) "
                    "AND NOT EXISTS (SELECT 1 FROM redmine_daily_brief_jobs AS job "
                    "WHERE job.run_id=redmine_daily_brief_runs.run_id "
                    "AND job.status IN ('queued','running'))",
                    (utc_iso(), older_than_iso),
                )
                for row in stale:
                    _stage_daily_brief_run(
                        conn, str(row["run_id"]), "failed",
                        str(row["owner_id"] or ""), str(row["actor_id"] or ""),
                    )
                return cursor.rowcount
        finally:
            self._deliver_outbox()

    # ------------------------------------------------------------------ jobs

    @classmethod
    def _lease_expiry(cls, seconds: int) -> str:
        return utc_iso(utc_now() + timedelta(seconds=max(10, int(seconds))))

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT * FROM redmine_daily_brief_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            return dict(row) if row is not None else None

    def has_active_job(self, run_id: str, kind: str | None = None) -> bool:
        """run 是否仍有 queued/running 的 job（already_running 兜底校验）。"""
        sql = (
            "SELECT 1 FROM redmine_daily_brief_jobs WHERE run_id=? "
            "AND status IN ('queued','running')"
        )
        params: list[Any] = [run_id]
        if kind is not None:
            sql += " AND kind=?"
            params.append(kind)
        with closing(self._connect()) as conn, conn:
            return conn.execute(sql + " LIMIT 1", params).fetchone() is not None

    def cancel_queued_issue_jobs(self, run_id: str) -> int:
        """作废 run 的全部排队 issue-job（force 重跑前调用）。

        force 重跑会删除 issue 行（refreeze），排队的
        issue-job 若不清除，会在 run-job 之后被领取并因 issue 行不存在
        而失败。claim 门控是兜底，这里在重置时源头清除。
        """
        with self._lock, closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                "UPDATE redmine_daily_brief_jobs SET status='cancelled',"
                "worker_id='',lease_token='',lease_expires_at='',"
                "finished_at=?,error='superseded by full run rerun' "
                "WHERE run_id=? AND kind='issue' AND status='queued'",
                (utc_iso(), run_id),
            )
            return cursor.rowcount

    def _active_job(
        self, conn: sqlite3.Connection, run_id: str, kind: str, issue_id: int
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM redmine_daily_brief_jobs WHERE run_id=? AND kind=? "
            "AND issue_id=? AND status IN ('queued','running') "
            "ORDER BY requested_at LIMIT 1",
            (run_id, kind, issue_id),
        ).fetchone()

    def _reset_run_for_enqueue(self, conn: sqlite3.Connection, run_id: str) -> None:
        # 重排队时刷新 started_at：否则历史 completed run 的旧时间戳会让
        # reset_stale_running() 把刚排队的任务当成超时僵尸标成 failed。
        conn.execute(
            "UPDATE redmine_daily_brief_runs SET status='pending', started_at=?, "
            "finished_at='', error='', cancel_requested=0, updated_at=? WHERE run_id=?",
            (utc_iso(), utc_iso(), run_id),
        )
        _project_run_status(conn, run_id, "pending")

    def _insert_job(
        self, conn: sqlite3.Connection, run_id: str, *, kind: str, issue_id: int
    ) -> tuple[dict[str, Any], bool]:
        """在既有事务/连接里插入 job；(run_id, kind, issue_id) 幂等合流。

        合流键与部分唯一索引 idx_brief_jobs_active 一致：不同 issue 的
        reanalyze 绝不能被同 run job 静默吞掉。
        """
        existing = self._active_job(conn, run_id, kind, issue_id)
        if existing is not None:
            return dict(existing), False
        try:
            job_id = _new_job_id()
            conn.execute(
                "INSERT INTO redmine_daily_brief_jobs "
                "(job_id,run_id,kind,issue_id,status,requested_at) "
                "VALUES (?,?,?,?, 'queued', ?)",
                (job_id, run_id, kind, issue_id, utc_iso()),
            )
        except sqlite3.IntegrityError:
            # 跨进程并发：另一进程刚为同一 (run,kind,issue) 插入。
            existing = self._active_job(conn, run_id, kind, issue_id)
            if existing is None:
                raise
            return dict(existing), False
        row = conn.execute(
            "SELECT * FROM redmine_daily_brief_jobs WHERE job_id=?", (job_id,)
        ).fetchone()
        return dict(row), True

    def enqueue_job(
        self, run_id: str, *, kind: str = "run", issue_id: int = 0
    ) -> tuple[dict[str, Any], bool]:
        """持久化一个 Web/CLI 请求；同一目标已有活动 job 时幂等复用。"""
        if kind not in JOB_KINDS:
            raise ValueError(f"unsupported daily brief job kind: {kind}")
        target_issue = int(issue_id or 0)
        if kind == "run":
            target_issue = 0
        try:
            with self._lock, closing(self._connect()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                run = conn.execute(
                    "SELECT run_id, status FROM redmine_daily_brief_runs WHERE run_id=?",
                    (run_id,),
                ).fetchone()
                if run is None:
                    raise ValueError(f"daily brief run not found: {run_id}")
                if kind == "issue":
                    issue = conn.execute(
                        "SELECT issue_id FROM redmine_daily_brief_issues "
                        "WHERE run_id=? AND issue_id=?",
                        (run_id, target_issue),
                    ).fetchone()
                    if issue is None:
                        raise ValueError(f"issue {target_issue} not found in run {run_id}")
                job, created = self._insert_job(conn, run_id, kind=kind, issue_id=target_issue)
                if created:
                    self._reset_run_for_enqueue(conn, run_id)
                    if kind == "issue":
                        conn.execute(
                            "UPDATE redmine_daily_brief_issues SET status='pending', "
                            "started_at='', finished_at='', error='', error_type='' "
                            "WHERE run_id=? AND issue_id=?",
                            (run_id, target_issue),
                        )
                return job, created
        finally:
            self._deliver_outbox()

    def claim_next_job(
        self, worker_id: str, lease_seconds: int = 90
    ) -> dict[str, Any] | None:
        """领取最早 job，并把租约过期的未完成任务安全放回队列。"""
        try:
            return self._claim_next_job(worker_id, lease_seconds)
        finally:
            self._deliver_outbox()

    def _claim_next_job(
        self, worker_id: str, lease_seconds: int = 90
    ) -> dict[str, Any] | None:
        now = utc_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            expired = conn.execute(
                "SELECT j.job_id,j.run_id,j.kind,j.issue_id,r.status AS run_status "
                "FROM redmine_daily_brief_jobs j JOIN redmine_daily_brief_runs r "
                "ON r.run_id=j.run_id WHERE j.status='running' "
                "AND j.lease_expires_at<>'' AND j.lease_expires_at<?",
                (now,),
            ).fetchall()
            for item in expired:
                if item["run_status"] in TERMINAL_RUN_STATUSES:
                    conn.execute(
                        "UPDATE redmine_daily_brief_jobs SET status='completed',worker_id='',"
                        "lease_token='',lease_expires_at='',finished_at=? WHERE job_id=?",
                        (now, item["job_id"]),
                    )
                    continue
                conn.execute(
                    "UPDATE redmine_daily_brief_jobs SET status='queued',worker_id='',"
                    "lease_token='',lease_expires_at='',"
                    "error='worker lease expired; queued for retry' WHERE job_id=?",
                    (item["job_id"],),
                )
                rewound = conn.execute(
                    "UPDATE redmine_daily_brief_runs SET status='pending',"
                    "error='worker interrupted; queued for retry',updated_at=? "
                    "WHERE run_id=? AND status NOT IN "
                    "('completed','partial','failed','cancelled')",
                    (utc_iso(), item["run_id"]),
                )
                if rewound.rowcount:
                    _project_run_status(conn, item["run_id"], "pending")
                    if item["kind"] == "issue":
                        conn.execute(
                            "UPDATE redmine_daily_brief_issues SET status='pending' "
                            "WHERE run_id=? AND issue_id=?",
                            (item["run_id"], item["issue_id"]),
                        )
            # 租约过期无限重试会让一个每次都让 Worker 崩溃的 job 独占队列；
            # 超过上限的 job 在此收敛为 failed，run 同步进入终态。
            exhausted = conn.execute(
                "SELECT j.job_id,j.run_id,j.kind,j.issue_id FROM redmine_daily_brief_jobs j "
                "WHERE j.status='queued' AND j.attempt_count>=?",
                (MAX_JOB_ATTEMPTS,),
            ).fetchall()
            for item in exhausted:
                conn.execute(
                    "UPDATE redmine_daily_brief_jobs SET status='failed',worker_id='',"
                    "lease_token='',lease_expires_at='',finished_at=?,"
                    "error=? WHERE job_id=?",
                    (now, f"job exceeded {MAX_JOB_ATTEMPTS} attempts; giving up", item["job_id"]),
                )
                self._fail_run_for_job(conn, item["run_id"], item["kind"], item["issue_id"],
                                       f"job exceeded {MAX_JOB_ATTEMPTS} attempts; giving up")
            # 先清理所有已被 full-run 覆盖的 issue-job，再从全局队列选取。
            # 不能只在当前候选恰好是 issue-job 时清理：requested_at 相同
            # 时 job_id 可能让 run-job 先被领取，遗留的 issue-job 会在
            # full-run 完成后错误执行。
            conn.execute(
                "UPDATE redmine_daily_brief_jobs SET status='cancelled',"
                "worker_id='',lease_token='',lease_expires_at='',"
                "finished_at=?,error='superseded by full run job' "
                "WHERE kind='issue' AND status='queued' AND EXISTS ("
                "SELECT 1 FROM redmine_daily_brief_jobs AS run_job "
                "WHERE run_job.run_id=redmine_daily_brief_jobs.run_id "
                "AND run_job.kind='run' "
                "AND run_job.status IN ('queued','running')"
                ")",
                (now,),
            )
            while True:
                row = conn.execute(
                    "SELECT queued.* FROM redmine_daily_brief_jobs AS queued "
                    "WHERE queued.status='queued' AND NOT EXISTS ("
                    "SELECT 1 FROM redmine_daily_brief_jobs AS active "
                    "WHERE active.run_id=queued.run_id AND active.status='running'"
                    ") ORDER BY queued.requested_at,queued.job_id LIMIT 1"
                ).fetchone()
                if row is None:
                    return None
                # 跨 kind 互斥：同一 run 的活跃 run-job 是
                # 全量执行域（force 重跑会删掉 issue 行），排队的
                # issue-job 此时不允许被领取——否则 reanalyze_issue 读到
                # 被删除的 issue 行 → RuntimeError → 失败收敛把刚重置的
                # run 打成 failed。作废（cancelled）而不是等待：run-job
                # 完成后用户可重新发起单项分析。
                if row["kind"] == "issue":
                    active_run_job = conn.execute(
                        "SELECT 1 FROM redmine_daily_brief_jobs "
                        "WHERE run_id=? AND kind='run' "
                        "AND status IN ('queued','running') LIMIT 1",
                        (row["run_id"],),
                    ).fetchone()
                    if active_run_job is not None:
                        conn.execute(
                            "UPDATE redmine_daily_brief_jobs SET status='cancelled',"
                            "worker_id='',lease_token='',lease_expires_at='',"
                            "finished_at=?,error='superseded by full run job' "
                            "WHERE job_id=?",
                            (now, row["job_id"]),
                        )
                        continue
                lease_token = uuid.uuid4().hex
                cursor = conn.execute(
                    "UPDATE redmine_daily_brief_jobs SET status='running',worker_id=?,"
                    "lease_token=?,lease_expires_at=?,started_at=?,attempt_count=attempt_count+1,"
                    "error='' WHERE job_id=? AND status='queued'",
                    (worker_id, lease_token, self._lease_expiry(lease_seconds), now, row["job_id"]),
                )
                if cursor.rowcount != 1:
                    return None
                return dict(conn.execute(
                    "SELECT * FROM redmine_daily_brief_jobs WHERE job_id=?", (row["job_id"],)
                ).fetchone())

    def renew_job(
        self, job_id: str, worker_id: str, lease_token: str, lease_seconds: int = 90
    ) -> bool:
        with self._lock, closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                "UPDATE redmine_daily_brief_jobs SET lease_expires_at=? "
                "WHERE job_id=? AND worker_id=? AND lease_token=? AND status='running'",
                (self._lease_expiry(lease_seconds), job_id, worker_id, lease_token),
            )
            return cursor.rowcount == 1

    def finish_job(
        self, job_id: str, worker_id: str, lease_token: str, *, error: str = ""
    ) -> bool:
        with self._lock, closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                "UPDATE redmine_daily_brief_jobs SET status=?,worker_id='',"
                "lease_token='',lease_expires_at='',finished_at=?,error=? "
                "WHERE job_id=? AND worker_id=? AND lease_token=? AND status='running'",
                ("failed" if error else "completed", utc_iso(), error[:1000],
                 job_id, worker_id, lease_token),
            )
            return cursor.rowcount == 1

    def requeue_job(
        self, job_id: str, worker_id: str, lease_token: str, *, reason: str
    ) -> bool:
        try:
            with self._lock, closing(self._connect()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                current = conn.execute(
                    """SELECT j.run_id,j.kind,j.issue_id,r.status AS run_status
                       FROM redmine_daily_brief_jobs j
                       JOIN redmine_daily_brief_runs r ON r.run_id=j.run_id
                       WHERE j.job_id=? AND j.worker_id=? AND j.lease_token=?
                         AND j.status='running'""",
                    (job_id, worker_id, lease_token),
                ).fetchone()
                # completed/partial/cancelled are confirmed results. A worker
                # stop or lease handoff must not queue another generation or
                # project pending over them. failed stays retryable: the
                # worker writes it when the process is stopping, then requeues.
                if current is None or str(current["run_status"]) in {
                    "completed", "partial", "cancelled",
                }:
                    return False
                cursor = conn.execute(
                    "UPDATE redmine_daily_brief_jobs SET status='queued',worker_id='',"
                    "lease_token='',lease_expires_at='',error=? WHERE job_id=? AND worker_id=? "
                    "AND lease_token=? AND status='running'",
                    (reason[:1000], job_id, worker_id, lease_token),
                )
                if cursor.rowcount:
                    conn.execute(
                        "UPDATE redmine_daily_brief_runs SET status='pending',error=?,updated_at=? "
                        "WHERE run_id=? AND status NOT IN ('completed','partial','cancelled')",
                        (reason[:1000], utc_iso(), current["run_id"]),
                    )
                    _project_run_status(conn, current["run_id"], "pending")
                    if current["kind"] == "issue":
                        conn.execute(
                            "UPDATE redmine_daily_brief_issues SET status='pending' "
                            "WHERE run_id=? AND issue_id=?",
                            (current["run_id"], current["issue_id"]),
                        )
                return cursor.rowcount == 1
        finally:
            self._deliver_outbox()

    def create_run_and_enqueue_job(self, run: DailyBriefRun, *, issue: DailyBriefIssue | None = None) -> tuple[bool, dict[str, Any], bool]:
        """Create/reuse a run, optional single issue and job in one write transaction."""
        run.owner_id = canonical_owner_id(run.owner_id)
        now = utc_iso()
        try:
            with self._lock, closing(self._connect()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                cursor = conn.execute(
                    f"INSERT INTO redmine_daily_brief_runs ({', '.join(RUN_COLUMNS)}, created_at, updated_at) "
                    f"VALUES ({', '.join('?' * len(RUN_COLUMNS))}, ?, ?) "
                    "ON CONFLICT(owner_id, brief_date, mode) DO NOTHING",
                    [*self._run_params(run), now, now],
                )
                run_created = cursor.rowcount == 1
                if not run_created:
                    row = conn.execute(
                        "SELECT run_id FROM redmine_daily_brief_runs "
                        "WHERE owner_id=? AND brief_date=? AND mode=?",
                        (run.owner_id, run.brief_date, run.mode),
                    ).fetchone()
                    if row is None:  # pragma: no cover - conflict implies row
                        raise RuntimeError("run conflict but no existing row")
                    run_id = str(row["run_id"])
                else:
                    run_id = run.run_id
                    _stage_daily_brief_run(
                        conn, run_id, run.status, run.owner_id, run.actor_id,
                    )
                job, job_created = self._insert_job(conn, run_id, kind="issue" if issue else "run", issue_id=issue.issue_id if issue else 0)
                if job_created:
                    if issue:
                        issue.run_id = run_id
                        conn.execute(
                            f"INSERT OR REPLACE INTO redmine_daily_brief_issues ({', '.join(ISSUE_COLUMNS)}) VALUES ({', '.join('?' * len(ISSUE_COLUMNS))})",
                            self._issue_params(issue),
                        )
                    if not run_created:
                        self._reset_run_for_enqueue(conn, run_id)
                    else:
                        conn.execute(
                            "UPDATE redmine_daily_brief_runs SET started_at=? WHERE run_id=?",
                            (now, run_id),
                        )
                return run_created, job, job_created
        finally:
            self._deliver_outbox()

    def get_active_run_job(self, run_id: str) -> dict[str, Any] | None:
        """run 级活动 job（queued/running），供 dispatch 响应整形。"""
        with closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT * FROM redmine_daily_brief_jobs WHERE run_id=? AND kind='run' "
                "AND status IN ('queued','running') ORDER BY requested_at LIMIT 1",
                (run_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def running_lease_for_issue(self, run_id: str, issue_id: int) -> dict[str, Any] | None:
        """Only a currently owned running job may resume a persisted AI session."""
        with closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT * FROM redmine_daily_brief_jobs WHERE run_id=? "
                "AND status='running' AND lease_token<>'' "
                "AND (kind='run' OR (kind='issue' AND issue_id=?)) "
                "ORDER BY started_at DESC LIMIT 1",
                (run_id, int(issue_id)),
            ).fetchone()
        return dict(row) if row is not None else None

    # ----------------------------------------------------------- ai executions

    def record_ai_execution(self, run_id: str, issue_id: int, payload: dict[str, Any]) -> None:
        """持久化一次 AI attempt（session/trace/usage），供审计与 UI。"""
        now = utc_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO redmine_daily_brief_ai_executions "
                "(execution_id, run_id, issue_id, attempt_no, payload_json, "
                " created_at, finished_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    "dbe_" + uuid.uuid4().hex,
                    run_id,
                    int(issue_id),
                    max(1, int(payload.get("attempt_no") or 1)),
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    now,
                    now,
                ),
            )

    def list_ai_executions_for_run(self, run_id: str) -> list[dict[str, Any]]:
        """Return sanitized attempt payloads for a run-level aggregate."""
        with closing(self._connect()) as conn, conn:
            rows = conn.execute(
                "SELECT issue_id, payload_json, created_at "
                "FROM redmine_daily_brief_ai_executions "
                "WHERE run_id=? ORDER BY rowid",
                (run_id,),
            ).fetchall()
        executions: list[dict[str, Any]] = []
        for row in rows:
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, dict):
                continue
            payload["issue_id"] = int(row["issue_id"])
            payload["recorded_at"] = row["created_at"]
            executions.append(payload)
        return executions

    def latest_ai_executions_by_issue(self, run_id: str) -> dict[int, dict[str, Any]]:
        """一次查询返回 run 内每个 issue 最新的脱敏执行 payload。"""
        with closing(self._connect()) as conn, conn:
            rows = conn.execute(
                "SELECT issue_id, payload_json, created_at "
                "FROM redmine_daily_brief_ai_executions "
                "WHERE run_id=? ORDER BY rowid",
                (run_id,),
            ).fetchall()
        latest: dict[int, dict[str, Any]] = {}
        for row in rows:
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, dict):
                continue
            payload["recorded_at"] = row["created_at"]
            latest[int(row["issue_id"])] = payload
        return latest

    # ------------------------------------------------------------------ snapshots

    def save_snapshot(self, run_id: str, snapshot: dict[str, Any]) -> None:
        """冻结快照落盘（run 级唯一）；重试/重分析均以此为准。"""
        payload = json.dumps(snapshot, ensure_ascii=False, sort_keys=True)
        now = utc_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT OR REPLACE INTO redmine_daily_brief_snapshots "
                "(run_id, snapshot_json, created_at, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(run_id) DO UPDATE SET snapshot_json=excluded.snapshot_json, "
                "updated_at=excluded.updated_at",
                (run_id, payload, now, now),
            )

    def get_snapshot(self, run_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT snapshot_json FROM redmine_daily_brief_snapshots WHERE run_id=?",
                (run_id,),
            ).fetchone()
            if row is None:
                return None
            try:
                data = json.loads(row["snapshot_json"] or "{}")
            except json.JSONDecodeError:
                return None
            return data if isinstance(data, dict) else None

    def delete_snapshot(self, run_id: str) -> int:
        """人工 force 重跑时删除冻结快照，允许重新冻结新事实。"""
        with self._lock, closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                "DELETE FROM redmine_daily_brief_snapshots WHERE run_id=?", (run_id,)
            )
            return cursor.rowcount

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _run_params(run: DailyBriefRun) -> list[Any]:
        values = run.to_row()
        values["report_json"] = json.dumps(values["report_json"], ensure_ascii=False, sort_keys=True)
        return [values[col] for col in RUN_COLUMNS]

    @staticmethod
    def _row_to_run(row: sqlite3.Row) -> DailyBriefRun:
        data = {col: row[col] for col in RUN_COLUMNS}
        try:
            data["report_json"] = json.loads(data["report_json"] or "{}")
        except json.JSONDecodeError:
            data["report_json"] = {}
        return DailyBriefRun(**data)

    @staticmethod
    def _issue_params(issue: DailyBriefIssue) -> list[Any]:
        values = issue.to_row()
        values["buckets"] = json.dumps(values["buckets"], ensure_ascii=False)
        values["result"] = json.dumps(values["result"], ensure_ascii=False, sort_keys=True)
        return [values[col] for col in ISSUE_COLUMNS]

    @staticmethod
    def _row_to_issue(row: sqlite3.Row) -> DailyBriefIssue:
        data = {col: row[col] for col in ISSUE_COLUMNS}
        try:
            data["buckets"] = json.loads(data["buckets"] or "[]")
        except json.JSONDecodeError:
            data["buckets"] = []
        try:
            data["result"] = json.loads(data["result"] or "{}")
        except json.JSONDecodeError:
            data["result"] = {}
        return DailyBriefIssue(**data)

    def _deliver_outbox(self) -> None:
        flush_task_outbox(self.db_path)
        for item in summarize_task_outbox(self.db_path).get("conflicts") or []:
            self.repair_outbox_conflict(
                seq=int(item["seq"]),
                expected_reason=str(item.get("conflict_reason") or ""),
            )

    def repair_outbox_conflict(self, *, seq: int, expected_reason: str) -> bool:
        """Redeliver a quarantined daily brief projection after checking run truth."""
        reason = str(expected_reason or "").strip()
        row = quarantined_outbox_head(self.db_path, seq=seq, expected_reason=reason)
        if row is None or row["kind"] != "daily_brief_run":
            return False
        run = self.get_run(str(row["task_id"]))
        if (
            run is None
            or str(run.status) != str(row["status"])
            or str(run.owner_id or "") != str(row["owner_id"] or "")
            or str(run.actor_id or "") != str(row["actor_id"] or "")
        ):
            return False
        registry = bound_task_registry()
        if registry is None:
            return False
        durable_id = idempotency_key("daily_brief_run", row["task_id"], owner_id=row["owner_id"])
        record = registry.get(durable_id, owner_id=row["owner_id"])
        if record is None or record.actor_id != row["actor_id"]:
            return False
        target = str(row["status"])
        if record.status != target and not validate_transition("daily_brief_run", record.status, target):
            return False
        return reconcile_task_outbox_conflict(self.db_path, seq=int(seq), expected_reason=reason)


_REPO_LOCK = threading.Lock()
_REPO_CACHE: dict[str, DailyBriefRepository] = {}


def owner_daily_brief_repository(owner_id: str) -> DailyBriefRepository:
    """按 owner 缓存 repository（数据落在 owner 隔离目录下）。"""
    key = canonical_owner_id(str(owner_id or "anonymous"))
    with _REPO_LOCK:
        repo = _REPO_CACHE.get(key)
        if repo is None:
            repo = DailyBriefRepository(owner_redmine_root(key))
            _REPO_CACHE[key] = repo
        return repo
