"""Cancelled confirmations can retry with the original key, and late monitors cannot clobber current ATS state."""

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from features.assistant import session_registry, session_store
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
async def test_submission_error_preserves_operation_id_and_reconfirmation():
    plan = {"operation_id": "op-persistent", "submit_state": "pending"}

    async def broken(_plan):
        raise RuntimeError("ATS submission unavailable")

    with pytest.raises(RuntimeError):
        await submit_pending_plan_once(plan, broken)
    assert plan["operation_id"] == "op-persistent"
    assert plan["submit_state"] == "failed"


@pytest.mark.asyncio
async def test_legacy_monitor_recovery_remains_read_only_and_cannot_clobber_new_run(monkeypatch):
    from features.assistant import api, test_runs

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
    assert not hasattr(test_runs, "_start_test_with_plan")
    clear_anchor = Mock()
    monkeypatch.setattr(session_registry, "clear_session_anchor", clear_anchor)
    await api._monitor_agent_run(session["session_id"], SimpleNamespace(), "old")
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


@pytest.mark.parametrize("invalid_plan", [
    {"pre_actions": [{"type": "flash", "firmware_path": "/tmp/image.img"}]},
    {"pre_actions": [{"type": "aoa_recovery", "profile": "fixture"}]},
    {"pre_actions": [{"type": "connect_wifi", "ssid": ""}]},
    {"pre_actions": "connect_wifi"},
    {"flash": {"mode": "firmware", "firmware_share_id": "fixture"}},
    {"aoa": {"mode": "user_build_recovery"}},
    {"type": "workflow_draft"},
])
def test_plain_agent_test_cannot_bypass_ats_workflow_validation(invalid_plan):
    from features.assistant.plan_submission import validate_plain_test_plan

    plan = {
        "type": "test_execution",
        "request": {"devices": ["ABC"], "test_suite": "cts"},
        **invalid_plan,
    }
    assert validate_plain_test_plan(plan)


def test_plain_agent_plan_accepts_single_wifi_stage_for_ats_conversion():
    from features.assistant.plan_submission import validate_plain_test_plan

    assert validate_plain_test_plan({"type": "test_execution", "pre_actions": []}) == ""
    assert validate_plain_test_plan({
        "type": "test_execution",
        "pre_actions": [{"type": "connect_wifi", "ssid": "lab-wifi", "password": "secret"}],
    }) == ""


def test_omitted_monitor_token_cannot_finish_a_tokened_run():
    session = {
        "session_id": "omit-finish", "owner_id": "alice", "status": "monitoring",
        "active_run": {"monitor_token": "live", "cluster_job_id": "job"},
        "messages": [], "steps": [],
    }
    session_registry.save_session_anchor(session)
    try:
        session_registry.finish_run_state(session, "cancelled")
        assert session["active_run"]["cluster_job_id"] == "job"
        assert session["status"] == "monitoring"
        anchors = session_store.load_anchors()
        assert anchors[session["session_id"]]["active_run"]["cluster_job_id"] == "job"
        session_registry.finish_run_state(session, "cancelled", monitor_token="live")
        assert session["active_run"] is None
        assert session["status"] == "cancelled"
        assert session["session_id"] not in session_store.load_anchors()
    finally:
        session_store.drop_anchor(session["session_id"], owner_id="alice")


def test_stale_monitor_token_cannot_finish_the_replacement_run():
    session = {
        "session_id": "stale-finish", "owner_id": "alice", "status": "monitoring",
        "active_run": {"monitor_token": "new", "cluster_job_id": "new-job"},
        "messages": [], "steps": [],
    }
    session_registry.save_session_anchor(session)
    try:
        session_registry.finish_run_state(session, "idle", monitor_token="old")
        assert session["active_run"]["cluster_job_id"] == "new-job"
        assert session["status"] == "monitoring"
        anchors = session_store.load_anchors()
        assert anchors[session["session_id"]]["active_run"]["cluster_job_id"] == "new-job"
        session_registry.finish_run_state(session, "done", monitor_token="new")
        assert session["active_run"] is None
        assert session["status"] == "done"
        assert session["session_id"] not in session_store.load_anchors()
    finally:
        session_store.drop_anchor(session["session_id"], owner_id="alice")


def test_historical_module_exposes_monitoring_only():
    from features.assistant import test_runs

    assert callable(test_runs._monitor_agent_run)
    for legacy in (
        "_execute_plan", "_start_test_with_plan", "_run_pre_actions",
        "execute_plan_start", "superseded_plan_result",
    ):
        assert not hasattr(test_runs, legacy), legacy
