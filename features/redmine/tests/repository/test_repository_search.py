"""Tests for Redmine issue repository search, storage consistency, and task projection repair."""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
import unittest
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from multiprocessing import get_context
from pathlib import Path

import pytest

from features.redmine.ai_execution_ledger import AIExecutionLedger
from features.redmine.api import _enrich_issue_for_display
from features.redmine.evidence.store import EvidenceStore
from features.redmine.knowledge.repository import RedmineKnowledgeDB
from features.redmine.repository import RedmineAgentDB
from features.redmine.repository.storage import RepositoryStorageMixin
from features.redmine.service import RedmineService
from foundation.storage.database import connect_sqlite
from foundation.task_runtime.lifecycle import idempotency_key
from foundation.task_runtime.mirror import (
    bind_task_registry,
    flush_task_outbox,
    stage_task_mirror,
)
from foundation.task_runtime.registry import TaskRegistry


class RepositorySearchTests(unittest.TestCase):
    def test_redmine_stores_recover_after_runtime_data_directory_deletion(self):
        root = Path(tempfile.mkdtemp())
        try:
            repo = RedmineAgentDB(root / "redmine.sqlite3", root / "docs")
            knowledge = RedmineKnowledgeDB(root / "knowledge.sqlite3")

            shutil.rmtree(root)

            self.assertEqual(repo.list_all_issues(), [])
            self.assertIsNone(knowledge.get_case_fact(123))
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_list_all_issues_search_matches_issue_id(self):
        repo = RedmineAgentDB(Path(tempfile.mktemp(suffix=".sqlite3")), Path(tempfile.mkdtemp()))
        repo.upsert_issue({
            "issue_id": 598972,
            "run_id": "test",
            "subject": "RK3576 Android16 VtsHalPowerTargetTest模块PowerAidl#hasFixedPerformance",
            "description": "PowerAidl failure without numeric id in text",
            "status_name": "Closed",
            "priority_name": "Normal",
            "journals_json": [],
            "attachments_json": [],
            "failures_json": [],
            "references_json": [],
            "ai_json": {},
        })

        rows = repo.list_all_issues(search="598972")

        self.assertEqual([row["issue_id"] for row in rows], [598972])

    def test_display_enrichment_reports_no_attachments_without_metadata(self):
        repo = RedmineAgentDB(Path(tempfile.mktemp(suffix=".sqlite3")), Path(tempfile.mkdtemp()))
        repo.upsert_issue({
            "issue_id": 598972,
            "run_id": "test",
            "subject": "RK3576 Android16 VtsHalPowerTargetTest模块PowerAidl#hasFixedPerformance",
            "description": "Power/PowerAidl#hasFixedPerformance FAILURE\nActual: false\nExpected: true",
            "status_name": "Closed",
            "priority_name": "Normal",
            "journals_json": [],
            "attachments_json": [],
            "failures_json": [],
            "references_json": [],
            "ai_json": {},
        })
        service = RedmineService(
            repository=repo,
            knowledge_db=RedmineKnowledgeDB(Path(tempfile.mktemp(suffix=".sqlite3"))),
        )

        enriched = _enrich_issue_for_display(
            service, repo.get_issue(598972), base_url="https://redmine.example"
        )

        # 无附件元数据时不得伪造硬编码的附件清单。
        self.assertEqual(enriched["attachment_links"], [])
        self.assertIn("# Redmine #598972", enriched["doc_content"])
        self.assertIn("附件链接", enriched["doc_content"])


