"""Agent 会话安全回归：

- 报告 owner 过滤走请求主体的 resource_owner_id（ADR 0010），agent 主体
  映射回注册账号，而不是会话里的 client_id 回退；
- running/monitoring 会话超过最长存活时间纳入清扫并取消监控任务；
- 测试计划回显中的 pre_actions[].password 不出明文，服务端保留执行。
"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from features.auth import CurrentUser
from foundation.timestamps import utc_now
from tests.support.cluster_doubles import service_double


def _agent_request(resource_owner_id: str = "user-42"):
    principal = CurrentUser(
        id="agent:t1",
        username="agent",
        role="agent_service",
        resource_owner_id=resource_owner_id,
    )
    return SimpleNamespace(
        state=SimpleNamespace(current_user=principal),
        headers={},
        cookies={},
        client=SimpleNamespace(host="127.0.0.1", port=80),
        method="POST",
        url=None,
        query_params={},
    )


def test_execute_plan_resolves_report_owner_from_request_principal():
    from features.assistant import api, failure_analysis, test_runs

    session = {
        "session_id": "s1",
        "client_id": "probe@192.0.2.7",
        "status": "idle",
        "messages": [],
        "steps": [],
        "pending_plan": None,
        "active_run": None,
    }
    plan = {"request": {"devices": ["ABC"], "test_suite": "cts", "worker_id": "w1"}}
    request = _agent_request("user-42")

    async def scenario():
        with patch.object(
            failure_analysis.test_report_db,
            "get_reports",
            return_value=[{"timestamp": "T1"}],
        ) as get_reports, patch.object(
            test_runs, "_run_pre_actions", new=AsyncMock(return_value={"success": True})
        ), patch.object(
            test_runs,
            "_start_test_with_plan",
            new=AsyncMock(return_value={"success": True}),
        ), patch.object(
            test_runs, "_monitor_agent_run", new=AsyncMock()
        ):
            await test_runs._execute_plan(session, request, plan)
        return get_reports

    get_reports = asyncio.run(scenario())
    assert get_reports.call_args.kwargs.get("owner_id") == "user-42"
    assert get_reports.call_args.kwargs.get("limit") == 20


def test_analyze_saved_report_uses_request_owner():
    from features.assistant import failure_analysis

    session = {"messages": [], "steps": []}
    request = _agent_request("owner-7")

    with patch.object(
        failure_analysis.test_report_db, "get_report_by_timestamp", return_value=None
    ) as get_by_ts:
        asyncio.run(failure_analysis._analyze_saved_report(session, "T9", request))

    assert get_by_ts.call_args.kwargs.get("owner_id") == "owner-7"


def test_cleanup_sweeps_over_lifetime_monitoring_sessions():
    from features.assistant import api
    from features.assistant.session_registry import (
        AGENT_SESSION_MAX_LIFETIME_SECONDS,
        AGENT_SESSION_TTL_SECONDS,
    )

    now = utc_now()
    fresh_running = {
        "session_id": "fresh",
        "client_id": "c1",
        "status": "monitoring",
        "created_at": now.isoformat(),
        "updated_at": now.isoformat(),
    }
    zombie_running = {
        "session_id": "zombie",
        "client_id": "c2",
        "status": "running",
        "created_at": (
            now - timedelta(seconds=AGENT_SESSION_MAX_LIFETIME_SECONDS + 3600)
        ).isoformat(),
        "updated_at": (
            now - timedelta(seconds=AGENT_SESSION_MAX_LIFETIME_SECONDS + 3600)
        ).isoformat(),
    }
    stale_idle = {
        "session_id": "idle-old",
        "client_id": "c3",
        "status": "idle",
        "created_at": (
            now - timedelta(seconds=AGENT_SESSION_TTL_SECONDS + 3600)
        ).isoformat(),
        "updated_at": (
            now - timedelta(seconds=AGENT_SESSION_TTL_SECONDS + 3600)
        ).isoformat(),
    }

    saved_sessions = dict(api._agent_sessions)
    saved_tasks = dict(api._agent_monitor_tasks)
    api._agent_sessions.clear()
    api._agent_monitor_tasks.clear()
    api._agent_sessions.update(
        {s["session_id"]: s for s in (fresh_running, zombie_running, stale_idle)}
    )

    async def scenario():
        async def zombie_loop():
            await asyncio.sleep(600)

        task = asyncio.create_task(zombie_loop())
        api._agent_monitor_tasks["zombie"] = task
        await api._cleanup_sessions()
        await asyncio.sleep(0)
        return task

    try:
        task = asyncio.run(scenario())
        assert set(api._agent_sessions) == {"fresh"}
        assert "zombie" not in api._agent_monitor_tasks
        assert task.done()
    finally:
        api._agent_sessions.clear()
        api._agent_sessions.update(saved_sessions)
        api._agent_monitor_tasks.clear()
        api._agent_monitor_tasks.update(saved_tasks)


def test_stale_monitor_cancellation_does_not_clobber_new_run():
    """旧监控任务的取消回调晚于新一轮注册时，不得清空新任务的共享状态。

    回归：同一会话连续提交新测试计划时，
    ``_execute_plan`` 取消旧监控任务；若旧任务的 CancelledError 清理
    无条件改写会话状态，会把新一轮的 active_run / 恢复锚点清掉。
    """
    from features.assistant import api, session_registry, test_runs

    plan = {"request": {"devices": ["ABC"], "test_suite": "cts"}}
    session = {
        "session_id": "s-race",
        "client_id": "c@192.0.2.9",
        "owner_id": "owner-1",
        "status": "monitoring",
        "messages": [],
        "steps": [],
        "pending_plan": None,
        "active_run": {
            "plan": plan,
            "cluster_job_id": "job-old",
            "attempt_id": "a1",
            "worker_id": "w1",
            "monitor_token": "gen-old",
        },
        "created_at": "2026-01-01T00:00:00",
        "updated_at": "2026-01-01T00:00:00",
    }
    saved_sessions = dict(api._agent_sessions)
    saved_tasks = dict(api._agent_monitor_tasks)
    api._agent_sessions["s-race"] = session

    async def scenario():
        old_polling = asyncio.Event()
        loop = asyncio.get_running_loop()

        class _FakeRepository:
            def get_job(self, job_id):
                loop.call_soon_threadsafe(old_polling.set)
                return {"cluster_job_id": job_id, "status": "running"}

        service = service_double(repository=_FakeRepository())

        request = _agent_request("owner-1")
        shim = api.AgentRequestShim(request)

        async def replacement_monitor(*_args):
            await asyncio.Event().wait()

        with patch(
            "features.cluster.get_cluster_service", return_value=service
        ):
            old_task = session_registry.start_monitor_task(
                "s-race", api._monitor_agent_run("s-race", shim, "gen-old"),
            )
            await asyncio.wait_for(old_polling.wait(), timeout=2)

            with patch.object(
                test_runs, "_latest_report_for_client", return_value=None
            ), patch.object(
                test_runs, "_run_pre_actions", new=AsyncMock(return_value={"success": True})
            ), patch.object(
                test_runs, "_start_test_with_plan",
                new=AsyncMock(return_value={"success": True}),
            ), patch.object(
                test_runs, "_monitor_agent_run", new=AsyncMock(side_effect=replacement_monitor)
            ), patch.object(
                session_registry.session_store, "save_anchor"
            ) as save_anchor, patch.object(
                session_registry.session_store, "drop_anchor"
            ) as drop_anchor:
                await test_runs._execute_plan(session, request, dict(plan))
                new_token = session["active_run"]["monitor_token"]
                assert new_token != "gen-old"
                # 让旧任务的取消回调真正执行（晚于新任务注册的竞争顺序）。
                try:
                    await asyncio.wait_for(old_task, timeout=2)
                except asyncio.CancelledError:
                    pass
                assert old_task.cancelled()
                current = api._agent_monitor_tasks.get("s-race")
                assert current is not None and current is not old_task and not current.done()
                return new_token, save_anchor, drop_anchor

    try:
        new_token, save_anchor, drop_anchor = asyncio.run(scenario())
        # 新一轮监控状态未被旧任务取消清理覆盖。
        assert session["status"] == "monitoring", session["status"]
        assert session["active_run"]["monitor_token"] == new_token
        # 旧任务过期清理不得删除新一轮恢复锚点。
        drop_anchor.assert_not_called()
        # 新一轮 active_run 注册时锚点照常刷新。
        save_anchor.assert_called()
        # 任务表里登记的是新一轮任务，旧任务退出时不得误删。
        assert "s-race" not in api._agent_monitor_tasks  # loop shutdown reclaimed the replacement
    finally:
        task = api._agent_monitor_tasks.pop("s-race", None)
        if task and not task.done():
            task.cancel()
        api._agent_sessions.clear()
        api._agent_sessions.update(saved_sessions)
        api._agent_monitor_tasks.clear()
        api._agent_monitor_tasks.update(saved_tasks)


def test_plan_echo_hides_pre_actions_password_but_keeps_it_server_side():
    from features.assistant import api

    session = {
        "session_id": "s2",
        "client_id": "c@192.0.2.8",
        "status": "planning",
        "messages": [],
        "steps": [],
        "pending_plan": None,
        "active_run": None,
    }
    plan = {
        "type": "test_execution",
        "steps": [],
        "request": {"devices": ["ABC"], "test_suite": "cts"},
        "pre_actions": [
            {"type": "connect_wifi", "ssid": "lab", "password": "wifi-secret-pw"}
        ],
    }
    session["pending_plan"] = plan
    api._append_message(
        session,
        "assistant",
        "计划已生成",
        kind="plan",
        data={"plan": json.loads(json.dumps(plan))},
    )

    payload = json.dumps(api._session_payload(session), ensure_ascii=False)
    assert "wifi-secret-pw" not in payload
    masked = [
        action
        for action in (
            json.loads(payload).get("pending_plan", {}).get("pre_actions", [])
        )
    ]
    assert masked and masked[0]["password"] != "wifi-secret-pw"
    # 服务端保留明文用于执行（_run_pre_actions 读取）。
    assert session["pending_plan"]["pre_actions"][0]["password"] == "wifi-secret-pw"


def test_monitor_run_is_current_requires_active_run_and_token_match():
    """旧监控任务必须先确认 active_run 仍存在且 token 匹配。

    active_run 已被终态清理（None）时，None token 不得与"空运行"意外
    匹配成当前轮；恢复会话的锚点 active_run 没有 token 字段，与恢复
    监控的 None token 保持匹配；token 不一致立即判过期。
    """
    from features.assistant.session_registry import monitor_run_is_current

    assert monitor_run_is_current({}, None) is False
    assert monitor_run_is_current({"active_run": None}, None) is False
    restored = {"active_run": {"cluster_job_id": "job-1"}}
    assert monitor_run_is_current(restored, None) is True
    live = {"active_run": {"monitor_token": "tok-a"}}
    assert monitor_run_is_current(live, "tok-a") is True
    assert monitor_run_is_current(live, "tok-b") is False
    assert monitor_run_is_current(live, None) is False


def _bare_request():
    from starlette.requests import Request

    return Request({
        "type": "http", "app": None, "headers": [], "method": "POST",
        "scheme": "http", "path": "/api/agent/chat", "query_string": b"",
        "server": ("controller", 80), "client": ("192.0.2.77", 51000),
    })


def _seed_confirm_session(api, plan: dict, request=None) -> dict:
    from features.assistant import session_registry

    request = request if request is not None else _bare_request()
    client_id = api.get_client_id_from_request(request)
    session = {
        "session_id": "s-confirm",
        "client_id": client_id,
        "owner_id": api.owner_id_from_request(request),
        "status": "planning",
        "messages": [],
        "steps": [],
        "pending_plan": plan,
        "active_run": None,
        # 缺 updated_at 会被 agent_chat 首次触发的过期清扫当作 0 时间戳
        # 删除，导致请求落入新会话的意图解析路径。
        "created_at": session_registry._now_iso(),
        "updated_at": session_registry._now_iso(),
    }
    api._agent_sessions["s-confirm"] = session
    return session


def test_duplicate_plan_confirmation_submits_only_once(monkeypatch):
    """确认执行状态机：同一计划重复确认只提交一次。"""
    import asyncio

    from features.assistant import api

    saved_sessions = dict(api._agent_sessions)
    try:
        plan = {
            "type": "test_execution",
            "operation_id": "op-confirm-1",
            "submit_state": "pending",
            "request": {"devices": ["ABC"], "test_suite": "cts"},
            "pre_actions": [],
            "policy": {},
        }
        session = _seed_confirm_session(api, plan)
        calls: list[str] = []

        async def fake_execute(_sess, request, submitted):
            calls.append(submitted["operation_id"])
            return {"success": True}

        monkeypatch.setattr(api, "_execute_plain_test_plan", fake_execute)
        request = _bare_request()
        body = api.AgentChatRequest(session_id="s-confirm", message="确认执行")

        asyncio.run(api.agent_chat(request, body))
        assert calls == ["op-confirm-1"]
        assert plan["submit_state"] == "submitted"
        assert session["pending_plan"] is plan

        # 浏览器超时重发/双击：submitted 终态吸收重复确认，不再提交。
        asyncio.run(api.agent_chat(request, body))
        assert calls == ["op-confirm-1"]
        assert plan["submit_state"] == "submitted"
        assert "请勿重复确认" in session["messages"][-1]["content"]
    finally:
        api._agent_sessions.clear()
        api._agent_sessions.update(saved_sessions)


def test_failed_plan_confirmation_keeps_plan_reconfirmable(monkeypatch):
    """提交失败 → failed 状态保留计划，修正后允许重新确认。"""
    import asyncio

    from features.assistant import api

    saved_sessions = dict(api._agent_sessions)
    try:
        plan = {
            "type": "test_execution",
            "operation_id": "op-confirm-2",
            "submit_state": "pending",
            "request": {"devices": ["ABC"], "test_suite": "cts"},
            "pre_actions": [],
            "policy": {},
        }
        _seed_confirm_session(api, plan)
        calls: list[str] = []

        async def fake_execute(_sess, request, submitted):
            calls.append(submitted["operation_id"])
            return {"success": False, "error": "没有可用设备"}

        monkeypatch.setattr(api, "_execute_plain_test_plan", fake_execute)
        request = _bare_request()
        body = api.AgentChatRequest(session_id="s-confirm", message="确认执行")

        asyncio.run(api.agent_chat(request, body))
        assert calls == ["op-confirm-2"]
        assert plan["submit_state"] == "failed"

        # 失败后再次确认允许重试（重新进入提交状态机）。
        asyncio.run(api.agent_chat(request, body))
        assert calls == ["op-confirm-2", "op-confirm-2"]
        assert plan["submit_state"] == "failed"
    finally:
        api._agent_sessions.clear()
        api._agent_sessions.update(saved_sessions)


def test_plan_operation_id_flows_to_cluster_idempotency_key(monkeypatch):
    """plan.operation_id 以 agent-op: 前缀进入 automation_run_id 幂等通道。

    任务持久化在集群仓库、响应丢失时的客户端重试据此返回既有任务；
    retry 链路复用既有任务目录，不注入该键。
    """
    from features.assistant import test_runs
    from features.assistant.session_registry import AgentRequestShim
    from foundation.runtime_contracts import TestStartRequest as StartRequest

    captured: list[StartRequest] = []

    async def fake_start_test(_shim, help, req):
        captured.append(req)
        return SimpleNamespace(
            body=json.dumps({"success": True, "data": {"cluster_job_id": "job-1"}})
        )

    import features.test_execution as te

    monkeypatch.setattr(te, "start_test", fake_start_test)
    session = {"session_id": "s-op", "steps": []}
    shim = AgentRequestShim(_bare_request())
    plan = {
        "operation_id": "op-abc",
        "request": {"devices": ["ABC"], "test_suite": "cts"},
    }

    asyncio.run(test_runs._start_test_with_plan(session, shim, plan))
    assert captured[0].automation_run_id == "agent-op:op-abc"

    asyncio.run(test_runs._start_test_with_plan(session, shim, plan, retry_timestamp="2026.10.27_10.00.00"))
    assert captured[1].automation_run_id == ""
