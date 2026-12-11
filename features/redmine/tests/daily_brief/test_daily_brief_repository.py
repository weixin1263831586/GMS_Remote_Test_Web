"""Daily Brief Repository 测试：建库、幂等、run/issue 读写、崩溃恢复。"""

from __future__ import annotations

import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from features.redmine.daily_brief.models import DailyBriefIssue, DailyBriefRun
from features.redmine.daily_brief.repository import (
    MAX_JOB_ATTEMPTS,
    DailyBriefIssueHistoryActiveError,
    DailyBriefRepository,
    new_run_id,
)


def make_run(owner="u1", date="2026-09-13", mode="nightly", **kw) -> DailyBriefRun:
    return DailyBriefRun(owner_id=owner, brief_date=date, mode=mode, run_id=new_run_id(), **kw)


class DailyBriefRepositoryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = DailyBriefRepository(Path(self._tmp.name))

    def test_create_run_is_idempotent_per_owner_date_mode(self):
        first = make_run()
        self.repo.create_run(first)
        second = make_run(status="analyzing")
        existing = self.repo.create_run(second)
        self.assertEqual(existing.run_id, first.run_id)  # 返回既有 run，不新建

    def test_update_and_get_run_roundtrip(self):
        run = make_run()
        self.repo.create_run(run)
        run.status = "completed"
        run.report_json = {"counts": {"total": 3}}
        run.snapshot_hash = "sha"
        self.assertTrue(self.repo.update_run(run))
        loaded = self.repo.get_run(run.run_id)
        self.assertEqual(loaded.status, "completed")
        self.assertEqual(loaded.report_json["counts"]["total"], 3)
        self.assertEqual(loaded.snapshot_hash, "sha")

    def test_find_and_latest_run(self):
        nightly = make_run(mode="nightly", date="2026-09-13", started_at="2026-09-13T00:00:00")
        delta = make_run(mode="delta", date="2026-09-13", started_at="2026-09-13T06:00:00")
        older = make_run(mode="nightly", date="2026-09-12")
        for run in (older, nightly, delta):
            self.repo.create_run(run)
        self.assertEqual(self.repo.find_run("u1", "2026-09-13", "delta").run_id, delta.run_id)
        latest = self.repo.latest_run("u1")
        self.assertEqual(latest.run_id, nightly.run_id)
        # A same-day delta is incremental data, so it must not replace the
        # full nightly report even when it starts later.
        self.assertEqual(self.repo.latest_run("u1", "2026-09-13").run_id, nightly.run_id)
        self.assertEqual(self.repo.latest_run("u1", "2026-09-12").run_id, older.run_id)
        self.assertIsNone(self.repo.latest_run("other-owner"))

    def test_manual_rerun_display_priority(self):
        """manual run（重新分析全部）执行中与完成后都必须成为看板显示对象
        （否则重分析不可见）；cancelled 的 manual 不得遮蔽 nightly。"""
        nightly = make_run(date="2026-09-13", started_at="2026-09-13T00:00:00")
        delta = make_run(mode="delta", date="2026-09-13", started_at="2026-09-13T06:00:00")
        self.repo.create_run(nightly)
        self.repo.create_run(delta)
        manual = make_run(mode="manual", status="analyzing", date="2026-09-13", started_at="2026-09-13T10:04:00")
        self.repo.create_run(manual)
        # 执行中：进度可见。
        self.assertEqual(self.repo.latest_run("u1", "2026-09-13").run_id, manual.run_id)
        # 完成后：替换报告。
        manual.status = "completed"
        self.repo.update_run(manual)
        self.assertEqual(self.repo.latest_run("u1", "2026-09-13").run_id, manual.run_id)
        self.assertEqual(self.repo.latest_run("u1").run_id, manual.run_id)
        # 取消后：回到 nightly 完整报告；delta 依旧不遮蔽 nightly。
        manual.status = "cancelled"
        self.repo.update_run(manual)
        self.assertEqual(self.repo.latest_run("u1", "2026-09-13").run_id, nightly.run_id)
        self.assertEqual(self.repo.latest_run("u1").run_id, nightly.run_id)

    def test_run_owner_id_normalized_to_canonical(self):
        """Web 原始 display id 与 sanitize 目录名必须读写同一份数据。"""
        created = self.repo.create_run(make_run(owner="hcq@172.16.14.66", mode="issue:1"))
        self.assertEqual(created.owner_id, "hcq_172_16_14_66")
        self.assertIsNotNone(self.repo.latest_issue_run("hcq@172.16.14.66", 1))
        self.assertIsNotNone(self.repo.latest_issue_run("hcq_172_16_14_66", 1))

    def test_v5_migration_canonicalizes_legacy_owner_ids(self):
        """owner 规范化回填：legacy owner 改写为 canonical；与既有 canonical 行冲突
        的孪生 run 连同子表记录删除（保留定时任务写入的权威报告）。"""
        import sqlite3

        conn = sqlite3.connect(self.repo.db_path)
        try:
            # 回拨版本模拟 v4 旧库：canonical 孪生 + legacy 冲突行 + 无孪生 legacy 行
            conn.execute("PRAGMA user_version = 4")
            conn.executemany(
                "INSERT INTO redmine_daily_brief_runs "
                "(run_id, owner_id, brief_date, mode, status) VALUES (?,?,?,?,?)",
                [
                    ("db_twin", "hcq_172_16_14_66", "2026-09-18", "nightly", "partial"),
                    ("db_web_dup", "hcq@172.16.14.66", "2026-09-18", "nightly", "completed"),
                    ("db_web_only", "hcq@172.16.14.66", "2026-09-17", "issue:648526", "completed"),
                ],
            )
            conn.execute("INSERT INTO redmine_daily_brief_issues (run_id, issue_id) VALUES ('db_web_only', 648526)")
            conn.commit()
        finally:
            conn.close()

        reopened = DailyBriefRepository(Path(self._tmp.name))
        conn = sqlite3.connect(reopened.db_path)
        try:
            rows = dict(conn.execute(
                "SELECT run_id, owner_id FROM redmine_daily_brief_runs"
            ).fetchall())
            issue_run_ids = [r[0] for r in conn.execute(
                "SELECT run_id FROM redmine_daily_brief_issues"
            ).fetchall()]
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()

        self.assertEqual(version, DailyBriefRepository._SCHEMA_VERSION)
        # 孪生行被删除，其余改写为 canonical
        self.assertEqual(rows, {
            "db_twin": "hcq_172_16_14_66",
            "db_web_only": "hcq_172_16_14_66",
        })
        self.assertEqual(issue_run_ids, ["db_web_only"])
        self.assertIsNone(reopened.get_run("db_web_dup"))
        # canonical 视角可读到 Web 写入的历史单号分析
        found = reopened.find_run("hcq_172_16_14_66", "2026-09-17", "issue:648526")
        self.assertIsNotNone(found)
        self.assertEqual(found.run_id, "db_web_only")

    def test_v6_migration_adds_actor_column_to_legacy_library(self):
        """停留在 user_version=5 的库没有 actor_id：重开必须补列，历史 run 仍可读取。

        旧版 user_version=5 的库会走版本号快路径跳过全部 DDL，而 RUN_COLUMNS
        已包含 actor_id，读取历史分析列表会以 IndexError 变成 500，因此
        本次表结构变更必须同步 +1 版本号。
        """
        legacy = Path(self._tmp.name) / "legacy_v5"
        legacy.mkdir()
        conn = sqlite3.connect(self.repo.db_path)
        try:
            ddl = conn.execute(
                "SELECT sql FROM sqlite_master WHERE name='redmine_daily_brief_runs'"
            ).fetchone()[0]
        finally:
            conn.close()
        # 旧版（user_version=5）runs 表相比当前结构缺少 actor_id 列。
        v5_ddl = ddl.replace("actor_id TEXT NOT NULL DEFAULT '',", "")
        conn = sqlite3.connect(legacy / "daily_brief.sqlite3")
        try:
            conn.execute(v5_ddl)
            conn.execute(
                "INSERT INTO redmine_daily_brief_runs "
                "(run_id, owner_id, brief_date, mode, status) VALUES (?,?,?,?,?)",
                ("db_legacy_issue", "u1", "2026-09-18", "issue:665582:summary", "failed"),
            )
            conn.execute("PRAGMA user_version = 5")
            conn.commit()
        finally:
            conn.close()

        migrated = DailyBriefRepository(legacy)
        runs = migrated.latest_issue_runs("u1")
        self.assertEqual([run.run_id for run in runs], ["db_legacy_issue"])
        self.assertEqual(runs[0].actor_id, "")
        conn = sqlite3.connect(migrated.db_path)
        try:
            columns = {row[1] for row in conn.execute(
                "PRAGMA table_info(redmine_daily_brief_runs)"
            )}
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()
        self.assertIn("actor_id", columns)
        self.assertEqual(version, DailyBriefRepository._SCHEMA_VERSION)

    def test_latest_active_issue_run_excludes_batch_and_terminal_runs(self):
        batch = make_run(mode="manual", status="analyzing", started_at="2026-09-13T09:00:00")
        completed = make_run(mode="issue:100", status="completed", started_at="2026-09-13T10:00:00")
        active = make_run(mode="issue:200", status="analyzing", started_at="2026-09-13T11:00:00")
        for run in (batch, completed, active):
            self.repo.create_run(run)
        self.repo.upsert_issue(DailyBriefIssue(run_id=active.run_id, issue_id=200, buckets=[], status="pending"))
        self.repo.enqueue_job(active.run_id, kind="issue", issue_id=200)

        self.assertEqual(self.repo.latest_active_issue_run("u1").run_id, active.run_id)
        self.assertIsNone(self.repo.latest_active_issue_run("other-owner"))
        claimed = self.repo.claim_next_job("worker-a")
        self.repo.finish_job(
            claimed["job_id"], "worker-a", claimed["lease_token"],
            error="analysis failed",
        )
        self.assertIsNone(self.repo.latest_active_issue_run("u1"))

    def test_issue_upsert_and_list_ordering(self):
        run = make_run()
        self.repo.create_run(run)
        self.repo.upsert_issue(DailyBriefIssue(
            run_id=run.run_id, issue_id=2, buckets=["waiting_my_reply"],
            priority_score=30, status="completed",
            result={"problem_summary": "x"},
        ))
        self.repo.upsert_issue(DailyBriefIssue(
            run_id=run.run_id, issue_id=1, buckets=["no_reply_3_days"],
            priority_score=90, status="pending",
        ))
        issues = self.repo.list_issues(run.run_id)
        self.assertEqual([i.issue_id for i in issues], [1, 2])  # score desc
        loaded = self.repo.get_issue(run.run_id, 2)
        self.assertEqual(loaded.result["problem_summary"], "x")
        self.assertEqual(loaded.buckets, ["waiting_my_reply"])

        self.assertEqual(self.repo.delete_issues(run.run_id), 2)
        self.assertEqual(self.repo.list_issues(run.run_id), [])

    def test_latest_ai_execution_is_grouped_per_issue(self):
        run = make_run()
        self.repo.create_run(run)
        self.repo.record_ai_execution(run.run_id, 1, {"attempt_no": 1, "status": "failed"})
        self.repo.record_ai_execution(run.run_id, 2, {"attempt_no": 1, "status": "completed"})
        self.repo.record_ai_execution(run.run_id, 1, {"attempt_no": 2, "status": "completed"})

        latest = self.repo.latest_ai_executions_by_issue(run.run_id)

        self.assertEqual(latest[1]["attempt_no"], 2)
        self.assertEqual(latest[1]["status"], "completed")
        self.assertEqual(latest[2]["attempt_no"], 1)
        self.assertIn("recorded_at", latest[1])

    def test_list_ai_executions_for_run_keeps_all_attempts_in_order(self):
        run = make_run()
        self.repo.create_run(run)
        self.repo.record_ai_execution(run.run_id, 1, {"attempt_no": 1, "status": "failed"})
        self.repo.record_ai_execution(run.run_id, 1, {"attempt_no": 2, "status": "completed"})

        executions = self.repo.list_ai_executions_for_run(run.run_id)

        self.assertEqual([item["attempt_no"] for item in executions], [1, 2])
        self.assertEqual([item["issue_id"] for item in executions], [1, 1])
        self.assertTrue(executions[0]["recorded_at"])

    def test_reset_stale_running_marks_interrupted_runs(self):
        run = make_run(status="analyzing", started_at="2026-09-13T00:00:00")
        self.repo.create_run(run)
        # started_at 在阈值之前 → 标记 failed
        self.repo.update_run(run)
        marked = self.repo.reset_stale_running("2026-09-13T06:00:00")
        self.assertEqual(marked, 1)
        self.assertEqual(self.repo.get_run(run.run_id).status, "failed")

    def test_owner_isolation_by_root(self):
        repo_a = DailyBriefRepository(Path(self._tmp.name) / "a")
        repo_b = DailyBriefRepository(Path(self._tmp.name) / "b")
        run_a = make_run(owner="alice")
        repo_a.create_run(run_a)
        self.assertIsNone(repo_b.get_run(run_a.run_id))
        self.assertNotEqual(repo_a.db_path, repo_b.db_path)

    def test_frozen_snapshot_persists_across_repository_instances(self):
        """冻结快照必须落盘：新 repository 实例（= 新进程）仍能读回。"""
        run = make_run()
        self.repo.create_run(run)
        snapshot = {
            "snapshot_hash": "hash-1",
            "source_sync_status": "synced",
            "counts": {"waiting_my_reply": 1, "total": 1},
            "issues": [{"issue_id": 101, "subject": "A"}],
        }
        self.repo.save_snapshot(run.run_id, snapshot)

        reopened = DailyBriefRepository(self.repo.owner_root)
        loaded = reopened.get_snapshot(run.run_id)
        self.assertEqual(loaded["snapshot_hash"], "hash-1")
        self.assertEqual(loaded["issues"][0]["issue_id"], 101)

        # 替换语义：force 重跑后 save 覆盖旧快照；delete 清理。
        snapshot["snapshot_hash"] = "hash-2"
        reopened.save_snapshot(run.run_id, snapshot)
        self.assertEqual(reopened.get_snapshot(run.run_id)["snapshot_hash"], "hash-2")
        self.assertEqual(reopened.delete_snapshot(run.run_id), 1)
        self.assertIsNone(reopened.get_snapshot(run.run_id))

    def test_run_roundtrip_keeps_source_sync_status(self):
        run = make_run(source_sync_status="sync_failed")
        self.repo.create_run(run)
        loaded = self.repo.get_run(run.run_id)
        self.assertEqual(loaded.source_sync_status, "sync_failed")

    def test_legacy_database_migrates_source_sync_status_column(self):
        """旧库（无 source_sync_status 列）打开时自动迁移，不丢既有 run。"""
        import sqlite3

        legacy = Path(self._tmp.name) / "legacy"
        legacy.mkdir()
        db = legacy / "daily_brief.sqlite3"
        conn = sqlite3.connect(db)
        conn.execute(
            "CREATE TABLE redmine_daily_brief_runs ("
            "run_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, brief_date TEXT NOT NULL, "
            "mode TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', "
            "started_at TEXT NOT NULL DEFAULT '', finished_at TEXT NOT NULL DEFAULT '', "
            "snapshot_at TEXT NOT NULL DEFAULT '', snapshot_hash TEXT NOT NULL DEFAULT '', "
            "issue_count INTEGER NOT NULL DEFAULT 0, waiting_my_reply_count INTEGER NOT NULL DEFAULT 0, "
            "no_reply_3_days_count INTEGER NOT NULL DEFAULT 0, urgent_count INTEGER NOT NULL DEFAULT 0, "
            "analysis_backend TEXT NOT NULL DEFAULT '', model_name TEXT NOT NULL DEFAULT '', "
            "prompt_version TEXT NOT NULL DEFAULT '', report_json TEXT NOT NULL DEFAULT '{}', "
            "report_markdown TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '', "
            "created_at TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '')"
        )
        conn.execute(
            "INSERT INTO redmine_daily_brief_runs (run_id, owner_id, brief_date, mode, status) "
            "VALUES ('db_old', 'u1', '2026-09-13', 'nightly', 'completed')"
        )
        conn.commit()
        conn.close()

        migrated = DailyBriefRepository(legacy)
        loaded = migrated.get_run("db_old")
        self.assertEqual(loaded.status, "completed")
        self.assertEqual(loaded.source_sync_status, "")

    def test_migration_stamps_user_version_and_fast_paths(self):
        """迁移完成后盖章 PRAGMA user_version；再次打开走快路径不重放 DDL。"""
        import sqlite3

        conn = sqlite3.connect(self.repo.db_path)
        try:
            stamped = conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(stamped, DailyBriefRepository._SCHEMA_VERSION)

        # 旧库升级：伪造历史版本 + 缺列，重开实例后应补齐并重新盖章。
        legacy = Path(self._tmp.name) / "legacy_v0"
        legacy.mkdir()
        db = legacy / "daily_brief.sqlite3"
        conn = sqlite3.connect(db)
        conn.execute(
            "CREATE TABLE redmine_daily_brief_runs ("
            "run_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, brief_date TEXT NOT NULL, "
            "mode TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending')"
        )
        conn.execute("PRAGMA user_version = 0")
        conn.commit()
        conn.close()

        DailyBriefRepository(legacy)
        conn = sqlite3.connect(db)
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            cols = {row[1] for row in conn.execute(
                "PRAGMA table_info(redmine_daily_brief_runs)"
            )}
        finally:
            conn.close()
        self.assertEqual(version, DailyBriefRepository._SCHEMA_VERSION)
        for column in ("source_sync_status", "data_quality", "last_sync_at"):
            self.assertIn(column, cols)

    def test_user_version_rollback_is_safe_on_reopen(self):
        """user_version 意外回退（如旧工具降级）时重放迁移必须幂等无错。"""
        import sqlite3

        conn = sqlite3.connect(self.repo.db_path)
        conn.execute("PRAGMA user_version = 0")
        conn.commit()
        conn.close()

        DailyBriefRepository(self.repo.db_path.parent)  # should not raise
        conn = sqlite3.connect(self.repo.db_path)
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(version, DailyBriefRepository._SCHEMA_VERSION)
        # 表可查询、版本已盖章（get_run 对不存在的 id 正常返回 None）。
        conn = sqlite3.connect(self.repo.db_path)
        try:
            conn.execute("SELECT 1 FROM redmine_daily_brief_runs LIMIT 1").fetchall()
        finally:
            conn.close()

    def test_jobs_are_idempotent_claimed_and_completed(self):
        run = make_run(status="snapshotting")
        self.repo.create_run(run)
        first, created = self.repo.enqueue_job(run.run_id)
        duplicate, duplicate_created = self.repo.enqueue_job(run.run_id)
        self.assertTrue(created)
        self.assertFalse(duplicate_created)
        self.assertEqual(duplicate["job_id"], first["job_id"])
        self.assertEqual(self.repo.get_run(run.run_id).status, "pending")

        claimed = self.repo.claim_next_job("worker-a", lease_seconds=30)
        self.assertEqual(claimed["job_id"], first["job_id"])
        self.assertEqual(claimed["status"], "running")
        token = claimed["lease_token"]
        self.assertTrue(token)
        self.assertTrue(self.repo.renew_job(first["job_id"], "worker-a", token, 30))
        # 旧 lease token（租约被接管后）不得能 finish —— CAS 拒绝。
        self.assertFalse(self.repo.finish_job(first["job_id"], "worker-a", "stale-token"))
        self.assertTrue(self.repo.finish_job(first["job_id"], "worker-a", token))
        self.assertEqual(self.repo.get_job(first["job_id"])["status"], "completed")

    def test_queued_issue_job_is_cancelled_when_run_job_active(self):
        """活跃 run-job 存在时，排队 issue-job 被作废而不是领取。"""
        run = make_run(status="pending")
        self.repo.create_run(run)
        self.repo.upsert_issue(DailyBriefIssue(run_id=run.run_id, issue_id=100, buckets=[], status="completed"))
        issue_job_row, _ = self.repo.enqueue_job(run.run_id, kind="issue", issue_id=100)
        issue_job_id = issue_job_row["job_id"]
        run_job, _ = self.repo.enqueue_job(run.run_id, kind="run")
        # 两次 claim：第一次作废 issue-job 后应直接领到 run-job。
        claimed = self.repo.claim_next_job("worker-a", lease_seconds=30)
        self.assertEqual(claimed["job_id"], run_job["job_id"])
        self.assertEqual(claimed["kind"], "run")
        issue_job = self.repo.get_job(issue_job_id)
        self.assertEqual(issue_job["status"], "cancelled")
        self.assertIn("superseded", issue_job["error"])

    def test_force_rerun_cancels_queued_issue_jobs(self):
        """refreeze 重置作废排队 issue-job（源头清除）。"""
        run = make_run(status="failed")
        self.repo.create_run(run)
        self.repo.upsert_issue(DailyBriefIssue(run_id=run.run_id, issue_id=100, buckets=[], status="completed"))
        self.repo.enqueue_job(run.run_id, kind="issue", issue_id=100)
        cancelled = self.repo.cancel_queued_issue_jobs(run.run_id)
        self.assertEqual(cancelled, 1)
        # 无活跃 job 阻塞 run-job 入队。
        _run_job, created = self.repo.enqueue_job(run.run_id, kind="run")
        self.assertTrue(created)
        self.assertIsNotNone(self.repo.claim_next_job("worker-a", lease_seconds=30))

    def test_distinct_reanalysis_targets_are_never_coalesced(self):
        """不同 issue 的 reanalyze 请求绝不能互相吞掉。"""
        run = make_run(status="completed")
        self.repo.create_run(run)
        for issue_id in (100, 200):
            self.repo.upsert_issue(DailyBriefIssue(run_id=run.run_id, issue_id=issue_id, buckets=[], status="completed"))
        job_a, created_a = self.repo.enqueue_job(run.run_id, kind="issue", issue_id=100)
        job_b, created_b = self.repo.enqueue_job(run.run_id, kind="issue", issue_id=200)
        self.assertTrue(created_a)
        self.assertTrue(created_b)
        self.assertNotEqual(job_a["job_id"], job_b["job_id"])
        # 同一 issue 的重复请求才允许合流。
        job_a2, created_a2 = self.repo.enqueue_job(run.run_id, kind="issue", issue_id=100)
        self.assertFalse(created_a2)
        self.assertEqual(job_a2["job_id"], job_a["job_id"])
        # run 级 job 与 issue 级 job 也各自独立。
        job_run, created_run = self.repo.enqueue_job(run.run_id, kind="run")
        self.assertTrue(created_run)
        self.assertNotEqual(job_run["job_id"], job_a["job_id"])

    def test_enqueue_job_requeues_with_fresh_started_at(self):
        """重排队刷新 started_at,避免 stale 恢复误杀刚排队的历史 run。"""
        run = make_run(status="completed", started_at="2020-01-01T00:00:00")
        self.repo.create_run(run)
        self.repo.enqueue_job(run.run_id, kind="run")
        refreshed = self.repo.get_run(run.run_id)
        self.assertGreater(refreshed.started_at, "2025-01-01")

    def test_enqueue_new_work_clears_cancel_request(self):
        """已停止 run 的显式重试必须清掉旧取消标志。"""
        run = make_run(status="analyzing")
        self.repo.create_run(run)
        self.assertTrue(self.repo.request_cancel(run.run_id))
        run.status = "cancelled"
        self.repo.update_run(run)
        self.repo.upsert_issue(DailyBriefIssue(
            run_id=run.run_id, issue_id=100, buckets=[], status="pending"
        ))

        self.repo.enqueue_job(run.run_id, kind="issue", issue_id=100)

        self.assertFalse(self.repo.is_cancel_requested(run.run_id))

    def test_stale_worker_cannot_overwrite_reclaimed_job(self):
        """租约过期被新 Worker 领取后,旧 Worker 的写入必须被拒绝。"""
        run = make_run(status="completed")
        self.repo.create_run(run)
        job, _ = self.repo.enqueue_job(run.run_id, kind="run")
        first = self.repo.claim_next_job("worker-a", lease_seconds=30)
        # 模拟租约过期:直接把 lease_expires_at 拨回过去。
        with self.repo._connect() as conn:
            conn.execute(
                "UPDATE redmine_daily_brief_jobs SET lease_expires_at='2000-01-01T00:00:00Z' "
                "WHERE job_id=?", (job["job_id"],)
            )
        second = self.repo.claim_next_job("worker-b", lease_seconds=30)
        self.assertIsNotNone(second)
        self.assertNotEqual(second["lease_token"], first["lease_token"])
        # 旧 Worker 迟到的 renew/finish/requeue 全部失败。
        self.assertFalse(self.repo.renew_job(
            job["job_id"], "worker-a", first["lease_token"], 30
        ))
        self.assertFalse(self.repo.finish_job(
            job["job_id"], "worker-a", first["lease_token"]
        ))
        self.assertFalse(self.repo.requeue_job(
            job["job_id"], "worker-a", first["lease_token"], reason="late"
        ))
        # 新 Worker 的操作仍然有效。
        self.assertTrue(self.repo.finish_job(
            job["job_id"], "worker-b", second["lease_token"]
        ))

    def test_issue_job_marks_only_target_pending(self):
        run = make_run(status="completed")
        self.repo.create_run(run)
        for issue_id in (1, 2):
            self.repo.upsert_issue(DailyBriefIssue(run_id=run.run_id, issue_id=issue_id, buckets=[], status="completed"))
        job, created = self.repo.enqueue_job(run.run_id, kind="issue", issue_id=2)
        self.assertTrue(created)
        self.assertEqual(job["issue_id"], 2)
        self.assertEqual(self.repo.get_run(run.run_id).status, "pending")
        self.assertEqual(self.repo.get_issue(run.run_id, 1).status, "completed")
        self.assertEqual(self.repo.get_issue(run.run_id, 2).status, "pending")

    def test_running_job_can_be_requeued_on_worker_shutdown(self):
        run = make_run()
        self.repo.create_run(run)
        job, _ = self.repo.enqueue_job(run.run_id)
        claimed = self.repo.claim_next_job("worker-a", lease_seconds=30)
        self.assertTrue(self.repo.requeue_job(
            job["job_id"], "worker-a", claimed["lease_token"], reason="worker stopping"
        ))
        self.assertEqual(self.repo.get_job(job["job_id"])["status"], "queued")
        self.assertEqual(self.repo.get_run(run.run_id).status, "pending")

    def test_same_path_rebuild_recovers_after_clear(self):
        """同路径清空后必须恢复可写，而不是让缓存的实例持续报 no such table。

        覆盖同 inode 清空（write_bytes 不换 inode）——旧备份离线恢复后
        数据库文件被整体替换，进程重启后同样从空库开始。
        """
        run = make_run()
        self.repo.create_run(run)

        self.repo.db_path.write_bytes(b"")
        loaded = self.repo.get_run(run.run_id)
        self.assertIsNone(loaded)
        self.repo.create_run(make_run())
        self.assertIsNotNone(self.repo.latest_run("u1"))