class HistorySearchTests(unittest.TestCase):
    """search_history：跨工单历史检索（相似问题 + 可参考修复）。"""

    def _repo_with_issues(self) -> RedmineAgentDB:
        repo = RedmineAgentDB(Path(tempfile.mktemp(suffix=".sqlite3")), Path(tempfile.mkdtemp()))
        repo.upsert_issue({
            "issue_id": 646504, "run_id": "t", "status_name": "Closed",
            "subject": "RK3576 Android16 SSI merge 编译错误",
            "description": "SSI+GRF 合包", "journals_json": [], "attachments_json": [],
            "failures_json": [], "references_json": [], "ai_json": {},
            "is_resolved": 1, "solution": "SSI 包先 apply，再 merge GRF 补丁，最后替换 apex 签名",
        })
        repo.upsert_issue({
            "issue_id": 650761, "run_id": "t", "status_name": "Feedback",
            "subject": "RK3562 Android16 SSI SDK 支持咨询",
            "description": "Android16 SDK 是否支持 RK3562", "journals_json": [],
            "attachments_json": [], "failures_json": [], "references_json": [],
            "ai_json": {}, "is_resolved": 0,
        })
        return repo

    def test_search_history_returns_resolved_first_with_fix(self):
        repo = self._repo_with_issues()
        hits = repo.search_history("Android16 SSI", exclude_issue_id=650761, limit=5)
        self.assertTrue(hits)
        self.assertEqual(hits[0]["issue_id"], 646504)
        self.assertTrue(hits[0]["is_resolved"])
        self.assertIn("merge", hits[0]["solution"])
        self.assertNotIn(650761, [h["issue_id"] for h in hits])

    def test_search_history_trims_and_limits(self):
        repo = self._repo_with_issues()
        repo.upsert_issue({
            "issue_id": 1, "run_id": "t", "status_name": "Closed",
            "subject": "Android16 SSI 其他", "description": "x", "journals_json": [],
            "attachments_json": [], "failures_json": [], "references_json": [],
            "ai_json": {}, "is_resolved": 1, "solution": "长" * 1000,
        })
        hits = repo.search_history("Android16 SSI", limit=2)
        self.assertEqual(len(hits), 2)
        long_fix = next(h for h in hits if h["issue_id"] == 1)
        self.assertLessEqual(len(long_fix["solution"]), 401)  # 400 + 省略号

    def test_search_history_empty_query(self):
        repo = self._repo_with_issues()
        self.assertEqual(repo.search_history("   "), [])

    def test_search_history_flags_background_only_hits(self):
        """只命中 SoC 型号等背景词的条目 distinctive_matches 必须为空。"""
        repo = self._repo_with_issues()
        # 补 3 条 RK3588 工单让 RK3588 df 占比超线，同时保持 power_ext 稀缺。
        for i in (649356, 647558, 643254):
            repo.upsert_issue({
                "issue_id": i, "run_id": "t", "status_name": "Closed",
                "subject": f"RK3588 Android16 EDLA GTS 用例{i}",
                "description": "RK3588 平台通用测试问题", "journals_json": [],
                "attachments_json": [], "failures_json": [], "references_json": [],
                "ai_json": {}, "is_resolved": 1, "solution": "通用适配",
            })
        repo.upsert_issue({
            "issue_id": 598972, "run_id": "t", "status_name": "Closed",
            "subject": "RK3576 Android16 VtsHalPowerTargetTest power_ext 不支持",
            "description": "power_ext FIXED_PERFORMANCE 签名",
            "journals_json": [], "attachments_json": [], "failures_json": [],
            "references_json": [], "ai_json": {}, "is_resolved": 1,
            "solution": "补齐 power_ext fixed performance 配置",
        })
        hits = repo.search_history("RK3588 power_ext", exclude_issue_id=650761, limit=10)
        by_id = {h["issue_id"]: h for h in hits}
        # 仅命中背景词（SoC 型号）→ 无区分词；命中故障签名词 → 有区分词。
        self.assertEqual(by_id[649356]["matched_terms"], ["RK3588"])
        self.assertEqual(by_id[649356]["distinctive_matches"], [])
        self.assertIn("power_ext", by_id[598972]["distinctive_matches"])
        # IDF 加权重排：同为已解决时，命中区分词的排在前。
        self.assertLess(
            hits.index(by_id[598972]),
            hits.index(by_id[649356]),
        )


# ==== Storage Consistency Tests ====


