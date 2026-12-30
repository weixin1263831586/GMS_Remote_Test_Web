"""New Agent test confirmations must reuse ATS instead of the historical runner."""

from unittest.mock import AsyncMock

import pytest

from features.assistant import api
from features.assistant import plain_test_submission as submission


def test_plain_plan_uses_ats_with_durable_retry_policy():
    plan = {
        "type": "test_execution", "operation_id": "one",
        "request": {
            "devices": ["w1:ABC"], "worker_id": "w1",
            "test_type": "CTS", "test_suite": "/opt/cts",
            "test_module": "CtsWifiTestCases",
        },
        "policy": {"retry_count": 2},
    }
    body = submission.automation_body_for_plain_test(plan)
    assert body["source_key"] == "agent-op:one"
    assert body["devices"] == ["w1:ABC"]
    assert body["test_plan"]["flash"] == {"mode": "skip"}
    assert body["test_plan"]["retry_policy"] == {"max_retries": 2}
    assert body["test_plan"]["test_module"] == "CtsWifiTestCases"


def test_wifi_credentials_are_not_persisted_in_ats_run(monkeypatch):
    monkeypatch.setattr(
        submission.config_manager, "get_wifi_defaults",
        lambda *, strict_ssid: {"ssid": strict_ssid, "password": "configured-secret"},
    )
    plan = {
        "type": "test_execution", "request": {
            "devices": ["ABC"], "test_type": "CTS", "test_suite": "/opt/cts",
        },
        "pre_actions": [{"type": "connect_wifi", "ssid": "lab", "password": "configured-secret"}],
    }
    body = submission.automation_body_for_plain_test(plan)
    assert body["test_plan"]["wifi"] == {"ssid": "lab"}
    assert "configured-secret" not in repr(body)
    plan["pre_actions"][0]["password"] = "different-secret"
    with pytest.raises(ValueError, match="凭据"):
        submission.automation_body_for_plain_test(plan)


@pytest.mark.asyncio
async def test_plain_plan_submits_through_shared_workflow_executor(monkeypatch):
    launch = AsyncMock(return_value={"success": True, "automation_run_id": "r1"})
    monkeypatch.setattr("features.assistant.workflow_execution.execute_workflow_plan", launch)
    plan = {
        "type": "test_execution", "request": {
            "devices": ["ABC"], "test_type": "CTS", "test_suite": "/opt/cts",
        },
    }
    result = await submission.execute_plain_test_plan({}, object(), plan)
    assert result["automation_run_id"] == "r1"
    draft = launch.await_args.args[2]
    assert draft["type"] == "plain_test"
    assert draft["_automation_body"]["test_plan"]["flash"]["mode"] == "skip"


def test_new_agent_confirmation_not_wired_to_historical_execute_plan():
    import inspect

    source = inspect.getsource(api._run_agent_chat)
    assert "lambda _plan: _execute_plain_test_plan(session, request, _plan)" in source
    assert not hasattr(api, "_execute_plan")  # Legacy executor is not exported by HTTP API.


@pytest.mark.asyncio
async def test_ats_monitor_waits_for_retry_child_and_reports_child_result(monkeypatch):
    import asyncio
    import json
    from types import SimpleNamespace

    from features.assistant import session_registry
    from features.assistant import workflow_execution as workflow

    session = {
        "session_id": "plain-retry-monitor", "owner_id": "alice",
        "status": "monitoring", "messages": [], "steps": [],
        "workspace_context": {},
        "active_run": {"automation_run_id": "parent", "monitor_token": "token"},
    }
    session_registry._agent_sessions[session["session_id"]] = session
    parent_count = 0
    successors = []

    class FakeATS:
        def get_run(self, run_id):
            nonlocal parent_count
            if run_id == "parent":
                parent_count += 1
                return {
                    "id": "parent", "status": "completed", "retry_limit": "1",
                    "followup_state": "" if parent_count == 1 else "retried",
                    "test_summary_json": json.dumps({"outcome": "failed"}),
                }
            assert run_id == "child"
            return {
                "id": "child", "status": "completed", "retry_limit": "1",
                "followup_state": "done",
                "test_summary_json": json.dumps({"outcome": "passed"}),
                "report_timestamp": "report-child",
            }

        def get_retry_successor(self, parent_run_id):
            successors.append(parent_run_id)
            return {"id": "child", "retry_of_run_id": "parent", "retry_index": "1"}

    original_sleep = asyncio.sleep

    async def no_delay(_seconds):
        await original_sleep(0)

    monkeypatch.setattr(workflow, "_save_session_anchor", lambda _session: None)
    monkeypatch.setattr(session_registry, "clear_session_anchor", lambda _session: None)
    monkeypatch.setattr(asyncio, "sleep", no_delay)
    monkeypatch.setattr("features.automation.get_automation_service", lambda: FakeATS())
    try:
        await asyncio.wait_for(
            workflow.monitor_workflow_run(
                session["session_id"], SimpleNamespace(), "token",
            ), timeout=3,
        )
        assert parent_count == 2
        assert successors == ["parent"]
        assert session["status"] == "done"
        assert session["active_run"] is None
        assert session["workspace_context"]["report_timestamp"] == "report-child"
        assert all(step.get("status") != "running" for step in session["steps"])
        assert any("child" in message["content"] for message in session["messages"])
    finally:
        session_registry._agent_sessions.pop(session["session_id"], None)


