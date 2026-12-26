"""Default issue collection stores evidence and rule fields without a model call."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from features.redmine.agent import ANALYSIS_COLLECTED, RedmineAgent
from features.redmine.analysis.ai import IssueModelAnalysis
from features.redmine.analysis.reporting import IssueReporting
from features.redmine.repository import RedmineAgentDB
from features.redmine.service import RedmineService
from foundation.observability.timestamps import local_clock


SUBJECT = "CtsSecurityTestCases testFailsAcrossUsers FAILURE"
FAILURE_REASON = "junit.framework.AssertionFailedError: expected [true] but found [false]"
# A background candidate carries its own text; none of it may become a conclusion.
CANDIDATE_MARKER = "VENDOR_KERNEL_PATCH_CANDIDATE"
MODEL_REPLY = json.dumps({
    "title": "MODEL_TITLE",
    "problem_description": "MODEL_DESCRIPTION",
    "error_info": "MODEL_ERROR_INFO",
    "error_analysis": "MODEL_ROOT_CAUSE",
    "solution": "MODEL_SOLUTION",
    "patch_direction": "MODEL_PATCH",
})


class _ModelSpy:
    """A wired model factory and provider that records every use of the model."""

    def __init__(self, response: str = "", error: Exception | None = None):
        self.response = response
        self.error = error
        self.calls: list[str] = []

    def factory(self, config):
        self.calls.append("factory")
        return SimpleNamespace(get_primary_provider=lambda: "primary")

    def request(self, *args, **kwargs):
        self.calls.append("request")
        if self.error is not None:
            raise self.error
        return self.response

    def __enter__(self):
        self._patches = [
            patch.object(IssueModelAnalysis, "load_config", return_value={
                "primary_provider": "primary",
                "providers": {"primary": {"base_url": "https://model.invalid", "model": "test-model"}},
            }),
            patch.object(IssueModelAnalysis, "call_model_raw", self.request),
        ]
        for item in self._patches:
            item.start()
        return self

    def __exit__(self, *exc_info):
        for item in self._patches:
            item.stop()


class _ReportAnalyzer:
    """Report analyzer double: the attachment holds one CTS failure."""

    def __init__(self, temp_dir=None):
        pass

    def analyze_file(self, path):
        return {
            "failures": [{"name": "testFailsAcrossUsers", "module": "CtsSecurityTestCases", "reason": FAILURE_REASON}],
            "summary": {},
            "details": {"type": "cts"},
        }


class _Client:
    """Redmine client double: one issue, one report attachment, one candidate."""

    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True

    async def get_current_user(self):
        return SimpleNamespace(firstname="黄", lastname="超群")

    def _stub(self):
        return SimpleNamespace(
            id=101, subject=SUBJECT, description="cts-tradefed test failed",
            status=SimpleNamespace(name="New"), priority=SimpleNamespace(name="Normal"),
            project=SimpleNamespace(name="GMS"), tracker=SimpleNamespace(name="Bug"),
            author=SimpleNamespace(name="客户"), assigned_to=SimpleNamespace(name="黄 超群"),
            created_on=local_clock() - timedelta(hours=1), updated_on=local_clock(),
            start_date=None, due_date=None, closed_on=None, done_ratio=0,
            custom_fields=[],
            journals=[SimpleNamespace(
                id="1", user=SimpleNamespace(name="客户", mail="customer@example.com"),
                created_on="2026-12-01T10:00:00", notes="test failed, please check", details=[],
            )],
        )

    async def get_issue(self, issue_id, include=None):
        return self._stub()

    async def list_issue_attachments(self, issue_id):
        return [SimpleNamespace(
            id=55, filename="report.zip", content_type="application/zip",
            content_url="https://redmine.invalid/attachments/download/55/report.zip", filesize=10,
        )]

    async def download_attachment(self, attachment_id, path, content_url):
        Path(path).write_bytes(b"PK\x05\x06" + b"\0" * 18)

    async def search_issues_by_subject(self, term, limit=10, status_id="*"):
        return [{
            "issue_id": 202,
            "status_name": "Closed",
            "subject": f"CtsSecurityTestCases testFailsAcrossUsers {FAILURE_REASON.split(':')[0]} {CANDIDATE_MARKER}",
        }]

    async def search_assigned_issues(self, created_from, created_to, limit):
        return [self._stub()]

    async def fetch_all_assigned_issues(self, status_id, limit):
        return [self._stub()]


def _agent(root: Path, spy: _ModelSpy, *, wired: bool = True) -> RedmineAgent:
    agent = RedmineAgent(
        db=RedmineAgentDB(db_path=root / "redmine.sqlite3", docs_dir=root / "docs"),
        attachments_dir=root / "attachments",
        ai_analyzer_factory=spy.factory if wired else None,
        report_analyzer_factory=_ReportAnalyzer,
    )
    agent._make_client = lambda: _Client()
    return agent


@pytest.mark.asyncio
async def test_default_pass_stores_evidence_without_a_model_call(tmp_path):
    with _ModelSpy() as spy:
        agent = _agent(tmp_path, spy)
        result = await agent.analyze_issue(_Client(), 101, "scan-1")

    assert spy.calls == []
    row = agent.db.get_issue(101)
    assert result["analysis_status"] == ANALYSIS_COLLECTED
    assert row["analysis_status"] == ANALYSIS_COLLECTED
    assert [journal["notes"] for journal in row["journals_json"]] == ["test failed, please check"]
    assert row["attachments_json"][0]["analysis_json"]["failures"][0]["module"] == "CtsSecurityTestCases"
    assert row["failures_json"][0]["name"] == "testFailsAcrossUsers"
    assert [(ref["issue_id"], ref["source"]) for ref in row["references_json"]] == [(202, "redmine_subject")]
    # Display fields are the rule output of the issue's own evidence.
    assert "AssertionFailedError" in row["error_info"]
    assert row["error_analysis"].startswith("失败模块: CtsSecurityTestCases")
    assert row["ai_json"] == {}
    for key in ("error_info", "error_analysis", "solution", "patch_direction", "summary", "reply_draft"):
        assert CANDIDATE_MARKER not in str(row[key])
    # Read-time enrichment keeps every stored field of a collected row.
    enriched = IssueReporting.enrich_issue_display_fields(row)
    assert all(enriched[key] == row[key] for key in row)
    assert "#202" in Path(row["doc_path"]).read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_scan_collects_issues_without_a_model_call(tmp_path):
    with _ModelSpy() as spy:
        agent = _agent(tmp_path, spy)
        scan = await agent.run(hours=48, max_issues=5, run_id="run-1")

    assert spy.calls == []
    assert (scan["status"], scan["processed_count"], scan["failed_count"]) == ("done", 1, 0)
    assert agent.db.get_issue(101)["analysis_status"] == ANALYSIS_COLLECTED
    assert "#101" in Path(scan["report_path"]).read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_sync_collects_new_issues_without_a_model_call(tmp_path):
    with _ModelSpy() as spy:
        agent = _agent(tmp_path, spy)
        sync = await agent.sync_all_assigned_issues(analyze_new=True, max_analyze=5, run_id="sync-1")

    assert spy.calls == []
    assert (sync["status"], sync["new_count"], sync["analyzed_count"], sync["failed_count"]) == ("done", 1, 1, 0)
    row = agent.db.get_issue(101)
    assert row["analysis_status"] == ANALYSIS_COLLECTED
    assert row["failures_json"][0]["name"] == "testFailsAcrossUsers"


@pytest.mark.asyncio
async def test_explicit_request_opts_in_to_the_model_summary(tmp_path):
    with _ModelSpy(response=MODEL_REPLY) as spy:
        agent = _agent(tmp_path, spy)
        await agent.analyze_issue(_Client(), 101, "fetch-1", model_summary=True)

    assert spy.calls == ["factory", "request"]
    row = agent.db.get_issue(101)
    assert row["analysis_status"] == "done"
    assert row["ai_json"]["success"] is True
    assert row["error_analysis"] == "MODEL_ROOT_CAUSE"
    assert row["solution"] == "MODEL_SOLUTION"
    assert "MODEL_PATCH" in row["patch_direction"]


@pytest.mark.asyncio
async def test_default_pass_keeps_an_archived_model_summary(tmp_path):
    archived = {
        "issue_id": 101,
        "subject": SUBJECT,
        "analysis_status": "done",
        "ai_json": {"success": True},
        "error_info": "MODEL_ERROR_INFO",
        "error_analysis": "MODEL_ROOT_CAUSE",
        "solution": "MODEL_SOLUTION",
        "patch_direction": "MODEL_PATCH",
        "summary": "MODEL_SUMMARY",
        "reply_draft": "MODEL_REPLY",
    }
    with _ModelSpy() as spy:
        agent = _agent(tmp_path, spy)
        agent.db.upsert_issue(archived)
        await agent.analyze_issue(_Client(), 101, "scan-2")

    assert spy.calls == []
    row = agent.db.get_issue(101)
    assert row["analysis_status"] == "done"
    assert row["ai_json"] == {"success": True}
    for key in ("error_info", "error_analysis", "solution", "patch_direction", "summary", "reply_draft"):
        assert row[key] == archived[key]
    # Fresh evidence is stored around the archived conclusion.
    assert row["failures_json"][0]["name"] == "testFailsAcrossUsers"
    assert [ref["issue_id"] for ref in row["references_json"]] == [202]
    assert "MODEL_ROOT_CAUSE" in Path(row["doc_path"]).read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_default_pass_relabels_a_row_without_a_model_summary(tmp_path):
    legacy = {
        "issue_id": 101,
        "subject": SUBJECT,
        "analysis_status": "done",
        "ai_json": {"success": False, "error": "AI model not configured"},
        "error_analysis": "OLD_RULE_TEXT",
    }
    with _ModelSpy() as spy:
        agent = _agent(tmp_path, spy)
        agent.db.upsert_issue(legacy)
        await agent.analyze_issue(_Client(), 101, "scan-3")

    assert spy.calls == []
    row = agent.db.get_issue(101)
    # ``done`` requires a model summary; the stored non-model marker is kept.
    assert row["analysis_status"] == ANALYSIS_COLLECTED
    assert row["ai_json"] == legacy["ai_json"]
    assert row["error_analysis"] != "OLD_RULE_TEXT"
    assert row["error_analysis"].startswith("失败模块: CtsSecurityTestCases")


@pytest.mark.asyncio
async def test_default_pass_clears_a_failed_attempt_error(tmp_path):
    with _ModelSpy() as spy:
        agent = _agent(tmp_path, spy)
        agent.db.upsert_issue({
            "issue_id": 101, "subject": SUBJECT, "analysis_status": "failed", "error": "analysis failed",
        })
        await agent.analyze_issue(_Client(), 101, "scan-4")

    row = agent.db.get_issue(101)
    assert row["analysis_status"] == ANALYSIS_COLLECTED
    assert not row["error"]


@pytest.mark.asyncio
async def test_explicit_request_analyzes_a_collected_row_then_reuses_the_result(tmp_path):
    with _ModelSpy(response=MODEL_REPLY) as spy:
        agent = _agent(tmp_path, spy)
        await agent.analyze_issue(_Client(), 101, "scan-1")
        service = RedmineService(repository=agent.db, agent=agent)

        started = await service.fetch_and_analyze_issue(101)
        await service.task.task
        reused = await service.fetch_and_analyze_issue(101)

    # Only the explicit request runs the model; a collected row is not reused.
    assert spy.calls == ["factory", "request"]
    assert started["success"] is True
    assert started["run_id"].startswith("fetch-")
    row = agent.db.get_issue(101)
    assert row["analysis_status"] == "done"
    assert row["ai_json"]["success"] is True
    assert row["error_analysis"] == "MODEL_ROOT_CAUSE"
    assert reused == {"success": True, "data": {"action": "exists", "issue": row}}


@pytest.mark.parametrize(("wired", "response", "error"), [
    (False, "", "AI model not configured"),
    (True, "not json", "model summary failed"),
])
@pytest.mark.asyncio
async def test_requested_model_summary_failure_is_not_reusable(tmp_path, wired, response, error):
    with _ModelSpy(response) as spy:
        agent = _agent(tmp_path, spy, wired=wired)
        service = RedmineService(repository=agent.db, agent=agent)

        started = await service.fetch_and_analyze_issue(101)
        await service.task.task
        retry = await service.fetch_and_analyze_issue(101)
        await service.task.task

    assert started["success"] is True
    assert spy.calls == (["factory", "request"] * 2 if wired else [])
    row = agent.db.get_issue(101)
    assert row["analysis_status"] == "failed"
    assert row["error"] == error
    assert row["ai_json"]["success"] is False
    # The evidence is stored and the next explicit request analyzes again.
    assert row["failures_json"][0]["name"] == "testFailsAcrossUsers"
    assert "run_id" in retry


@pytest.mark.asyncio
async def test_requested_model_summary_error_is_redacted_on_the_issue_row(tmp_path):
    provider_error = (
        "HTTPSConnectionPool(host='model.invalid', port=443): Max retries exceeded "
        "(url: https://agent:hunter2@model.invalid/v1/chat?api_key=sk-abcdef123456)"
    )
    with _ModelSpy(error=RuntimeError(provider_error)) as spy:
        agent = _agent(tmp_path, spy)
        service = RedmineService(repository=agent.db, agent=agent)

        started = await service.fetch_and_analyze_issue(101)
        await service.task.task

    assert started["success"] is True
    assert spy.calls == ["factory", "request"]
    row = agent.db.get_issue(101)
    assert row["analysis_status"] == "failed"
    # The ordinary issue row never carries provider credentials.
    assert "***REDACTED***" in row["error"]
    assert "hunter2" not in row["error"]
    assert "sk-abcdef123456" not in row["error"]
    # The model diagnostic keeps the provider's own failure text.
    assert row["ai_json"]["error"] == provider_error


@pytest.mark.asyncio
async def test_sync_does_not_recollect_a_collected_row(tmp_path):
    with _ModelSpy() as spy:
        agent = _agent(tmp_path, spy)
        await agent.analyze_issue(_Client(), 101, "scan-1")
        agent.analyze_issue = AsyncMock(wraps=agent.analyze_issue)
        sync = await agent.sync_all_assigned_issues(analyze_new=True, max_analyze=5, run_id="sync-2")

    assert spy.calls == []
    assert agent.analyze_issue.await_count == 0
    assert (sync["status"], sync["updated_count"], sync["analyzed_count"], sync["failed_count"]) == ("done", 1, 0, 0)
    row = agent.db.get_issue(101)
    assert row["analysis_status"] == ANALYSIS_COLLECTED
    # The metadata refresh keeps the collected evidence.
    assert row["failures_json"][0]["name"] == "testFailsAcrossUsers"
