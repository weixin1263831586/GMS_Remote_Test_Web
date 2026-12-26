"""An Agent stop must name its job; the implicit HTTP pick stays server-side."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from features.assistant import executor as assistant_executor
from features.assistant.executor import ActionExecutor
from features.assistant.tests.test_agent_session_safety import _bare_request
from features.assistant.tools import registry
from features.assistant.workspace import _missing_required_params
from features.auth import CurrentUser


@pytest.fixture
def human_request():
    request = _bare_request()
    request.state.current_user = CurrentUser(id="owner", username="owner", role="user")
    request.state.auth_method = "session"
    return request


@pytest.fixture
def stop_route(monkeypatch):
    """Replace the router call; record every dispatch that reaches the route."""
    calls = []
    executor = ActionExecutor()

    async def fake_call(tool, session, request, params):
        calls.append(dict(params))
        from features.assistant.response import ToolResult

        return ToolResult(success=True, tool_name=tool.name, data={"stopped": True})

    monkeypatch.setattr(executor, "_call_router_function", fake_call)
    return executor, calls


def test_agent_stop_declares_job_id_as_required():
    tool = registry.get("test_stop")
    assert tool is not None
    missing = _missing_required_params(tool, {})
    assert [item["name"] for item in missing] == ["job_id"]
    assert _missing_required_params(tool, {"job_id": "   "}) == missing
    assert _missing_required_params(tool, {"job_id": "job-1"}) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("params", [{}, {"job_id": ""}, {"job_id": "   "}, {"job_id": None}])
async def test_stop_without_target_never_reaches_the_route(
    stop_route, human_request, params,
):
    executor, calls = stop_route
    result = await executor.execute({}, human_request, "test_stop", params)
    assert result.success is False
    assert "Job ID" in result.error
    assert calls == []


@pytest.mark.asyncio
async def test_stop_with_explicit_job_id_calls_the_route(stop_route, human_request):
    executor, calls = stop_route
    result = await executor.execute(
        {}, human_request, "test_stop", {"job_id": "job-abc"},
    )
    assert result.success is True
    assert calls == [{"job_id": "job-abc"}]


@pytest.mark.asyncio
async def test_status_shortcut_stops_the_single_standalone_job(monkeypatch, human_request):
    job_id = "7f1c4c6a-job"
    monkeypatch.setattr(assistant_executor, "read_test_status", Mock(return_value={
        "running": True,
        "devices": ["RK3572"],
        "log_count": 0,
        "logs": [],
        "active_jobs": [{"id": job_id, "status": "running", "automation_run_id": ""}],
    }))
    result = await ActionExecutor().execute({}, human_request, "test_status", {})
    stop = [item for item in result.quick_actions if item and (
        item.get("action") in {"test_stop", "automation_run_cancel"})]
    assert stop == [{"label": "停止测试", "action": "test_stop", "params": {"job_id": job_id}}]
    assert job_id in result.formatted_text


@pytest.mark.asyncio
async def test_status_shortcut_cancels_the_single_ats_run(monkeypatch, human_request):
    run_id = "ats_1a2b3c4d5e6f"
    monkeypatch.setattr(assistant_executor, "read_test_status", Mock(return_value={
        "running": True,
        "devices": ["RK3572"],
        "log_count": 0,
        "logs": [],
        "active_jobs": [{
            "id": "job-ats", "status": "running", "automation_run_id": run_id,
        }],
    }))
    result = await ActionExecutor().execute({}, human_request, "test_status", {})
    stop = [item for item in result.quick_actions if item and (
        item.get("action") in {"test_stop", "automation_run_cancel"})]
    assert stop == [{
        "label": "取消 ATS 运行",
        "action": "automation_run_cancel",
        "params": {"run_id": run_id},
    }]
    assert run_id in result.formatted_text
    # The ATS route really is the cancel tool the shortcut names. The
    # facade re-export (e44fd37ab) keeps one public symbol; the HTTP guard
    # still travels with the registered api_path, not the module path.
    tool = registry.get("automation_run_cancel")
    assert tool.executor_ref == "features.automation:cancel_automation_run"
    assert tool.api_path == "/api/automation/runs/{run_id}/cancel"
    assert [item["name"] for item in _missing_required_params(tool, {})] == ["run_id"]


@pytest.mark.asyncio
async def test_status_shortcut_asks_when_several_jobs_run(monkeypatch, human_request):
    first = "ats_1a2b3c4d5e6f"
    monkeypatch.setattr(assistant_executor, "read_test_status", Mock(return_value={
        "running": True,
        "devices": ["RK3572", "RK3573"],
        "log_count": 0,
        "logs": [],
        "active_jobs": [
            {"id": "job-ats", "status": "running", "automation_run_id": first},
            {"id": "job-plain", "status": "running", "automation_run_id": ""},
        ],
    }))
    result = await ActionExecutor().execute({}, human_request, "test_status", {})
    assert not [item for item in result.quick_actions if item and (
        item.get("action") in {"test_stop", "automation_run_cancel"})]
    # Both identifiers stay visible so the user can name a target in text.
    assert first in result.formatted_text and "job-plain" in result.formatted_text


@pytest.mark.asyncio
async def test_legacy_no_job_stop_route_contract_is_untouched(monkeypatch):
    """The HTTP route keeps selecting the single running job when job_id is omitted."""
    from features.test_execution import execution_api

    cluster = SimpleNamespace()
    monkeypatch.setattr(
        "foundation.ports.cluster.active_jobs", lambda _cluster, _owner: [{"id": "job-only"}],
    )
    cancel = Mock(return_value="cancelled")
    monkeypatch.setattr("foundation.ports.cluster.get_cluster_service", lambda: cluster)
    monkeypatch.setattr("foundation.ports.cluster.cancel_durable_job", cancel)

    request = _bare_request()
    request.state.current_user = CurrentUser(id="owner", username="owner", role="user")
    request.state.auth_method = "session"
    monkeypatch.setattr(
        execution_api.runtime, "generate_help_or_continue", lambda *_args: None,
    )
    response = await execution_api.stop_test(request, help=False, job_id=None)
    assert response == "cancelled"
    cancel.assert_called_once_with("job-only", request)
    # The Agent tool still points at the same route function; only the Agent
    # layer requires an explicit target.
    from features.test_execution.api import stop_test as public_stop_test

    assert public_stop_test is execution_api.stop_test
    assert registry.get("test_stop").executor_ref == (
        "features.test_execution.api:stop_test"
    )


def _chat_request():
    request = _bare_request()
    request.state.current_user = CurrentUser(id="owner-stop", username="owner", role="user")
    request.state.auth_method = "session"
    return request


def _seed_chat_session(api, request, pending_plan=None) -> dict:
    from features.assistant.tests.test_agent_session_safety import _seed_confirm_session

    session = _seed_confirm_session(api, pending_plan or {}, request)
    session["pending_plan"] = pending_plan
    session["status"] = "planning" if pending_plan else "idle"
    return session


@pytest.mark.asyncio
@pytest.mark.parametrize("message,pending", [
    ("停止测试", None),
    ("确认执行", {"type": "generic_action",
                 "intent": {"tool_name": "test_stop", "params": {}, "category": "test"}}),
])
async def test_stop_turn_without_target_asks_and_dispatches_nothing(
    monkeypatch, message, pending,
):
    """Intent and confirmed-plan turns must ask for the target, never stop blind."""
    import asyncio

    from features.assistant import api

    dispatched = []

    async def fake_execute(_session, _request, tool_name, params):
        dispatched.append((tool_name, params))
        raise AssertionError("a stop without a job id must not dispatch")

    saved = dict(api._agent_sessions)
    try:
        request = _chat_request()
        session = _seed_chat_session(api, request, pending)
        monkeypatch.setattr(api.executor, "execute", fake_execute)
        await asyncio.wait_for(
            api.agent_chat(
                request, api.AgentChatRequest(session_id=session["session_id"], message=message),
            ),
            timeout=30,
        )
        assert dispatched == []
        assert "Job ID" in session["messages"][-1]["content"]
    finally:
        api._agent_sessions.clear()
        api._agent_sessions.update(saved)