def _concurrent_init_worker(tmp: str, barrier_port: int) -> None:
    """子进程:与多个进程同时初始化同一 SQLite 库的 repository。"""
    import socket

    # 廉价同步:所有进程到齐 barrier 后同时开始,放大迁移竞态窗口。
    sock = socket.socket()
    try:
        sock.connect(("127.0.0.1", barrier_port))
    except OSError:
        pass
    finally:
        sock.close()
    DailyBriefRepository(Path(tmp))


def _concurrent_create_run_worker(tmp: str, mode: str, barrier_port: int) -> None:
    """子进程:与另一进程同时为同一 owner+date+mode 创建 run。"""
    import socket

    # 廉价同步:双方都连上 barrier 端口后同时开始,放大竞态窗口。
    sock = socket.socket()
    try:
        sock.connect(("127.0.0.1", barrier_port))
    except OSError:
        pass
    finally:
        sock.close()
    repo = DailyBriefRepository(Path(tmp))
    run = make_run(mode=mode)
    created = repo.create_run(run)
    result = created if created is not None else run
    (Path(tmp) / f"result-{mode}.txt").write_text(result.run_id, encoding="utf-8")


class CrossProcessConsistencyTests(unittest.TestCase):
    """跨进程一致性矩阵。

    Web 进程、daily_brief_worker、nightly/delta CLI 可能同时对同一
    owner SQLite 调 create_run/enqueue_job;一致性必须由数据库承担
    (ON CONFLICT / 唯一索引 / BEGIN IMMEDIATE),而不是 Python 进程锁。
    """

    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_root = Path(self._tmp.name)

    def test_concurrent_create_run_yields_single_row_and_same_run_id(self):
        import multiprocessing
        import socket

        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(4)
        barrier_port = listener.getsockname()[1]

        procs = [
            multiprocessing.Process(
                target=_concurrent_create_run_worker,
                args=(str(self.db_root), "nightly", barrier_port),
            )
            for _ in range(3)
        ]
        for proc in procs:
            proc.start()
        # 等 3 个子进程都到 barrier 再放行。
        accepted = 0
        listener.settimeout(10)
        while accepted < len(procs):
            conn, _ = listener.accept()
            conn.close()
            accepted += 1
        listener.close()
        for proc in procs:
            proc.join(timeout=20)
            self.assertEqual(proc.exitcode, 0)

        repo = DailyBriefRepository(self.db_root)
        import sqlite3
        with sqlite3.connect(repo.db_path) as conn:
            rows = conn.execute(
                "SELECT run_id FROM redmine_daily_brief_runs "
                "WHERE owner_id='u1' AND brief_date='2026-09-13' AND mode='nightly'"
            ).fetchall()
        self.assertEqual(len(rows), 1)
        # 所有子进程拿到同一个 run_id(胜者写入,其余读到既有记录)。
        ids = {
            (self.db_root / "result-nightly.txt").read_text(encoding="utf-8")
        }
        self.assertEqual(ids, {rows[0][0]})

    def test_concurrent_repository_initialization_is_process_safe(self):
        """8 进程同时初始化同一库:schema 迁移必须持 BEGIN IMMEDIATE 写锁。

        Web 进程、daily_brief worker、systemd、CLI 并发启动时,若迁移
        先 PRAGMA table_info 后 ALTER 而无写锁,会出现
        "duplicate column name" TOCTOU 崩溃(生产事故)。
        """
        import multiprocessing
        import socket

        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(16)
        barrier_port = listener.getsockname()[1]

        procs = [
            multiprocessing.Process(
                target=_concurrent_init_worker,
                args=(str(self.db_root), barrier_port),
            )
            for _ in range(8)
        ]
        for proc in procs:
            proc.start()
        accepted = 0
        listener.settimeout(30)
        while accepted < len(procs):
            conn, _ = listener.accept()
            conn.close()
            accepted += 1
        listener.close()
        for proc in procs:
            proc.join(timeout=60)
            self.assertEqual(proc.exitcode, 0, "concurrent init failed")

        # 迁移收敛:全部目标列恰好存在一次。
        import sqlite3

        db_path = DailyBriefRepository(self.db_root).db_path
        with sqlite3.connect(db_path) as conn:
            cols = [
                row[1]
                for row in conn.execute(
                    "PRAGMA table_info(redmine_daily_brief_runs)"
                )
            ]
        for column in ("data_quality", "last_sync_at", "source_sync_status"):
            self.assertEqual(
                cols.count(column), 1,
                f"column {column} must exist exactly once",
            )

    def test_concurrent_enqueue_same_issue_coalesces_to_one_job(self):
        import multiprocessing

        repo = DailyBriefRepository(self.db_root)
        run = make_run(status="completed")
        repo.create_run(run)
        repo.upsert_issue(DailyBriefIssue(
            run_id=run.run_id, issue_id=100, buckets=[], status="completed"
        ))

        def worker() -> None:
            child = DailyBriefRepository(self.db_root)
            child.enqueue_job(run.run_id, kind="issue", issue_id=100)

        procs = [multiprocessing.Process(target=worker) for _ in range(3)]
        for proc in procs:
            proc.start()
        for proc in procs:
            proc.join(timeout=20)
            self.assertEqual(proc.exitcode, 0)

        import sqlite3
        with sqlite3.connect(repo.db_path) as conn:
            rows = conn.execute(
                "SELECT status FROM redmine_daily_brief_jobs "
                "WHERE run_id=? AND kind='issue' AND issue_id=100",
                (run.run_id,),
            ).fetchall()
        # 并发重复请求合流为恰好一个 queued job;不允许丢失也不允许重复。
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "queued")

    def test_lease_expiration_requeues_and_new_worker_takes_over(self):
        """kill -9 语义:租约过期后任务被重新排队并可被接管。"""
        repo = DailyBriefRepository(self.db_root)
        run = make_run(status="completed")
        repo.create_run(run)
        job, _ = repo.enqueue_job(run.run_id, kind="run")
        claimed = repo.claim_next_job("crashed-worker", lease_seconds=30)
        self.assertIsNotNone(claimed)
        # 模拟进程死亡:租约拨到过去。
        import sqlite3
        with sqlite3.connect(repo.db_path) as conn:
            conn.execute(
                "UPDATE redmine_daily_brief_jobs "
                "SET lease_expires_at='2000-01-01T00:00:00Z' WHERE job_id=?",
                (job["job_id"],),
            )
        # 新 Worker claim:先回收过期租约再领取。
        taken = repo.claim_next_job("fresh-worker", lease_seconds=30)
        self.assertIsNotNone(taken)
        self.assertEqual(taken["job_id"], job["job_id"])
        self.assertEqual(taken["worker_id"], "fresh-worker")
        self.assertEqual(taken["attempt_count"], 2)
        self.assertEqual(repo.get_run(run.run_id).status, "pending")


