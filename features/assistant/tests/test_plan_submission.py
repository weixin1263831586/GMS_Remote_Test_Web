"""Cancelled confirmations can retry using the original durable operation key."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from features.assistant.plan_submission import submit_pending_plan_once


@pytest.mark.asyncio
async def test_cancelled_submission_is_retryable_without_changing_operation_id():
    plan = {"operation_id": "op-original", "submit_state": "pending"}
    entered = asyncio.Event()
    submitted_ids = []

    async def submit(current):
        submitted_ids.append(current["operation_id"])
        entered.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(submit_pending_plan_once(plan, submit))
    await asyncio.wait_for(entered.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert plan["submit_state"] == "failed"

    async def retry(current):
        submitted_ids.append(current["operation_id"])
        return {"success": True}

    result, hint = await submit_pending_plan_once(plan, retry)
    assert result == {"success": True}
    assert hint == ""
    assert submitted_ids == ["op-original", "op-original"]


@pytest.mark.asyncio
async def test_legacy_plan_gets_one_operation_id_before_first_submission():
    plan = {}
    operation_ids = []

    async def submit(current):
        operation_ids.append(current.get("operation_id"))
        return {"success": len(operation_ids) > 1}

    await submit_pending_plan_once(plan, submit)
    await submit_pending_plan_once(plan, submit)
    assert operation_ids[0]
    assert operation_ids[0] == operation_ids[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["_run_pre_actions", "_start_test_with_plan"])
@pytest.mark.parametrize("cancelled", [False, True])
async def test_start_exception_clears_run_and_anchor(monkeypatch, stage, cancelled):
    from features.assistant import api, session_store, test_runs

    session = {"session_id": "s-start-error", "owner_id": "alice", "active_run": None}
    plan = {"request": {"devices": ["ABC"], "test_suite": "cts", "worker_id": "w1"}}
    request = SimpleNamespace(headers={}, cookies={}, client=None)
    failure = asyncio.CancelledError() if cancelled else RuntimeError("start failed")
    monkeypatch.setattr(test_runs, "owner_id_from_request", lambda _: "alice")
    monkeypatch.setattr(test_runs, "_latest_report_for_client", lambda _: None)
    monkeypatch.setattr(test_runs, "_run_pre_actions", AsyncMock(return_value={"success": True}))
    monkeypatch.setattr(test_runs, stage, AsyncMock(side_effect=failure))

    with pytest.raises(type(failure)):
        await test_runs._execute_plan(session, request, plan)
    assert session["active_run"] is None
    assert session["status"] == ("cancelled" if cancelled else "error")
    assert "s-start-error" not in session_store.load_anchors()
    assert plan["operation_id"]


@pytest.mark.asyncio
async def test_legacy_monitor_recovery_remains_read_only_and_cannot_clobber_new_run(monkeypatch):
    from features.assistant import api, session_registry, test_runs

    session = {
        "session_id": "s-analysis", "client_id": "alice", "owner_id": "alice",
        "active_run": {
            "plan": {"policy": {"analyze_on_failure": True, "retry_count": 2}},
            "monitor_token": "old",
        },
        "messages": [], "steps": [],
    }
    replacement = {"monitor_token": "new", "cluster_job_id": "new-job"}

    def observe_failed(_report):
        # A new run supersedes this historical reader during report analysis.
        session["active_run"] = replacement
        session["status"] = "monitoring"
        return True

    async def no_wait(_delay):
        return None

    monkeypatch.setitem(api._agent_sessions, session["session_id"], session)
    monkeypatch.setattr(test_runs, "_latest_report_for_client", lambda *_a, **_kw: {"timestamp": "r1"})
    monkeypatch.setattr(test_runs, "_report_failed", observe_failed)
    monkeypatch.setattr(test_runs.asyncio, "sleep", no_wait)
    start_test = AsyncMock()
    monkeypatch.setattr(test_runs, "_start_test_with_plan", start_test)
    clear_anchor = Mock()
    monkeypatch.setattr(session_registry, "clear_session_anchor", clear_anchor)
    await api._monitor_agent_run(session["session_id"], SimpleNamespace(), "old")
    start_test.assert_not_awaited()
    assert session["active_run"] is replacement
    assert session["status"] == "monitoring"
    clear_anchor.assert_not_called()


def test_historical_monitor_has_no_execute_retry_or_analysis_calls():
    import inspect

    from features.assistant.test_runs import _monitor_agent_run

    source = inspect.getsource(_monitor_agent_run)
    assert "_start_test_with_plan(" not in source
    assert "_run_failure_analysis_pipeline(" not in source
    assert "_run_pre_actions(" not in source


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_plan", [
    {"pre_actions": [{"type": "flash", "firmware_path": "/tmp/image.img"}]},
    {"pre_actions": [{"type": "aoa_recovery", "profile": "fixture"}]},
    {"pre_actions": [{"type": "connect_wifi", "ssid": ""}]},
    {"pre_actions": "connect_wifi"},
    {"flash": {"mode": "firmware", "firmware_share_id": "fixture"}},
    {"aoa": {"mode": "user_build_recovery"}},
    {"type": "workflow_draft"},
])
async def test_legacy_test_entrypoint_rejects_composite_or_invalid_stages(
    invalid_plan, monkeypatch,
):
    """Never silently ignore requested pre-actions and start a test."""
    from features.assistant import test_runs

    monkeypatch.setattr(
        test_runs, "_latest_report_for_client",
        Mock(side_effect=AssertionError("must not query baseline report")),
    )
    start = AsyncMock(side_effect=AssertionError("must not launch test"))
    monkeypatch.setattr(test_runs, "_start_test_with_plan", start)
    session = {"session_id": "bad-plan", "owner_id": "alice", "status": "planning"}
    plan = {
        "type": "test_execution",
        "request": {"devices": ["ABC"], "test_suite": "cts"},
        **invalid_plan,
    }
    result = await test_runs._execute_plan(session, SimpleNamespace(), plan)
    assert result["success"] is False
    assert result["error"]
    assert session["status"] == "planning"
    assert "active_run" not in session
    start.assert_not_awaited()


def test_legacy_test_entrypoint_retains_plain_test_and_wifi_compatibility():
    from features.assistant.test_runs import _legacy_plan_error

    assert _legacy_plan_error({"type": "test_execution", "pre_actions": []}) == ""
    assert _legacy_plan_error({
        "type": "test_execution",
        "pre_actions": [{"type": "connect_wifi", "ssid": "lab-wifi", "password": "secret"}],
    }) == ""
