"""Daily Brief 端点的 scope / human-only 边界测试。

从 test_daily_brief_api.py 拆出（文件尺寸预算内聚块）：
agent token 能力边界 + human session 触发路径。
"""

from __future__ import annotations

import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import features.redmine.daily_brief.api as daily_brief_api
import features.redmine.daily_brief.repository as brief_repo
from features.auth import CurrentUser
from features.redmine.analysis.kkagent import KkAgentAnalysisResult
from features.redmine.daily_brief.owner_policy import is_daily_brief_owner_eligible
from features.redmine.daily_brief.service import DailyBriefService
from features.redmine.tests.daily_brief.test_daily_brief_api import TRIAGE, VALID


AGENT_HEADERS = {
    "x-test-role": "agent_service",
    "x-test-auth-method": "agent_token",
}


class DailyBriefApiAuthzTests(unittest.TestCase):
    """Daily Brief 端点的 scope / human-only 边界。"""

    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        repo_patch = patch.object(
            brief_repo, "owner_redmine_root",
            lambda owner: Path(self.directory.name) / "owners" / str(owner),
        )
        repo_patch.start()
        self.addCleanup(repo_patch.stop)
        brief_repo._REPO_CACHE.clear()
        self.addCleanup(brief_repo._REPO_CACHE.clear)

        triage_patch = patch.object(
            daily_brief_api.DailyBriefService, "build_triage",
            AsyncMock(return_value=dict(TRIAGE)),
        )
        triage_patch.start()
        self.addCleanup(triage_patch.stop)

        fake_manager = SimpleNamespace(
            get_runtime_config=lambda: {},
            save_runtime=lambda data: True,
        )
        cfg_patch = patch.object(
            daily_brief_api, "get_redmine_config_for_request",
            lambda request: fake_manager,
        )
        cfg_patch.start()
        self.addCleanup(cfg_patch.stop)
        creds_patch = patch.object(
            daily_brief_api, "_has_redmine_credentials", lambda request: True,
        )
        creds_patch.start()
        self.addCleanup(creds_patch.stop)

        async def fake_analyze(entry):
            return KkAgentAnalysisResult(ok=True, result=dict(VALID))

        analyzer_patch = patch.object(
            daily_brief_api.DailyBriefService, "_build_analyzer",
            lambda self, config=None: SimpleNamespace(analyze=fake_analyze),
        )
        analyzer_patch.start()
        self.addCleanup(analyzer_patch.stop)

        app = FastAPI()

        @app.middleware("http")
        async def authenticate(request, call_next):
            owner = request.headers.get("x-test-owner", "owner-a")
            role = request.headers.get("x-test-role", "user")
            scopes = frozenset(
                part for part in request.headers.get("x-test-scopes", "").split(",")
                if part
            )
            request.state.current_user = CurrentUser(
                id=f"agent:{owner}" if role == "agent_service" else owner,
                username=owner, role=role, extra_permissions=scopes, resource_owner_id=owner,
            )
            request.state.auth_method = request.headers.get(
                "x-test-auth-method", "session"
            )
            return await call_next(request)

        app.include_router(daily_brief_api.router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def test_agent_token_without_redmine_scope_cannot_read(self):
        headers = {**AGENT_HEADERS, "x-test-scopes": "devices.read"}
        resp = self.client.get(
            "/api/redmine-agent/daily-brief/latest", headers=headers
        )
        self.assertEqual(resp.status_code, 403)
        resp = self.client.get(
            "/api/redmine-agent/daily-brief/triage", headers=headers
        )
        self.assertEqual(resp.status_code, 403)

    def test_agent_token_with_redmine_scope_can_read(self):
        headers = {**AGENT_HEADERS, "x-test-scopes": "redmine.read"}
        resp = self.client.get(
            "/api/redmine-agent/daily-brief/latest", headers=headers
        )
        self.assertEqual(resp.status_code, 200)

    def test_agent_token_cannot_trigger_run_even_with_read_scope(self):
        headers = {**AGENT_HEADERS, "x-test-scopes": "redmine.read"}
        resp = self.client.post("/api/redmine-agent/daily-brief/run", headers=headers)
        self.assertEqual(resp.status_code, 403)
        resp = self.client.post('/api/redmine-agent/daily-brief/analyze-issue', headers=headers, json={'issue_id': 647338})
        self.assertEqual(resp.status_code, 403)
        # 删除是破坏性写操作，与触发分析同级：agent token 一律 403。
        resp = self.client.delete("/api/redmine-agent/daily-brief/issue-analyses/647338", headers=headers)
        self.assertEqual(resp.status_code, 403)
        resp = self.client.put(
            "/api/redmine-agent/daily-brief/config",
            headers=headers, json={"enabled": False},
        )
        self.assertEqual(resp.status_code, 403)

    def test_delete_issue_history_not_found_returns_404(self):
        resp = self.client.delete("/api/redmine-agent/daily-brief/issue-analyses/123456")
        self.assertEqual(resp.status_code, 404)
        self.assertFalse(resp.json()["success"])

    def test_human_session_can_trigger_run(self):
        resp = self.client.post("/api/redmine-agent/daily-brief/run")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("run_id", resp.json()["data"])

    def test_analysis_events_increment_and_owner_acl(self):
        """events 端点：after_sequence 增量协议 + 跨 owner 一律 404。"""
        from features.redmine.daily_brief.analysis_events import (
            event_store_for_repository,
        )

        service = daily_brief_api.DailyBriefService("owner-a")
        run = service.repository.get_run(
            service.start_issue_analysis(652654, subject="#652654")["run_id"]
        )
        store = event_store_for_repository(service.repository)
        store.append(run.run_id, 652654, {"event_type": "analysis_started"})
        store.append(
            run.run_id, 652654,
            {"event_type": "tool_started", "tool_name": "gms_rt_redmine_journals"},
        )
        headers = {"x-test-scopes": "redmine.read"}
        first = self.client.get(
            f"/api/redmine-agent/daily-brief/runs/{run.run_id}/issues/652654/events",
            headers=headers,
        )
        self.assertEqual(first.status_code, 200)
        payload = first.json()["data"]
        self.assertEqual([event["sequence"] for event in payload["events"]], [1, 2])
        self.assertEqual(payload["next_sequence"], 2)
        self.assertFalse(payload["terminal"])
        self.assertEqual(
            set(payload["events"][0]),
            {"sequence", "event_type", "stage", "tool_name", "status",
             "summary", "duration_ms", "attempt_no", "created_at"},
        )
        self.assertEqual(payload["events"][0]["attempt_no"], 1)
        incremental = self.client.get(
            f"/api/redmine-agent/daily-brief/runs/{run.run_id}/issues/652654/events"
            "?after_sequence=2",
            headers=headers,
        )
        self.assertEqual(incremental.json()["data"]["events"], [])
        self.assertEqual(incremental.json()["data"]["next_sequence"], 2)
        # 其他 owner（以及不存在的 run）一律 404，不泄露存在性。
        for owner, run_id in (("owner-b", run.run_id), ("owner-a", "db_missing")):
            response = self.client.get(
                f"/api/redmine-agent/daily-brief/runs/{run_id}/issues/652654/events",
                headers={**headers, "x-test-owner": owner},
            )
            self.assertEqual(response.status_code, 404)

    def test_raw_session_view_uses_owned_execution_session_only(self):
        service = daily_brief_api.DailyBriefService("owner-a")
        started = service.start_issue_analysis(652654, subject="#652654")
        run_id = started["run_id"]
        service.repository.record_ai_execution(
            run_id,
            652654,
            {"session_id": "sess-owned", "status": "completed"},
        )
        raw_reader = Mock(return_value={
            "format": "raw-messages-v1",
            "session_id": "sess-owned",
            "total_messages": 1,
            "offset": 0,
            "returned": 1,
            "truncated": False,
            "next_offset": 1,
            "omitted_block_types": ["redacted_thinking", "thinking"],
            "messages": [],
        })
        headers = {"x-test-scopes": "redmine.read"}
        url = (
            f"/api/redmine-agent/daily-brief/runs/{run_id}"
            "/issues/652654/session?view=raw"
        )
        with patch.object(
            daily_brief_api, "session_raw_messages", raw_reader
        ):
            response = self.client.get(url, headers=headers)
            denied = self.client.get(
                url, headers={**headers, "x-test-owner": "owner-b"}
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"]["format"], "raw-messages-v1")
        raw_reader.assert_called_once_with(
            "sess-owned", offset=0, limit=80
        )
        self.assertEqual(denied.status_code, 404)

    def test_session_view_uses_latest_attempt_and_reports_index_outage(self):
        service = daily_brief_api.DailyBriefService("owner-a")
        started = service.start_issue_analysis(652655, subject="#652655")
        run_id = started["run_id"]
        service.repository.record_ai_execution(
            run_id, 652655, {"session_id": "sess-old", "attempt_no": 1},
        )
        service.repository.record_ai_execution(
            run_id, 652655, {"session_id": "sess-new", "attempt_no": 2},
        )
        reader = Mock(return_value={
            "format": "turns-v1", "session_id": "sess-new", "turns": [],
        })
        headers = {"x-test-scopes": "redmine.read"}
        url = (
            f"/api/redmine-agent/daily-brief/runs/{run_id}"
            "/issues/652655/session"
        )
        with patch.object(daily_brief_api, "session_transcript", reader):
            response = self.client.get(url, headers=headers)
        self.assertEqual(response.status_code, 200)
        reader.assert_called_once_with("sess-new", offset=0, limit=80)

        with patch.object(
            brief_repo.DailyBriefRepository,
            "list_ai_executions_for_run",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            unavailable = self.client.get(url, headers=headers)
        self.assertEqual(unavailable.status_code, 503)
        self.assertEqual(
            unavailable.json()["code"], "DEPENDENCY_UNAVAILABLE",
        )


class DailyBriefOwnerPolicyTests(unittest.TestCase):
    def test_admin_owner_is_rejected(self):
        with patch(
            "features.redmine.daily_brief.owner_policy.auth_service.get_enabled_user",
            return_value=SimpleNamespace(role="admin"),
        ):
            self.assertFalse(is_daily_brief_owner_eligible("gms"))

    def test_ordinary_and_unmanaged_owners_are_eligible(self):
        with patch(
            "features.redmine.daily_brief.owner_policy.auth_service.get_enabled_user",
            side_effect=[SimpleNamespace(role="user"), None],
        ):
            self.assertTrue(is_daily_brief_owner_eligible("ordinary"))
            self.assertTrue(is_daily_brief_owner_eligible("development-owner"))

    def test_starter_rejects_admin_before_writing_a_job(self):
        starter = DailyBriefService.__new__(DailyBriefService)
        starter.owner_id = "gms"
        with patch(
            "features.redmine.daily_brief.service.is_daily_brief_owner_eligible",
            return_value=False,
        ):
            result = starter.start_run("manual")
        self.assertEqual(result["code"], "ADMIN_OWNER_FORBIDDEN")

if __name__ == "__main__":
    unittest.main()