class UpdateDisplaySubjectsTests(unittest.TestCase):
    """展示标题同步：同单号的多个历史 run 一次换新，未变化的不算更新。"""

    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = DailyBriefRepository(Path(self._tmp.name))

    def test_updates_all_runs_and_counts_real_changes(self):
        run_a = make_run()
        run_b = make_run(date="2026-09-14", mode="issue:653167")
        self.repo.create_run(run_a)
        self.repo.create_run(run_b)
        self.repo.upsert_issue(DailyBriefIssue(
            run_id=run_a.run_id, issue_id=653167, buckets=[], subject="rk3588 POWER",
        ))
        self.repo.upsert_issue(DailyBriefIssue(
            run_id=run_b.run_id, issue_id=653167, buckets=[], subject="rk3588 POWER",
        ))
        self.repo.upsert_issue(DailyBriefIssue(
            run_id=run_a.run_id, issue_id=111, buckets=[], subject="same title",
        ))
        changed = self.repo.update_issue_display_subjects({
            653167: "rk3588 Android16 SSI GMS测试项支持----POWER问题",
            111: "same title",
            222: "未镜像的单号",
        })
        self.assertEqual(changed, 2)
        for run in (run_a, run_b):
            self.assertEqual(
                self.repo.get_issue(run.run_id, 653167).subject,
                "rk3588 Android16 SSI GMS测试项支持----POWER问题",
            )
        self.assertEqual(self.repo.get_issue(run_a.run_id, 111).subject, "same title")