def test_scheduled_run_claim_is_persisted_across_repository_instances(tmp_path, monkeypatch):
    monkeypatch.setattr("features.redmine.repository.schema.utc_iso", lambda: "2026-12-03T10:00:00Z")
    first = RedmineAgentDB(tmp_path / "redmine.sqlite3", tmp_path / "docs")
    second = RedmineAgentDB(tmp_path / "redmine.sqlite3", tmp_path / "docs")
    window = ("2026-12-02T10:00:00Z", "2026-12-03T10:00:00Z", 10)
    with ThreadPoolExecutor(2) as pool:
        claims = [
            pool.submit(repository.create_run, f"schedule-{number}", "scheduled", *window)
            for number, repository in enumerate((first, second))
        ]
        assert sorted(claim.result() for claim in claims) == [False, True]
    assert first.mark_stale_running_runs() == 1
    assert not second.create_run("retry-after-restart", "scheduled", *window)
    assert second.create_run("manual-scan", "manual", *window)


def _claim_today_at_process_start(root, number):
    repository = RedmineAgentDB(root / "redmine.sqlite3", root / "docs")
    return repository.create_run(f"scheduled-{number}", "scheduled", "", "", 10)


def test_cold_initialization_and_scheduled_claim_are_process_safe(tmp_path):
    with ProcessPoolExecutor(4, mp_context=get_context("spawn")) as pool:
        claims = [pool.submit(_claim_today_at_process_start, tmp_path, number) for number in range(4)]
        assert sorted(claim.result(timeout=30) for claim in claims) == [False, False, False, True]


@pytest.mark.parametrize(
    "repository,table,payload",
    [
        (RepositoryStorageMixin(), "redmine_agent_issue_fts", {"issue_id": 1}),
        (
            RedmineKnowledgeDB.__new__(RedmineKnowledgeDB),
            "redmine_case_facts_fts",
            {
                "issue_id": 1,
                "subject": "new",
                "problem_summary": "",
                "error_signature": "",
                "root_cause": "",
                "solution": "",
                "keywords_json": "[]",
            },
        ),
    ],
)
def test_failed_fts_replacement_rolls_back_delete(repository, table, payload):
    with sqlite3.connect(":memory:") as conn:
        conn.execute(f"CREATE TABLE {table} (issue_id INTEGER, subject TEXT)")
        conn.execute(f"INSERT INTO {table} VALUES (1, 'old')")
        conn.commit()
        with pytest.raises(sqlite3.OperationalError), conn:
            repository._replace_fts(conn, payload)
        assert conn.execute(f"SELECT subject FROM {table}").fetchone() == ("old",)


def test_issue_documents_use_atomic_publication(tmp_path):
    repository = RepositoryStorageMixin()
    repository.docs_dir = tmp_path
    path = repository.write_issue_doc(1, "first")
    assert path == str(tmp_path / "redmine-1.md")
    repository.write_issue_doc(1, "second")
    assert (tmp_path / "redmine-1.md").read_text(encoding="utf-8") == "second"
    assert list(tmp_path.iterdir()) == [tmp_path / "redmine-1.md"]


def test_scheduled_retry_budget_survives_restart_and_claim_closes_occurrence(tmp_path):
    db = tmp_path / "redmine.sqlite3"
    docs = tmp_path / "docs"
    instances = [RedmineAgentDB(db, docs), RedmineAgentDB(db, docs)]
    day = "2026-12-03"

    def reserve(repository, now, scan_day=day):
        return repository.reserve_scheduled_attempt(scan_day, now, retry_delay=30, max_attempts=2)

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(lambda repo: reserve(repo, 100), instances)) == [False, True]
    restarted = RedmineAgentDB(db, docs)
    assert not reserve(restarted, 129)
    assert reserve(restarted, 130)
    assert not reserve(restarted, 160)
    assert restarted.create_run("scheduled-id", "scheduled", "", "", 10, scheduled_day=day)
    assert not restarted.create_run("duplicate", "scheduled", "", "", 10, scheduled_day=day)
    assert reserve(restarted, 160, "2026-12-04")