@pytest.mark.asyncio
async def test_ats_completed_run_with_failed_report_is_not_marked_success(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from features.assistant import session_registry
    from features.assistant import workflow_execution as workflow

    session = {
        "session_id": "plain-failed-report", "owner_id": "alice",
        "status": "monitoring", "messages": [], "steps": [],
        "workspace_context": {},
        "active_run": {"automation_run_id": "r-failed", "monitor_token": "token"},
    }

    class FailedReportATS:
        def get_run(self, run_id):
            assert run_id == "r-failed"
            return {"id": run_id, "status": "completed",
                    "test_summary_json": '{"outcome":"failed"}'}

    session_registry._agent_sessions[session["session_id"]] = session
    monkeypatch.setattr(workflow, "_save_session_anchor", lambda _session: None)
    monkeypatch.setattr(session_registry, "clear_session_anchor", lambda _session: None)
    monkeypatch.setattr("features.automation.get_automation_service", lambda: FailedReportATS())
    try:
        await asyncio.wait_for(
            workflow.monitor_workflow_run(session["session_id"], SimpleNamespace(), "token"),
            timeout=3,
        )
        assert session["status"] == "error"
        assert "测试报告结果为失败" in session["messages"][-1]["content"]
    finally:
        session_registry._agent_sessions.pop(session["session_id"], None)


@pytest.mark.asyncio
async def test_ats_completed_run_with_incomplete_report_warns_instead_of_false_green(monkeypatch):
    import asyncio
    import json
    from types import SimpleNamespace

    from features.assistant import session_registry
    from features.assistant import workflow_execution as workflow

    session = {
        "session_id": "plain-incomplete-report", "owner_id": "alice",
        "status": "monitoring", "messages": [], "steps": [],
        "workspace_context": {},
        "active_run": {"automation_run_id": "r-incomplete", "monitor_token": "token"},
    }

    class IncompleteReportATS:
        def get_run(self, run_id):
            assert run_id == "r-incomplete"
            return {
                "id": run_id,
                "status": "completed",
                "report_timestamp": "2026.12.30_15.11.25.645_5021",
                "test_summary_json": json.dumps({
                    "total": 0,
                    "passed": 0,
                    "failed": 0,
                    "modules_done": 0,
                    "modules_total": 1,
                    "outcome": "incomplete",
                    "counts_complete": False,
                    "module_error": "GtsBetocqAqtTests: service account auth failed",
                }),
            }

    session_registry._agent_sessions[session["session_id"]] = session
    monkeypatch.setattr(workflow, "_save_session_anchor", lambda _session: None)
    monkeypatch.setattr(session_registry, "clear_session_anchor", lambda _session: None)
    monkeypatch.setattr("features.automation.get_automation_service", lambda: IncompleteReportATS())
    try:
        await asyncio.wait_for(
            workflow.monitor_workflow_run(session["session_id"], SimpleNamespace(), "token"),
            timeout=3,
        )
        assert session["status"] == "warning"
        assert session["steps"][-1]["status"] == "warning"
        assert "0/1" in session["steps"][-1]["detail"]
        content = session["messages"][-1]["content"]
        assert "测试结果不完整" in content
        assert "0/1" in content
        assert "GtsBetocqAqtTests: service account auth failed" in content
        assert session["messages"][-1]["data"]["outcome"] == "incomplete"
    finally:
        session_registry._agent_sessions.pop(session["session_id"], None)


@pytest.mark.asyncio
async def test_lost_ats_create_receipt_reattaches_original_owner_run(monkeypatch):
    import sqlite3

    from starlette.requests import Request

    from features.assistant import session_registry
    from features.assistant import workflow_execution as workflow

    session = {
        "session_id": "reattach-ats", "owner_id": "alice",
        "messages": [], "steps": [], "workspace_context": {}, "active_run": None,
    }
    # execute_workflow_plan 统一经 AgentRequestShim 包装请求，夹具需要
    # 真实 Request 携带 headers/client。
    request = Request({
        "type": "http", "app": None, "headers": [], "method": "POST",
        "scheme": "http", "path": "/api/agent/chat", "query_string": b"",
        "server": ("controller", 80), "client": ("192.0.2.77", 51000),
    })
    observed = []

    class FakeATS:
        def create_run(self, body, *, created_by="", principal=None, elevated=False):
            observed.append((body["source_key"], created_by))
            raise sqlite3.IntegrityError("UNIQUE constraint failed: source_key")

        def get_owned_run_by_source_key(self, source_key, *, owner_id):
            observed.append((source_key, owner_id))
            return {"id": "already-created", "status": "queued"}

    monitor = AsyncMock(return_value=None)
    monkeypatch.setattr("features.automation.get_automation_service", lambda: FakeATS())
    monkeypatch.setattr("features.auth.get_authenticated_user", lambda _req: None)
    monkeypatch.setattr("features.auth.is_elevated", lambda _req: False)
    monkeypatch.setattr(workflow, "_save_session_anchor", lambda _session: None)
    monkeypatch.setattr(workflow, "monitor_workflow_run", monitor)
    try:
        result = await workflow.execute_workflow_plan(
            session, request,
            {"type": "plain_test", "operation_id": "op-1",
             "_automation_body": {
                 "source_type": "assistant_chat",
                 "source_key": "agent-op:op-1",
                 "devices": ["ABC"],
                 "test_plan": {"flash": {"mode": "skip"}, "test_type": "CTS"},
             }},
        )
        assert result["success"] is True
        assert result["automation_run_id"] == "already-created"
        assert observed == [("agent-op:op-1", "alice"), ("agent-op:op-1", "alice")]
        assert session["active_run"]["automation_run_id"] == "already-created"
    finally:
        task = session_registry._agent_monitor_tasks.pop(session["session_id"], None)
        if task:
            await task


def test_source_key_recovery_requires_same_owner_and_agent_source():
    from types import SimpleNamespace

    from features.automation.service import AutomationService

    service = AutomationService.__new__(AutomationService)
    record = {
        "id": "run-existing", "created_by": "alice",
        "source_type": "assistant_chat",
    }
    service.store = SimpleNamespace(get_run_by_source_key=lambda _key: record)
    assert service.get_owned_run_by_source_key("agent-op:op-1", owner_id="alice") == record
    assert service.get_owned_run_by_source_key("agent-op:op-1", owner_id="bob") is None
    record["source_type"] = "manual"
    assert service.get_owned_run_by_source_key("agent-op:op-1", owner_id="alice") is None


@pytest.mark.asyncio
async def test_generic_agent_test_start_cannot_bypass_ats(monkeypatch):
    """Explicit tool actions must not dispatch direct test-start routes."""
    from types import SimpleNamespace

    from features.assistant import executor as executor_module

    monkeypatch.setattr(
        executor_module, "require_authenticated_user",
        lambda _request: SimpleNamespace(role="admin"),
    )
    action = executor_module.ActionExecutor()
    direct = AsyncMock(side_effect=AssertionError("direct test start is forbidden"))
    monkeypatch.setattr(action, "_call_router_function", direct)

    result = await action.execute(
        {}, object(), "test_start",
        {"devices": ["ABC"], "test_suite": "/opt/cts"},
    )
    assert result.success is False
    assert "自动工坊" in result.error
    direct.assert_not_called()


def test_new_plain_test_adapter_has_no_legacy_runner_dependency():
    import inspect

    source = inspect.getsource(submission)
    assert "features.assistant.test_runs" not in source