class IssueHistoryDeletionTests(unittest.TestCase):
    """按单号删除全部分析记录：范围、活跃保护与 owner 隔离。"""

    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = DailyBriefRepository(Path(self._tmp.name))

    def _save_issue_run(self, owner="u1", issue_id=653167, mode_suffix=":full:abc"):
        run = make_run(owner=owner, mode=f"issue:{issue_id}{mode_suffix}")
        self.repo.create_run(run)
        self.repo.upsert_issue(DailyBriefIssue(
            run_id=run.run_id, issue_id=issue_id, buckets=[], subject="demo",
        ))
        return run

    def test_delete_removes_every_run_of_issue_but_keeps_others(self):
        full = self._save_issue_run(mode_suffix=":full:abc")
        legacy = self._save_issue_run(mode_suffix="")
        other_issue = self._save_issue_run(issue_id=999, mode_suffix=":full:def")
        nightly = make_run(mode="nightly")
        self.repo.create_run(nightly)

        deleted = self.repo.delete_issue_history("u1", 653167)

        self.assertEqual(deleted, 2)
        self.assertIsNone(self.repo.get_run(full.run_id))
        self.assertIsNone(self.repo.get_run(legacy.run_id))
        self.assertIsNone(self.repo.get_issue(full.run_id, 653167))
        # 其他单号与晨报 run 不受影响。
        self.assertIsNotNone(self.repo.get_run(other_issue.run_id))
        self.assertIsNotNone(self.repo.get_run(nightly.run_id))
        self.assertIsNone(self.repo.latest_issue_run("u1", 653167))

    def test_delete_is_owner_scoped_and_missing_issue_is_noop(self):
        self._save_issue_run(owner="u1")
        # 其他 owner 的同单号记录不受影响。
        self.assertEqual(self.repo.delete_issue_history("u2", 653167), 0)
        self.assertIsNotNone(self.repo.latest_issue_run("u1", 653167))
        # 删除后再删为幂等 no-op。
        self.assertEqual(self.repo.delete_issue_history("u1", 653167), 1)
        self.assertEqual(self.repo.delete_issue_history("u1", 653167), 0)

    def test_delete_refuses_while_issue_has_active_job(self):
        run = self._save_issue_run()
        self.repo.enqueue_job(run.run_id, kind="issue", issue_id=653167)
        with self.assertRaises(DailyBriefIssueHistoryActiveError):
            self.repo.delete_issue_history("u1", 653167)
        # 活跃保护：记录保持完整。
        self.assertIsNotNone(self.repo.get_run(run.run_id))
        self.assertIsNotNone(self.repo.latest_issue_run("u1", 653167))

    def test_delete_allows_terminal_job_runs(self):
        run = self._save_issue_run()
        job, _queued = self.repo.enqueue_job(run.run_id, kind="issue", issue_id=653167)
        claimed = self.repo.claim_next_job("worker-a")
        self.assertEqual(claimed["job_id"], job["job_id"])
        self.assertTrue(self.repo.finish_job(
            claimed["job_id"], "worker-a", claimed["lease_token"]
        ))
        deleted = self.repo.delete_issue_history("u1", 653167)
        self.assertEqual(deleted, 1)
        self.assertIsNone(self.repo.get_run(run.run_id))


class DailyBriefJobClaimTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = DailyBriefRepository(Path(self._tmp.name))

    def _create_run(self, date: str) -> DailyBriefRun:
        run = DailyBriefRun(
            owner_id="u1",
            brief_date=date,
            mode="nightly",
            run_id=new_run_id(),
            status="completed",
        )
        self.repo.create_run(run)
        return run

    def _enqueue_issue(self, run: DailyBriefRun, issue_id: int) -> None:
        self.repo.upsert_issue(DailyBriefIssue(
            run_id=run.run_id,
            issue_id=issue_id,
            buckets=[],
            status="completed",
        ))
        self.repo.enqueue_job(run.run_id, kind="issue", issue_id=issue_id)

    def test_workers_serialize_jobs_per_run_without_blocking_other_runs(self):
        first_run = self._create_run("2026-09-13")
        second_run = self._create_run("2026-09-14")
        self._enqueue_issue(first_run, 100)
        self._enqueue_issue(first_run, 200)
        self._enqueue_issue(second_run, 300)

        first = self.repo.claim_next_job("worker-a", lease_seconds=30)
        second = self.repo.claim_next_job("worker-b", lease_seconds=30)

        self.assertEqual(
            {first["run_id"], second["run_id"]},
            {first_run.run_id, second_run.run_id},
        )
        self.assertIsNone(self.repo.claim_next_job("worker-c", lease_seconds=30))


