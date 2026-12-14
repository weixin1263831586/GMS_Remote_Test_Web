"""A delayed start must not revive cancelled sessions or overwrite a new run."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from features.assistant import api, session_registry, session_store, test_runs


@pytest.fixture
def context(monkeypatch):
    session = {
        "session_id": "start-race", "client_id": "alice", "owner_id": "alice",
        "messages": [], "steps": [], "workspace_context": {}, "active_run": None,
    }
    plan = {"request": {"devices": ["ABC"], "test_suite": "cts", "worker_id": "w1"}}
    request = SimpleNamespace(headers={}, cookies={}, client=None)
    monkeypatch.setattr(test_runs, "owner_id_from_request", lambda _: "alice")
    monkeypatch.setattr(test_runs, "_latest_report_for_client", lambda _: None)
    monitor = AsyncMock()
    monkeypatch.setattr(test_runs, "_monitor_agent_run", monitor)
    monkeypatch.setattr(test_runs, "_run_pre_actions", AsyncMock(return_value={"success": True}))
    start = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(test_runs, "_start_test_with_plan", start)
    return session, plan, request, start, monitor


@pytest.mark.asyncio
@pytest.mark.parametrize("replace", [False, True])
@pytest.mark.parametrize("stage", ["_run_pre_actions", "_start_test_with_plan"])
@pytest.mark.parametrize("succeeded", [False, True])
async def test_delayed_start_cannot_mutate_replaced_or_cancelled_run(context, monkeypatch, replace, stage, succeeded):
    session, plan, request, start, monitor = context
    entered = asyncio.Event()
    release = asyncio.Event()

    async def delayed(*_args):
        entered.set()
        await release.wait()
        return {"success": succeeded}

    monkeypatch.setattr(test_runs, stage, delayed)
    task = asyncio.create_task(test_runs._execute_plan(session, request, plan))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        replacement = {"monitor_token": "new", "cluster_job_id": "new-job"} if replace else None
        session["active_run"] = replacement
        session["status"] = "monitoring" if replace else "cancelled"
        if replace:
            session_registry.save_session_anchor(session)
        else:
            session_registry.finish_run_state(session, "cancelled")
        release.set()
        result = await asyncio.wait_for(task, timeout=5)
        await asyncio.sleep(0)
        assert result["success"] is False
        assert session["active_run"] is replacement
        assert session["status"] == ("monitoring" if replace else "cancelled")
        monitor.assert_not_awaited()
        if stage == "_run_pre_actions":
            start.assert_not_awaited()
        anchors = session_store.load_anchors()
        if replace:
            assert anchors[session["session_id"]]["active_run"]["cluster_job_id"] == "new-job"
        else:
            assert session["session_id"] not in anchors
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        monitor_task = api._agent_monitor_tasks.pop(session["session_id"], None)
        if monitor_task:
            await asyncio.gather(monitor_task, return_exceptions=True)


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


@pytest.mark.asyncio
@pytest.mark.parametrize("replace", [False, True])
async def test_late_job_receipt_does_not_overwrite_run_or_workspace(monkeypatch, replace):
    from features import test_execution

    old_run = {"monitor_token": "old"}
    session = {
        "session_id": "receipt-race", "owner_id": "alice", "active_run": old_run,
        "steps": [], "workspace_context": {"cluster_job_id": "new-job"},
    }
    replacement = {"monitor_token": "new", "cluster_job_id": "new-job"} if replace else None

    async def delayed_start(*_args, **_kwargs):
        session["active_run"] = replacement
        session["status"] = "monitoring" if replace else "cancelled"
        return SimpleNamespace(body=json.dumps({
            "success": True,
            "data": {"cluster_job_id": "old-job", "attempt_id": "a1", "worker_id": "w1"},
        }).encode())

    monkeypatch.setattr(test_execution, "start_test", delayed_start)
    plan = {
        "operation_id": "op-old",
        "request": {"devices": ["ABC"], "test_suite": "cts", "worker_id": "w1"},
    }
    result = await test_runs._start_test_with_plan(session, SimpleNamespace(), plan)
    assert result["success"] is False
    assert result["data"]["cluster_job_id"] == "old-job"
    assert session["active_run"] is replacement
    assert session["workspace_context"] == {"cluster_job_id": "new-job"}
    assert session["steps"] == []
    assert session["session_id"] not in session_store.load_anchors()
