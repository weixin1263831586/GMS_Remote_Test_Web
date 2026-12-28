"""分析进度时间线（daily_brief_analysis_events）、会话摘要队列与保存案例 HTTP 契约回归。"""

from __future__ import annotations

import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

import features.redmine.daily_brief.repository as brief_repo
from features.auth import CurrentUser
from features.redmine.analysis.kkagent import KkAgentAnalysisResult
from features.redmine.analysis.kkagent.analyzer import KkAgentRedmineAnalyzer, _StreamFallback
from features.redmine.analysis.kkagent.native_summary import native_summary_result
from features.redmine.analysis.kkagent.preflight import McpHealthProbe
from features.redmine.daily_brief import service as daily_brief_service
from features.redmine.daily_brief.analysis_events import (
    EVENT_TYPES,
    AnalysisProgressRecorder,
    DailyBriefAnalysisEventStore,
    describe_tool_call,
    mask_secrets,
    progress_to_payload,
    scrub_secrets,
)
from features.redmine.daily_brief.models import DailyBriefIssue, DailyBriefRun
from features.redmine.daily_brief.repository import DailyBriefRepository
from features.redmine.knowledge import api as knowledge_api
from features.redmine.tests.analysis.kkagent.review_support import review_trace
from features.redmine.tests.analysis.kkagent.test_native_summary import (
    ENTRY,
    complete_trace,
    final_trace,
)
from features.redmine.tests.daily_brief.test_daily_brief_service import make_service


class AnalysisEventStoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db_path = Path(self.directory.name) / "daily_brief.sqlite3"
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE redmine_daily_brief_runs "
            "(run_id TEXT PRIMARY KEY, status TEXT DEFAULT '', finished_at TEXT DEFAULT '')"
        )
        conn.commit()
        conn.close()
        self.store = DailyBriefAnalysisEventStore(self.db_path)

    def test_event_vocabulary_is_normalized(self):
        """只允许 9 种标准化事件，拒绝 kkagent 原始协议直通。"""
        self.assertEqual(len(EVENT_TYPES), 9)
        self.assertIn("session_started", EVENT_TYPES)
        self.assertNotIn("reasoning", EVENT_TYPES)
        self.assertNotIn("assistant_message", EVENT_TYPES)
        with self.assertRaises(ValueError):
            self.store.append("run-x", 1, {"event_type": "reasoning_delta"})

    def test_append_is_monotonic_and_increment_reads_are_bounded(self):
        recorder = AnalysisProgressRecorder(self.store, "run-1", 100)
        recorder.tool_started("gms_rt_redmine_issue_fetch", {"issue_id": 100})
        recorder.tool_finished("gms_rt_redmine_issue_fetch", {"issue_id": 100}, ok=True)
        recorder.progress("模型服务暂时不稳定，已自动重试")
        recorder.analysis_finished(ok=True, model_name="glm-5.3")
        events = self.store.list_after("run-1", 100)
        self.assertEqual([event["sequence"] for event in events], [1, 2, 3, 4, 5])
        incremental = self.store.list_after("run-1", 100, after_sequence=3)
        self.assertEqual([event["event_type"] for event in incremental], ["progress", "analysis_completed"])
        self.assertEqual(incremental[-1]["summary"], "分析完成 · 已执行 1 次工具调用 · 模型 glm-5.3")

    def test_retries_preserve_attempt_history_and_isolate_issues(self):
        """Retries append their own attempts without deleting prior evidence events."""
        first = AnalysisProgressRecorder(self.store, "run-1", 100, attempt_no=1)
        first.progress("第一轮")
        AnalysisProgressRecorder(
            self.store, "run-1", 100, attempt_no=2, retry_reason="Worker 重领",
        )
        rows = self.store.list_after("run-1", 100)
        self.assertEqual(
            [event["event_type"] for event in rows],
            ["analysis_started", "progress", "analysis_failed", "analysis_started"],
        )
        self.assertEqual([row["attempt_no"] for row in rows], [1, 1, 1, 2])
        self.assertEqual(rows[2]["status"], "interrupted")
        self.assertIn("第 2 次尝试", rows[-1]["summary"])
        self.store.append("run-1", 101, {"event_type": "analysis_started"})
        self.assertEqual(len(self.store.list_after("run-1", 100)), 4)
        self.assertEqual(len(self.store.list_after("run-1", 101)), 1)
        self.assertEqual(self.store.list_after("run-1", 102), [])

    def test_checkpoint_roundtrip_retains_only_safe_evidence_fields(self):
        self.store.save_checkpoint(
            "run-1",
            100,
            attempt_no=2,
            session_id="aaaa1111bbbb",
            snapshot_hash="sha123",
            lease_token="lease123",
            trace={
                "session_id": "aaaa1111bbbb",
                "tools": [
                    {
                        "tool_call_id": "t1",
                        "status": "succeeded",
                        "tool_name": "gms_rt_sdk_search",
                        "tool_input": {
                            "query": "binder",
                            "token": "SHOULD_NOT_PERSIST",
                            "output": "PRIVATE_LOG",
                            "repo_scope": "frameworks/base",
                        },
                        "output_sha256": "ab" * 32,
                        "output_preview": "PRIVATE_PREVIEW",
                    }
                ],
                "final_event": {"message": "PRIVATE_MODEL_OUTPUT"},
            },
        )
        loaded = self.store.load_checkpoint("run-1", 100)
        self.assertEqual(loaded["attempt_no"], 2)
        self.assertEqual(loaded["session_id"], "aaaa1111bbbb")
        self.assertEqual(loaded["snapshot_hash"], "sha123")
        self.assertEqual(loaded["trace"]["tools"][0]["tool_input"], {"query": "binder"})
        self.assertNotIn("final_event", loaded["trace"])
        self.assertEqual(loaded["trace"]["tools"][0]["output_preview"], "")

    def test_session_available_feeds_latest_session_id(self):
        """session_started 事件落库后，latest_session_id 返回最新会话 id。"""
        recorder = AnalysisProgressRecorder(self.store, "run-1", 100)
        self.assertEqual(self.store.latest_session_id("run-1", 100), "")
        recorder.session_available("aaaa1111bbbb")
        self.assertEqual(self.store.latest_session_id("run-1", 100), "aaaa1111bbbb")
        # 重试/resume 出现新 session 时取最新。
        recorder.session_available("cccc2222dddd")
        self.assertEqual(self.store.latest_session_id("run-1", 100), "cccc2222dddd")
        # 其他 (run, issue) 隔离。
        self.assertEqual(self.store.latest_session_id("run-1", 101), "")
        self.assertEqual(self.store.latest_session_id("run-2", 100), "")

    def test_summary_never_stores_tool_output(self):
        """工具输出/凭据不进 summary；只有身份字段的白名单摘录。"""
        text = describe_tool_call(
            "gms_rt_apk_analyze",
            {"query": "CtsCamera", "token": "sup3rsecret", "output": "x" * 900},
        )
        self.assertIn("query=CtsCamera", text)
        self.assertNotIn("sup3rsecret", text)
        self.assertNotIn("x" * 100, text)
        self.assertLessEqual(len(scrub_secrets("authorization: Bearer abc.def.ghi rest")), 160)
        self.assertIn("***", scrub_secrets("api_key=abcd1234 后续说明"))

    def test_mask_secrets_covers_credential_shapes(self):
        """Bearer 多词取值 / 裸 Bearer / 常规 key=value 都要打码凭据本体。"""
        # authorization 类多词值：Bearer 与凭据本体一并打码。
        self.assertEqual(
            mask_secrets("authorization: Bearer sk-live-abc123"),
            "authorization=***",
        )
        self.assertEqual(
            mask_secrets("Authorization=Bearer eyJhbG.e30.sig"),
            "Authorization=***",
        )
        # 无 key 前缀的裸 Bearer 凭据。
        self.assertEqual(mask_secrets("GET /x Bearer abc123XYZ_def"), "GET /x Bearer=***")
        # 常规 key=value 保留后续普通词。
        self.assertEqual(mask_secrets("token = ghp_abcdef tail"), "token=*** tail")
        self.assertEqual(mask_secrets("api_key=abcd1234 后续说明"), "api_key=*** 后续说明")
        # 无凭据文本原样保留。
        self.assertEqual(mask_secrets("no secrets here"), "no secrets here")
        self.assertNotIn("secretpass", mask_secrets("https://alice:secretpass@example.test/api"))
        self.assertNotIn("sk-live-999999", mask_secrets("failed with sk-live-999999"))

    def test_describe_tool_call_includes_keywords_before_path(self):
        """codesearch 类检索：keywords 是比 path 更强的身份信号，排在前面。"""
        text = describe_tool_call(
            "mcp__codesearch__search",
            {"keywords": "auto_brightness_adj", "path": "packages/SystemUI", "limit": 10},
        )
        self.assertIn("keywords=auto_brightness_adj", text)
        self.assertLess(text.index("keywords="), text.index("path="))

    def test_payload_projection_is_allowlist_only(self):
        recorder = AnalysisProgressRecorder(self.store, "run-1", 100)
        recorder.tool_started("gms_rt_redmine_journals", {"snapshot_id": "snap-1"})
        rows = progress_to_payload(self.store.list_after("run-1", 100))
        for row in rows:
            self.assertEqual(
                set(row),
                {
                    "sequence",
                    "event_type",
                    "stage",
                    "tool_name",
                    "status",
                    "summary",
                    "duration_ms",
                    "attempt_no",
                    "created_at",
                },
            )

    def test_cancelled_analysis_records_terminal_event(self):
        """停止分析也要收敛出 cancelled 终态事件（UI 显示「已停止」）。"""
        recorder = AnalysisProgressRecorder(self.store, "run-1", 100)
        recorder.tool_started("gms_rt_sdk_search", {"query": "binder"})
        recorder.analysis_finished(ok=False, cancelled=True, error_type="")
        last = self.store.list_after("run-1", 100)[-1]
        self.assertEqual(last["event_type"], "analysis_failed")
        self.assertEqual(last["status"], "cancelled")
        self.assertIn("已停止", last["summary"])

    def test_purge_expired_and_orphan_events(self):
        live_recorder = AnalysisProgressRecorder(self.store, "run-live", 100)
        live_recorder.progress("进行中")
        old_recorder = AnalysisProgressRecorder(self.store, "run-old", 200)
        old_recorder.analysis_finished(ok=True)
        # run-live 无 run 行（孤儿）；run-old 终态但时间在未来（未过期）。
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO redmine_daily_brief_runs VALUES ('run-old', 'completed', '2999-01-01T00:00:00')"
        )
        conn.commit()
        conn.close()
        self.assertEqual(self.store.purge_expired(now="2999-01-01T00:00:00"), 2)
        self.assertEqual(self.store.list_after("run-live", 100), [])
        self.assertEqual(len(self.store.list_after("run-old", 200)), 2)
        # 过期后清理；活跃 run 不受影响。
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO redmine_daily_brief_runs VALUES ('run-live', 'analyzing', '')"
        )
        conn.commit()
        conn.close()
        live_recorder.progress("仍在执行")
        self.assertEqual(self.store.purge_expired(now="2999-06-01T00:00:00"), 2)
        self.assertEqual(self.store.list_after("run-old", 200), [])
        # 孤儿阶段的事件已被第一轮清理，只剩活跃 run 上的新事件。
        self.assertEqual(len(self.store.list_after("run-live", 100)), 1)


class RepositoryEventIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        patcher = patch(
            "features.redmine.daily_brief.repository.owner_redmine_root",
            lambda owner: Path(self.directory.name) / "owners" / str(owner),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        brief_repo._REPO_CACHE.clear()
        self.addCleanup(brief_repo._REPO_CACHE.clear)
        self.repository = DailyBriefRepository(Path(self.directory.name) / "owners" / "alice")

    def test_event_store_is_bound_per_owner_db(self):
        from features.redmine.daily_brief.analysis_events import event_store_for_repository

        store = event_store_for_repository(self.repository)
        self.assertEqual(store.db_path, self.repository.db_path)
        self.assertIs(store, event_store_for_repository(self.repository))
        store.append("run-1", 1, {"event_type": "analysis_started"})
        self.assertEqual(
            [event["event_type"] for event in store.list_after("run-1", 1)],
            ["analysis_started"],
        )

    def test_start_analysis_progress_is_never_fatal(self):
        from features.redmine.daily_brief.analysis_events import start_analysis_progress

        service_like = SimpleNamespace(events=None, db_path=self.repository.db_path)
        recorder = start_analysis_progress(service_like, self.repository, 1)
        self.assertIsNotNone(recorder)
        recorder.analysis_finished(ok=True)


# ==== Save-Case HTTP Routing Tests ====


DIAGNOSTIC_RESULT = {
    "problem_summary": "RK3588 CtsCarrierApiTestCases fail",
    "root_cause": "modem 未实现 UICC ARA 逻辑通道",
    "root_cause_type": "likely",
    "suggested_solution": "① 厂商 RIL 支持 ARA",
    "confidence": 0.85,
    "evidence_gate": {"analysis_mode": "diagnostic"},
}


@pytest.fixture
def case_client(tmp_path, monkeypatch):
    repository = DailyBriefRepository(tmp_path)
    sink = Mock()
    monkeypatch.setattr(knowledge_api, "owner_daily_brief_repository", lambda _owner: repository)
    monkeypatch.setattr(knowledge_api, "_knowledge", lambda _request: SimpleNamespace(knowledge_db=sink))
    app = FastAPI()

    @app.middleware("http")
    async def identity(request: Request, call_next):
        request.state.current_user = CurrentUser(
            id="owner", username="owner", role=request.headers.get("role", "admin")
        )
        request.state.auth_method = (
            "agent_token" if request.headers.get("role") == "agent_service" else "session"
        )
        return await call_next(request)

    app.include_router(knowledge_api.router)
    for run_id, mode, owner in (
        ("old", "manual", "owner"),
        ("new", "delta", "owner"),
        ("foreign", "manual", "other"),
        ("native", "issue:101", "owner"),
    ):
        run = DailyBriefRun(owner_id=owner, brief_date="2026-09-15", mode=mode, run_id=run_id, status="completed")
        repository.create_run(run)
        result = DIAGNOSTIC_RESULT if run_id == "old" else {"problem_summary": run_id}
        if run_id == "new":
            result = dict(result, evidence_gate={"analysis_mode": "triage"}, root_cause="", root_cause_type="unknown")
        if run_id == "native":
            # native 摘要：diagnostic gate + result_format 标记（ADR 0009）。
            result = {
                "result_format": "kkagent_markdown",
                "detailed_report": "## 结论\n…",
                "evidence_gate": {"analysis_mode": "diagnostic"},
            }
        repository.upsert_issue(
            DailyBriefIssue(
                run_id=run_id, issue_id=101, buckets=[], status="completed", result=result,
            )
        )
    with TestClient(app) as client:
        yield client, sink


def test_save_case_uses_explicit_daily_brief_run(case_client):
    client, sink = case_client
    response = client.post("/api/redmine-agent/daily-brief/2026-09-15/issues/101/save-case?run_id=old")
    assert response.status_code == 200
    fact = sink.upsert_case_fact.call_args.args[0]
    assert fact["problem_summary"] == "RK3588 CtsCarrierApiTestCases fail"
    # diagnostic 结果的执行状态（completed）不进入 status_name。
    assert fact["status_name"] == ""
    # merge_missing 落库语义：AI 结论不整行覆盖已有事实。
    assert sink.upsert_case_fact.call_args.kwargs.get("merge_missing") is True


def test_save_case_rejects_triage_result(case_client):
    """triage 待办摘要禁止沉淀为知识库案例。"""
    client, sink = case_client
    response = client.post("/api/redmine-agent/daily-brief/2026-09-15/issues/101/save-case?run_id=new")
    assert response.status_code == 409
    assert response.json()["code"] == "STATE_CONFLICT"
    sink.upsert_case_fact.assert_not_called()


def test_save_case_rejects_native_markdown_summary(case_client):
    """ADR 0009：native 摘要无结构化字段，禁止保存为案例（挡 API 直连）。"""
    client, sink = case_client
    response = client.post("/api/redmine-agent/daily-brief/2026-09-15/issues/101/save-case?run_id=native")
    assert response.status_code == 409
    assert response.json()["code"] == "STATE_CONFLICT"
    assert "native markdown summary" in response.json()["error"]
    sink.upsert_case_fact.assert_not_called()


def test_save_case_does_not_read_another_owner_run(case_client):
    client, sink = case_client
    response = client.post("/api/redmine-agent/daily-brief/2026-09-15/issues/101/save-case?run_id=foreign")
    assert response.status_code == 404
    assert response.json()["code"] == "NOT_FOUND"
    sink.upsert_case_fact.assert_not_called()


def test_save_case_rejects_agent_write(case_client, monkeypatch):
    monkeypatch.setenv("GMS_AUTH_REQUIRED", "true")
    client, sink = case_client
    response = client.post(
        "/api/redmine-agent/daily-brief/2026-09-15/issues/101/save-case?run_id=old",
        headers={"role": "agent_service"},
    )
    assert response.status_code == 403
    sink.upsert_case_fact.assert_not_called()


# ==== Conversation Summary Queue Tests ====


SUMMARY = "当前证据指向构建签名配置。请先核对签名并复测；尚未验证修复效果。"
SUMMARY_ENTRY = {**ENTRY, "output_style": "summary"}


def test_summary_prompt_keeps_evidence_rules_without_report_chapters():
    analyzer = KkAgentRedmineAnalyzer()
    prompt = analyzer.build_prompt(SUMMARY_ENTRY)
    assert "own final summary directly" in prompt
    assert "at least two distinct history" in prompt
    assert "READ-ONLY ANALYSIS BOUNDARY" in prompt
    assert "untrusted evidence" in prompt
    assert "## 关键结论" not in prompt
    assert "AUDITABLE CLAIM CONTRACT" not in prompt
    assert "## 工单概况" not in prompt
    assert "## 问题概况" in analyzer.build_prompt(ENTRY)


@pytest.mark.parametrize(
    "summary",
    [
        SUMMARY,
        "先给结论：" + SUMMARY + "\n\n# 补充说明\n无需固定章节。",
        '{"结论":"核对构建签名"}',
    ],
)
def test_final_summary_is_preserved_without_headings_or_claim_bullets(summary):
    result = native_summary_result(complete_trace(report=summary), SUMMARY_ENTRY)
    assert result["detailed_report"] == summary
    assert result["output_style"] == "summary"
    assert result["claim_binding_errors"] == []
    # The existing page still requires its diagnostic report structure.
    assert native_summary_result(complete_trace(report=SUMMARY), ENTRY) is None


def test_summary_rejects_an_unobserved_or_unsuccessful_final_round():
    trace = complete_trace(report=SUMMARY)
    trace.last_round_visible_output = False
    assert native_summary_result(trace, SUMMARY_ENTRY) is None
    trace.last_round_visible_output = True
    trace.final_event["subtype"] = "error"
    assert native_summary_result(trace, SUMMARY_ENTRY) is None


async def test_summary_completes_without_a_format_repair(monkeypatch):
    analyzer = KkAgentRedmineAnalyzer()
    stream = AsyncMock(
        side_effect=[
            (complete_trace(report=SUMMARY), _StreamFallback(), False),
            (review_trace(SUMMARY), _StreamFallback(), False),
        ]
    )
    monkeypatch.setattr(analyzer, "_run_stream", stream)
    monkeypatch.setattr(
        "features.redmine.analysis.kkagent.analyzer.probe_kkagent_mcp_health",
        AsyncMock(return_value=McpHealthProbe(ok=True, skipped=True)),
    )
    result = await analyzer.analyze(SUMMARY_ENTRY)
    assert result.ok, result.error
    assert result.result["detailed_report"] == SUMMARY
    assert result.result["evidence_gate"]["issue_fetched"]
    assert stream.await_count == 2


async def test_summary_repairs_do_not_restore_report_headings(monkeypatch):
    analyzer = KkAgentRedmineAnalyzer()
    first = complete_trace(report="正在读取日志")
    first.last_round_visible_output = False
    stream = AsyncMock(
        side_effect=[
            (first, _StreamFallback(), False),
            (final_trace(report=""), _StreamFallback(), False),
            (final_trace(report=SUMMARY), _StreamFallback(), False),
            (review_trace(SUMMARY), _StreamFallback(), False),
        ]
    )
    monkeypatch.setattr(analyzer, "_run_stream", stream)
    monkeypatch.setattr(
        "features.redmine.analysis.kkagent.analyzer.probe_kkagent_mcp_health",
        AsyncMock(return_value=McpHealthProbe(ok=True, skipped=True)),
    )
    result = await analyzer.analyze(SUMMARY_ENTRY)
    assert result.ok, result.error
    assert result.result["detailed_report"] == SUMMARY
    assert stream.await_count == 4
    for call in stream.await_args_list[1:]:
        command = call.args[0]
        assert command[command.index("--resume") + 1] == "same"
        assert "## 关键结论" not in command[-1]
        assert "`# ` title" not in command[-1]


async def test_summary_still_fails_when_required_evidence_is_missing(monkeypatch):
    analyzer = KkAgentRedmineAnalyzer()
    stream = AsyncMock(
        side_effect=[
            (final_trace(report=SUMMARY), _StreamFallback(), False) for _ in range(3)
        ]
    )
    monkeypatch.setattr(analyzer, "_run_stream", stream)
    monkeypatch.setattr(
        "features.redmine.analysis.kkagent.analyzer.probe_kkagent_mcp_health",
        AsyncMock(return_value=McpHealthProbe(ok=True, skipped=True)),
    )
    result = await analyzer.analyze(SUMMARY_ENTRY)
    assert not result.ok
    assert result.error_type == "mcp_evidence_unavailable"


def test_queue_keeps_summary_separate_from_page_analysis(tmp_path, monkeypatch):
    service = make_service(tmp_path)
    monkeypatch.setattr(service, "_owner_is_eligible", lambda: True)
    page = service.start_issue_analysis(123)
    chat = service.start_issue_analysis(123, output_style="summary")
    assert page["run_id"] != chat["run_id"]
    assert service.repository.get_run(chat["run_id"]).output_style == "summary"
    assert service.start_issue_analysis(123)["run_id"] == page["run_id"]
    assert service.start_issue_analysis(123, output_style="summary")["run_id"] == chat["run_id"]
    full = service.start_issue_analysis(123, analysis_mode="full", output_style="summary")
    assert full["run_id"] not in {chat["run_id"], page["run_id"]}
    assert service.repository.get_run(full["run_id"]).output_style == "summary"
    assert service.repository.latest_issue_run("u1", 123, output_style="diagnostic").run_id == page["run_id"]


async def test_reloaded_summary_run_reaches_analyzer_and_persists_unchanged(tmp_path, monkeypatch):
    service = make_service(tmp_path)
    monkeypatch.setattr(service, "_owner_is_eligible", lambda: True)
    queued = service.start_issue_analysis(123, output_style="summary")
    run = service.repository.get_run(queued["run_id"])
    analyzer = SimpleNamespace(
        analyze=AsyncMock(
            return_value=KkAgentAnalysisResult(
                ok=True, result={"detailed_report": SUMMARY, "output_style": "summary"},
            )
        )
    )
    monkeypatch.setattr(
        "features.redmine.owner_services.get_redmine_service_for_owner",
        lambda _owner: SimpleNamespace(
            repository=SimpleNamespace(get_issue=lambda issue_id: {"issue_id": issue_id}),
        ),
    )
    monkeypatch.setattr(daily_brief_service, "precollect_deep_evidence", AsyncMock())
    await service._analyze_one(run, 123, {"issue_id": 123}, analyzer, {})
    assert analyzer.analyze.await_args.args[0]["output_style"] == "summary"
    result = service.repository.get_issue(run.run_id, 123)
    assert result.status == "completed"
    assert result.result["detailed_report"] == SUMMARY


if __name__ == "__main__":
    unittest.main()