@pytest.fixture
def repository(tmp_path: Path) -> DailyBriefRepository:
    return DailyBriefRepository(tmp_path / "u1")


def _issue(run_id: str, issue_id: int, status: str) -> DailyBriefIssue:
    return DailyBriefIssue(
        run_id=run_id, issue_id=issue_id, buckets=[], status=status,
    )


def test_settle_pending_issues_converges_active_rows(repository):
    repository.upsert_issue(_issue("run-1", 661066, "pending"))
    repository.upsert_issue(_issue("run-1", 661067, "analyzing"))
    repository.upsert_issue(_issue("run-1", 661068, "completed"))

    changed = repository.settle_pending_issues("run-1", "failed", "identity preflight failed")

    assert changed == 2
    settled = repository.get_issue("run-1", 661066)
    assert settled.status == "failed"
    assert settled.error == "identity preflight failed"
    assert settled.finished_at  # terminal rows carry a timestamp
    # An issue that already reached a terminal state keeps its own verdict.
    assert repository.get_issue("run-1", 661068).status == "completed"


def test_settle_pending_issues_is_scoped_to_one_run(repository):
    repository.upsert_issue(_issue("run-1", 661066, "pending"))
    repository.upsert_issue(_issue("run-2", 661066, "pending"))

    repository.settle_pending_issues("run-1", "failed")

    assert repository.get_issue("run-1", 661066).status == "failed"
    assert repository.get_issue("run-2", 661066).status == "pending"


