"""Knowledge import of a missing issue collects evidence without a model call."""

from __future__ import annotations

import pytest

from features.redmine.agent import ANALYSIS_COLLECTED, RedmineAgent
from features.redmine.knowledge.repository import RedmineKnowledgeDB
from features.redmine.knowledge.service import RedmineKnowledgeService
from features.redmine.repository import RedmineAgentDB
from features.redmine.tests.issues.test_agent_default_collection import (
    _Client,
    _ModelSpy,
    _ReportAnalyzer,
)
from foundation.observability.timestamps import utc_iso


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
