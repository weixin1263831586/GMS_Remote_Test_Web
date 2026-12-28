"""Knowledge case fact merge, retained snapshot RAG, and evidence collection tests."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import pytest

from features.redmine.agent import ANALYSIS_COLLECTED, RedmineAgent
from features.redmine.cases.case_extractor import RedmineCaseExtractor
from features.redmine.evidence.intelligent import SnapshotCorpus, SnapshotNotFoundError
from features.redmine.knowledge.repository import RedmineKnowledgeDB
from features.redmine.knowledge.service import RedmineKnowledgeService
from features.redmine.repository import RedmineAgentDB
from features.redmine.tests.issues.test_agent_default_collection import (
    _Client,
    _ModelSpy,
    _ReportAnalyzer,
)
from foundation.observability.timestamps import utc_iso


class UpsertCaseFactMergeTests(unittest.TestCase):
    def setUp(self):
        self.db = RedmineKnowledgeDB(Path(tempfile.mktemp(suffix=".sqlite3")))

    def tearDown(self):
        path = Path(self.db.db_path) if hasattr(self.db, "db_path") else None
        if path and path.exists():
            path.unlink()

    def _rich_issue(self) -> dict:
        return {
            "issue_id": 123,
            "subject": "RK3576 Android16 GTS CtsCarrierApiTestCases fail",
            "status_name": "Feedback",
            "project_name": "Android TV",
            "assigned_to_name": "alice",
            "category": "GMS",
            "description": "RK3576 Android16 GTS failure on CtsCarrierApiTestCases",
        }

    def test_diagnostic_save_preserves_redmine_facts(self):
        """已有完整事实 + AI 空字段 → 非空字段全部保留。"""
        self.db.upsert_case_fact(RedmineCaseExtractor.extract(self._rich_issue()))
        ai_fact = {
            "issue_id": 123,
            "subject": "",
            "status_name": "",
            "project_name": "",
            "chip_platform": "",
            "android_version": "",
            "module": "",
            "problem_summary": "AI 摘要",
            "root_cause": "AI 根因",
            "solution": "AI 方案",
            "confidence": 0.8,
            "source_quality": "daily_brief_ai",
        }
        self.db.upsert_case_fact(ai_fact, merge_missing=True)
        fact = self.db.get_case_fact(123)
        self.assertEqual(fact["status_name"], "Feedback")
        self.assertEqual(fact["project_name"], "Android TV")
        self.assertEqual(fact["assigned_to_name"], "alice")
        self.assertEqual(fact["chip_platform"], "RK3576")
        self.assertEqual(fact["android_version"], "Android16")
        self.assertEqual(fact["root_cause"], "AI 根因")

    def test_existing_rich_fact_not_blanked_by_ai_fact(self):
        """回归：未传字段不得把已有记录降级为空（旧行为是 INSERT OR REPLACE）。"""
        self.db.upsert_case_fact(RedmineCaseExtractor.extract(self._rich_issue()))
        self.db.upsert_case_fact(
            {
                "issue_id": 123,
                "root_cause": "AI 根因",
            },
            merge_missing=True,
        )
        fact = self.db.get_case_fact(123)
        self.assertEqual(fact["subject"], "RK3576 Android16 GTS CtsCarrierApiTestCases fail")
        self.assertTrue(fact["problem_summary"] or fact["root_cause"])

    def test_default_upsert_keeps_replace_semantics(self):
        """不传 merge_missing 的调用方（批量导入/种子）行为不变。"""
        self.db.upsert_case_fact(RedmineCaseExtractor.extract(self._rich_issue()))
        self.db.upsert_case_fact({"issue_id": 123, "root_cause": "x"})
        fact = self.db.get_case_fact(123)
        self.assertEqual(fact["status_name"], "")
        self.assertEqual(fact["root_cause"], "x")

    def test_higher_historical_confidence_kept(self):
        self.db.upsert_case_fact(
            {
                "issue_id": 9,
                "subject": "s",
                "confidence": 100.0,
                "root_cause": "verified",
            }
        )
        self.db.upsert_case_fact(
            {
                "issue_id": 9,
                "root_cause": "ai guess",
                "confidence": 0.6,
            },
            merge_missing=True,
        )
        # 根因被替换：置信度跟随新结论，不继承旧结论的高分。
        self.assertEqual(self.db.get_case_fact(9)["root_cause"], "ai guess")
        self.assertEqual(self.db.get_case_fact(9)["confidence"], 0.6)

    def test_confidence_kept_when_conclusion_unchanged(self):
        self.db.upsert_case_fact(
            {
                "issue_id": 10,
                "subject": "s",
                "confidence": 0.95,
                "root_cause": "verified cause",
            }
        )
        self.db.upsert_case_fact(
            {
                "issue_id": 10,
                "problem_summary": "AI 补充摘要",
                "confidence": 0.5,
            },
            merge_missing=True,
        )
        fact = self.db.get_case_fact(10)
        # 未替换根因/方案：历史高置信度保留，AI 只补摘要。
        self.assertEqual(fact["root_cause"], "verified cause")
        self.assertEqual(fact["confidence"], 0.95)

    def test_collections_survive_merge(self):
        """回归：merge 不清空已有 keywords/evidence/symptoms。

        旧实现读 existing["keywords"]（DB 返回的是 keywords_json），三类
        集合在只更新根因时全部被清空。
        """
        self.db.upsert_case_fact(
            {
                "issue_id": 11,
                "subject": "s",
                "keywords": ["cts", "gts"],
                "evidence": {"log": "b.txt"},
                "symptoms": ["reboot"],
                "root_cause": "verified",
                "confidence": 0.9,
            }
        )
        self.db.upsert_case_fact(
            {
                "issue_id": 11,
                "root_cause": "new ai cause",
                "confidence": 0.6,
            },
            merge_missing=True,
        )
        fact = self.db.get_case_fact(11)
        self.assertEqual(fact["keywords_json"], ["cts", "gts"])
        self.assertEqual(fact["evidence_json"], {"log": "b.txt"})
        self.assertEqual(fact["symptoms_json"], ["reboot"])
        self.assertEqual(fact["root_cause"], "new ai cause")

    def test_real_error_signature_not_replaced_by_provenance_placeholder(self):
        """真实 error_signature 不被 provenance 占位符覆盖。

        历史 mapper 在提取器拿不到签名时写 "daily-brief:<date>"；这是
        非空 provenance 字符串，旧 merge 的"空才保留"挡不住它，真实签名
        被逐轮替换。新 merge 对 daily-brief: 前缀做防御。
        """
        self.db.upsert_case_fact(
            {
                "issue_id": 12,
                "subject": "s",
                "error_signature": "CtsSecurityHostTestCases#testAllDomainsEnforcing",
                "confidence": 0.9,
            }
        )
        self.db.upsert_case_fact(
            {
                "issue_id": 12,
                "error_signature": "daily-brief:2026-09-15",
                "root_cause": "ai cause",
                "confidence": 0.5,
            },
            merge_missing=True,
        )
        self.assertEqual(
            self.db.get_case_fact(12)["error_signature"],
            "CtsSecurityHostTestCases#testAllDomainsEnforcing",
        )

    def test_evidence_and_keywords_union_on_merge(self):
        """新 evidence/keywords 非空时 union/dedupe，不整体覆盖。"""
        self.db.upsert_case_fact(
            {
                "issue_id": 13,
                "subject": "s",
                "keywords": ["cts", "gts"],
                "evidence": {
                    "daily_brief_evidence": [{"source": "log", "quote": "a"}],
                    "manual_note": "operator verified",
                },
                "symptoms": ["reboot"],
                "confidence": 0.9,
            }
        )
        self.db.upsert_case_fact(
            {
                "issue_id": 13,
                "keywords": ["cts", "vts"],
                "evidence": {
                    "daily_brief_evidence": [{"source": "log", "quote": "a"}],
                },
                "root_cause": "new ai cause",
                "confidence": 0.6,
            },
            merge_missing=True,
        )
        fact = self.db.get_case_fact(13)
        # list 集合保序去重合并：旧值在前，新值追加。
        self.assertEqual(fact["keywords_json"], ["cts", "gts", "vts"])
        evidence = fact["evidence_json"]
        # dict key 级合并：未提及的 manual_note 保留，同名 list 证据去重合并。
        self.assertEqual(evidence["manual_note"], "operator verified")
        self.assertEqual(
            evidence["daily_brief_evidence"], [{"source": "log", "quote": "a"}]
        )


# ==== Retained Snapshot RAG Tests ====


def fixture_snapshot(tmp_path, owner):
    root = tmp_path / "redmine" / "by_user" / owner
    (root / "evidence").mkdir(parents=True)
    (root / "evidence" / "log.txt").write_text("kernel evidence: failure signature", encoding="utf-8")
    with sqlite3.connect(root / "evidence.sqlite3") as db:
        db.executescript(
            """
        CREATE TABLE redmine_evidence_snapshots(snapshot_id TEXT, status TEXT, content_sha256 TEXT, manifest_json TEXT);
        CREATE TABLE redmine_evidence_artifacts(snapshot_id TEXT, artifact_id TEXT, filename TEXT, kind TEXT,
           status TEXT, derived_status TEXT, stored_path TEXT, derived_text_path TEXT, sha256 TEXT);
        """
        )
        db.execute(
            "INSERT INTO redmine_evidence_snapshots VALUES(?,?,?,?)",
            (
                "snap",
                "ready",
                "rev",
                json.dumps(
                    {
                        "subject": "Boot failure",
                        "description": "initial observation",
                        "journals": [{"notes": "later resolution"}],
                    }
                ),
            ),
        )
        db.execute(
            "INSERT INTO redmine_evidence_artifacts VALUES(?,?,?,?,?,?,?,?,?)",
            ("snap", "a1", "log.txt", "log", "ready", "ready", "log.txt", "", "digest"),
        )
    return root


def test_snapshot_local_retrieval_reads_attachment_and_excludes_future_journal(tmp_path):
    root = fixture_snapshot(tmp_path, "a")
    corpus = SnapshotCorpus("a", "snap", include_journals=False, data_root=tmp_path)
    assert "journal:0" not in corpus.documents
    hit = corpus.search("failure signature", 4).hits[0]
    assert hit.metadata["document"] == "artifact:a1"
    assert corpus.current(hit)
    assert not corpus.search("later resolution", 4).hits
    (root / "evidence" / "log.txt").write_text("changed", encoding="utf-8")
    assert not corpus.current(hit)


def test_snapshot_does_not_read_other_owner(tmp_path):
    fixture_snapshot(tmp_path, "a")
    with pytest.raises(SnapshotNotFoundError):
        SnapshotCorpus("b", "snap", data_root=tmp_path)
    with pytest.raises(ValueError):
        SnapshotCorpus("../a", "snap", data_root=tmp_path)


def test_snapshot_revision_rechecked(tmp_path):
    root = fixture_snapshot(tmp_path, "a")
    corpus = SnapshotCorpus("a", "snap", data_root=tmp_path)
    hit = corpus.search("initial observation", 4).hits[0]
    assert corpus.current(hit)
    with sqlite3.connect(root / "evidence.sqlite3") as db:
        db.execute("UPDATE redmine_evidence_snapshots SET content_sha256='changed'")
    assert not corpus.current(hit)


# ==== Knowledge Fetch Collection Tests ====


@pytest.mark.asyncio
async def test_missing_issue_import_collects_evidence_without_a_model_call(tmp_path):
    with _ModelSpy() as spy:
        agent = RedmineAgent(
            db=RedmineAgentDB(db_path=tmp_path / "redmine.sqlite3", docs_dir=tmp_path / "docs"),
            attachments_dir=tmp_path / "attachments",
            ai_analyzer_factory=spy.factory,
            report_analyzer_factory=_ReportAnalyzer,
        )
        agent._make_client = lambda: _Client()
        service = RedmineKnowledgeService(
            knowledge_db=RedmineKnowledgeDB(tmp_path / "knowledge.sqlite3"),
            issue_repository=agent.db,
            agent=agent,
        )

        result = await service.batch_import_cases([101], fetch_missing=True)
        # A collected row is fresh for reply drafting: no second Redmine fetch.
        reply = await service.draft_agent_reply(101)

    assert spy.calls == []
    assert [item["status"] for item in result["items"]] == ["done"]
    assert agent.db.get_issue(101)["analysis_status"] == ANALYSIS_COLLECTED
    assert service.knowledge_db.get_case_fact(101) is not None
    assert reply["issue_id"] == 101
    assert reply["analysis_status"] == ANALYSIS_COLLECTED


@pytest.mark.parametrize(("status", "stale"), [("done", False), (ANALYSIS_COLLECTED, False), ("pending", True)])
def test_reply_drafting_treats_a_collected_row_as_fresh(tmp_path, status, stale):
    service = RedmineKnowledgeService(
        knowledge_db=RedmineKnowledgeDB(tmp_path / "knowledge.sqlite3"),
        issue_repository=None,
    )
    now = utc_iso()
    issue = {"analysis_status": status, "last_scanned_at": now, "updated_on": now}

    assert service._is_analysis_stale(issue) is stale


if __name__ == "__main__":
    unittest.main()