def test_settle_pending_issues_is_idempotent(repository):
    repository.upsert_issue(_issue("run-1", 661066, "pending"))
    assert repository.settle_pending_issues("run-1", "failed") == 1
    # Second pass has nothing left in flight.
    assert repository.settle_pending_issues("run-1", "failed") == 0


def _expired_claim(repository, worker_id, lease_seconds=30):
    claimed = repository.claim_next_job(worker_id, lease_seconds=lease_seconds)
    assert claimed is not None
    with sqlite3.connect(repository.db_path) as conn:
        conn.execute(
            "UPDATE redmine_daily_brief_jobs SET lease_expires_at='2000-01-01T00:00:00Z' "
            "WHERE job_id=?",
            (claimed["job_id"],),
        )
    return claimed


def test_exhausted_job_is_failed_instead_of_requeued_forever(repository):
    run = make_run(status="completed", mode="issue:653167")
    repository.create_run(run)
    repository.upsert_issue(_issue(run.run_id, 653167, "pending"))
    job, _ = repository.enqueue_job(run.run_id, kind="issue", issue_id=653167)

    for attempt in range(MAX_JOB_ATTEMPTS):
        claimed = _expired_claim(repository, f"worker-{attempt}")
        assert claimed["attempt_count"] == attempt + 1

    # 第六次 claim：attempt_count 已达上限，job 不再被领取而是收敛为 failed。
    assert repository.claim_next_job("worker-final", lease_seconds=30) is None

    stored = repository.get_job(job["job_id"])
    assert stored["status"] == "failed"
    assert "exceeded" in stored["error"]
    # 单号 run 的 issue-job 拥有 run 终态收敛权：run 与 issue 都进入 failed。
    assert repository.get_run(run.run_id).status == "failed"
    assert repository.get_issue(run.run_id, 653167).status == "failed"