def test_late_redmine_worker_cannot_overwrite_terminal_scan(tmp_path):
    repository = RedmineAgentDB(tmp_path / "redmine.sqlite3", tmp_path / "docs")
    assert repository.create_run("scan-1", "manual", "", "", 10)
    assert repository.mark_stale_running_runs() == 1
    repository.update_run("scan-1", status="done", report_path="late-report")
    stored = repository.list_runs()[0]
    assert stored["status"] == "interrupted"
    assert stored["report_path"] is None


# ==== Task Projection Repair Tests ====


def _quarantined_head(db_path: Path) -> tuple[int, str]:
    with connect_sqlite(db_path) as conn:
        row = conn.execute(
            "SELECT seq, conflict_reason FROM task_status_outbox WHERE conflict_reason != ''"
        ).fetchone()
    assert row is not None and row[1], "expected a quarantined outbox head"
    return int(row[0]), str(row[1])


def _outbox_count(db_path: Path) -> int:
    with connect_sqlite(db_path) as conn:
        return int(conn.execute("SELECT COUNT(*) FROM task_status_outbox").fetchone()[0])


# ==== redmine_scan（系统扫描：无账号身份） ====


def test_redmine_scan_repair_verifies_run_state(tmp_path):
    registry = TaskRegistry(tmp_path / "tasks.db")
    bind_task_registry(registry)
    try:
        db = RedmineAgentDB(db_path=tmp_path / "redmine.sqlite3", docs_dir=tmp_path / "docs")
        assert db.create_run("scan-1", "nightly", "2026-12-01", "2026-12-02", 50)
        durable = idempotency_key("redmine_scan", "scan-1", owner_id="")
        assert registry.get(durable, owner_id="").status == "running"

        # 真实完成：running -> done 是契约内的合法跃迁。
        db.update_run("scan-1", status="done")
        assert registry.get(durable, owner_id="").status == "done"

        # 终态后改写：failed 已入账的 scan-2 声称 done，必须隔离。
        assert db.create_run("scan-2", "nightly", "2026-12-01", "2026-12-02", 50)
        durable2 = idempotency_key("redmine_scan", "scan-2", owner_id="")
        db.update_run("scan-2", status="failed")
        assert registry.get(durable2, owner_id="").status == "failed"
        with connect_sqlite(db.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE redmine_agent_runs SET status='done' WHERE run_id='scan-2'"
            )
            stage_task_mirror(conn, "redmine_scan", "scan-2", owner_id="", status="done")
        assert flush_task_outbox(db.db_path) == 0
        seq, reason = _quarantined_head(db.db_path)
        assert db.repair_outbox_conflict(seq=seq, expected_reason="wrong") is False
        # 领域行同样声称 done，但注册表已记录终态 failed：终态不可复活。
        assert db.repair_outbox_conflict(seq=seq, expected_reason=reason) is False
        assert registry.get(durable2, owner_id="").status == "failed"
        assert _outbox_count(db.db_path) == 1
    finally:
        bind_task_registry(None)


# ==== ai_execution（账号回执：owner/actor 一致性） ====


def _ledger_kwargs() -> dict:
    return {
        "owner_id": "owner-a",
        "actor_id": "actor-a",
        "purpose": "issue_diagnosis",
        "issue_id": 648526,
        "subject": "#648526 boot loop",
        "provider": "kkagent",
        "model": "kimi-k2",
        "prompt_version": "v7",
        "analyzer_version": "0.22.36",
        "input_hash": "a" * 64,
    }


