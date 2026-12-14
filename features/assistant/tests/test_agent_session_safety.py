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
    # 服务端仅保留明文用于提交 ATS 前的配置校验；不由历史执行器读取。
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


def test_plain_agent_source_key_uses_operation_id_without_direct_cluster_dispatch():
    from features.assistant.plain_test_submission import automation_body_for_plain_test

    body = automation_body_for_plain_test({
        "type": "test_execution", "operation_id": "op-abc",
        "request": {
            "devices": ["ABC"], "test_suite": "/suite/tools",
            "test_type": "CTS", "worker_id": "worker-1",
        },
    })
    assert body["source_key"] == "agent-op:op-abc"
    assert body["source_type"] == "assistant_chat"
    assert body["test_plan"]["flash"] == {"mode": "skip"}
    assert body["test_plan"]["worker_id"] == "worker-1"
    assert body["devices"] == ["ABC"]