def test_exhausted_run_job_fails_its_queued_issues(repository):
    run = make_run(status="completed")
    repository.create_run(run)
    repository.upsert_issue(_issue(run.run_id, 101, "pending"))
    repository.upsert_issue(_issue(run.run_id, 102, "completed"))
    job, _ = repository.enqueue_job(run.run_id, kind="run")

    for attempt in range(MAX_JOB_ATTEMPTS):
        _expired_claim(repository, f"run-worker-{attempt}")

    assert repository.claim_next_job("run-worker-final", lease_seconds=30) is None
    assert repository.get_run(run.run_id).status == "failed"
    # 进行中的 issue 跟随 run 收敛；已完成的结果保留。
    assert repository.get_issue(run.run_id, 101).status == "failed"
    assert repository.get_issue(run.run_id, 102).status == "completed"
    assert repository.get_job(job["job_id"])["status"] == "failed"


def test_job_below_attempt_limit_still_requeues_on_expiry(repository):
    run = make_run(status="completed", mode="issue:653167")
    repository.create_run(run)
    repository.upsert_issue(_issue(run.run_id, 653167, "pending"))
    repository.enqueue_job(run.run_id, kind="issue", issue_id=653167)

    _expired_claim(repository, "worker-a")
    claimed = repository.claim_next_job("worker-b", lease_seconds=30)

    assert claimed is not None
    assert claimed["attempt_count"] == 2
    assert repository.get_run(run.run_id).status == "pending"

if __name__ == "__main__":
    unittest.main()