def test_ai_execution_repair_verifies_receipt_identity(tmp_path):
    registry = TaskRegistry(tmp_path / "tasks.db")
    bind_task_registry(registry)
    try:
        ledger = AIExecutionLedger(tmp_path / "receipts.sqlite3")
        receipt = ledger.begin(**_ledger_kwargs())
        receipt_id = receipt["receipt_id"]
        durable = idempotency_key("ai_execution", receipt_id, owner_id="owner-a")
        assert registry.get(durable, owner_id="owner-a").status == "pending"

        # 同身份的真实终态：pending -> completed 合法投递。
        with connect_sqlite(ledger.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE redmine_ai_execution_receipts SET status='completed' WHERE receipt_id=?",
                (receipt_id,),
            )
            stage_task_mirror(
                conn,
                "ai_execution",
                receipt_id,
                owner_id="owner-a",
                actor_id="actor-a",
                status="completed",
            )
        assert flush_task_outbox(ledger.db_path) == 1
        assert registry.get(durable, owner_id="owner-a").status == "completed"

        # 换 actor 的越级回执：身份与创建记录不符，隔离且 repair 拒绝。
        kwargs2 = {**_ledger_kwargs(), "issue_id": 648527, "input_hash": "b" * 64}
        receipt2 = ledger.begin(**kwargs2)["receipt_id"]
        with connect_sqlite(ledger.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE redmine_ai_execution_receipts"
                " SET status='completed', actor_id='actor-zz' WHERE receipt_id=?",
                (receipt2,),
            )
            stage_task_mirror(
                conn,
                "ai_execution",
                receipt2,
                owner_id="owner-a",
                actor_id="actor-zz",
                status="completed",
            )
        assert flush_task_outbox(ledger.db_path) == 0
        seq, reason = _quarantined_head(ledger.db_path)
        assert ledger.repair_outbox_conflict(seq=seq, expected_reason="wrong") is False
        assert ledger.repair_outbox_conflict(seq=seq, expected_reason=reason) is False
        durable2 = idempotency_key("ai_execution", receipt2, owner_id="owner-a")
        assert registry.get(durable2, owner_id="owner-a").status != "completed"
        assert _outbox_count(ledger.db_path) == 1
    finally:
        bind_task_registry(None)


# ==== evidence_snapshot（owner 隔离库：actor 一致性） ====


def test_evidence_repair_verifies_snapshot_actor(tmp_path):
    registry = TaskRegistry(tmp_path / "tasks.db")
    bind_task_registry(registry)
    try:
        store = EvidenceStore(tmp_path / "owner-a")
        snapshot_id = store.create_snapshot(issue_id=7, actor_id="actor-a")["snapshot_id"]
        durable = idempotency_key("evidence_snapshot", snapshot_id, owner_id="owner-a")
        assert registry.get(durable, owner_id="owner-a").status == "queued"

        # 真实推进：queued -> fetching -> ready 合法投递。
        for status in ("fetching", "ready"):
            with connect_sqlite(store.db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE redmine_evidence_snapshots SET status=? WHERE snapshot_id=?",
                    (status, snapshot_id),
                )
                stage_task_mirror(
                    conn,
                    "evidence_snapshot",
                    snapshot_id,
                    owner_id="owner-a",
                    actor_id="actor-a",
                    status=status,
                )
            assert flush_task_outbox(store.db_path) == 1
        assert registry.get(durable, owner_id="owner-a").status == "ready"

        # 换 actor 的回执：隔离且 repair 不强推（终态永不被他人改写）。
        snapshot2 = store.create_snapshot(issue_id=8, actor_id="actor-a")["snapshot_id"]
        with connect_sqlite(store.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE redmine_evidence_snapshots SET status='ready' WHERE snapshot_id=?",
                (snapshot2,),
            )
            stage_task_mirror(
                conn,
                "evidence_snapshot",
                snapshot2,
                owner_id="owner-a",
                actor_id="actor-zz",
                status="ready",
            )
        assert flush_task_outbox(store.db_path) == 0
        seq, reason = _quarantined_head(store.db_path)
        assert store.repair_outbox_conflict(seq=seq, expected_reason="wrong") is False
        assert store.repair_outbox_conflict(seq=seq, expected_reason=reason) is False
        durable2 = idempotency_key("evidence_snapshot", snapshot2, owner_id="owner-a")
        assert registry.get(durable2, owner_id="owner-a").status == "queued"
        assert _outbox_count(store.db_path) == 1
    finally:
        bind_task_registry(None)


if __name__ == "__main__":
    unittest.main()
