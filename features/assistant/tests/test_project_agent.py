"""Different project commands share model discovery, resource questions and confirmation."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from features.assistant import project_agent as agent
from features.assistant import session_log
from features.assistant.kkagent_bridge import BridgeTurnResult
from features.assistant.response import ToolResult
from foundation.web.error_model import ApiError


@pytest.fixture
def model(monkeypatch):
    agent.recovery._checkpoints.clear()
    monkeypatch.setenv("GMS_ASSISTANT_KKAGENT_ENABLED", "1")
    monkeypatch.setattr(agent.kkagent_bridge, "availability", lambda: {"available": True})
    turn = AsyncMock()
    monkeypatch.setattr(agent.kkagent_bridge, "run_turn", turn)
    execute = AsyncMock(return_value=ToolResult(success=True, tool_name="devices_list", data={"devices": ["DEVICE-1"]}))
    monkeypatch.setattr(agent.executor, "execute", execute)
    return turn, execute


def test_project_protocol_queries_registered_sdk_sources_before_asking():
    assert "sdk_sources" in agent._PROTOCOL
    assert "先查询，不要先让用户选择类型" in agent._PROTOCOL
    payload = json.loads(agent._context(session(), []))
    assert "SDK" in payload["tools"]["sdk_sources"]


def decision(kind, **fields):
    return BridgeTurnResult(ok=True, text=json.dumps({"type": kind, **fields}), session_id="model-session")


def session():
    return {"session_id": "project-session", "status": "idle", "messages": [], "steps": [],
            "workspace_context": {"worker_id": "worker-1", "scope_mode": "cluster"}}


def request(message="帮我处理项目任务", **kwargs):
    return SimpleNamespace(message=message, action=kwargs.get("action"), params=kwargs.get("params") or {})


@pytest.mark.asyncio
async def test_short_internal_acronym_searches_owner_documents_before_model(model):
    turn, execute = model
    execute.return_value = ToolResult(
        success=True, tool_name="knowledge_search",
        data={"items": [{"doc_id": "doc-fixture", "title": "VBA 配置指南",
                         "snippet": "VBA internal product mechanism fixture",
                         "reference": "doc-fixture:revision-1",
                         "source_revision": "revision-1"}],
              "retrieval": {"status": "ready", "coverage_complete": True}},
    )
    turn.return_value = decision("answer", claims=[{
        "statement": "依据 VBA 配置指南回答。",
        "citations": [{"id": "E1", "quote": "VBA internal product mechanism fixture"}],
    }])
    current = session()
    assert await agent.handle_project_turn(current, object(), request("VBA机制"))
    assert [call.args[2:] for call in execute.await_args_list] == [
        ("knowledge_search", {"q": "VBA", "limit": 5}),
        ("knowledge_search", {"q": "read:doc-fixture:revision-1", "limit": 1}),
    ]
    assert "VBA internal product mechanism fixture" in turn.await_args_list[0].kwargs["context"]
    assert "doc-fixture:revision-1" in turn.await_args_list[0].kwargs["context"]


@pytest.mark.asyncio
async def test_latest_gts_goal_sets_real_query_constraints_when_model_omits_them(model):
    turn, execute = model
    turn.side_effect = [decision("call", tool="reports_list", params={}),
                        decision("answer", text="已查询当前 Worker 的 GTS 结果。")]
    current = session()
    assert await agent.handle_project_turn(current, object(), request("最新GTS测试报告"))
    assert execute.await_args.args[2:] == ("reports_list", {
        "worker_id": "worker-1", "test_type": "GTS", "latest": True, "limit": 1,
    })


@pytest.mark.asyncio
async def test_final_answer_preserves_controller_bound_native_report_navigation(model):
    turn, execute = model
    actions = [{"label": "查看原生报告目录", "page": "test-suites", "params": {
        "worker_id": "worker-1", "suite_path": "/suites/android-gts/tools", "path": "results/run-1",
    }}]
    execute.return_value = ToolResult(success=True, tool_name="reports_list", quick_actions=actions,
                                     data={"reports": [{"registered": False, "access": {"report_management": False}}]})
    turn.side_effect = [decision("call", tool="reports_list", params={}),
                        decision("answer", text="已找到 GTS 原生结果，可通过下方按钮查看目录。")]
    current = session()
    assert await agent.handle_project_turn(current, object(), request("最新GTS测试报告"))
    assert current["messages"][-1]["data"]["quick_actions"] == actions
    assert "report_timestamp" not in current["messages"][-1]["data"]
    assert "access.open_action" in turn.await_args_list[0].kwargs["context"]


@pytest.mark.asyncio
async def test_arbitrary_command_discovers_queries_and_answers_with_evidence(model):
    turn, execute = model
    turn.side_effect = [decision("discover", query="设备"), decision("describe", tools=["devices_list"]),
                        decision("call", tool="devices_list", params={}), decision("answer", text="设备 DEVICE-1 可用")]
    current = session()
    assert await agent.handle_project_turn(current, object(), request("找一下今天能用的板子"))
    assert execute.await_count == 1
    assert current["agent_backend"] == {"mode": "kkagent", "state": "ready"}
    assert current["messages"][-1]["content"] == "设备 DEVICE-1 可用"
    assert "DEVICE-1" in turn.call_args.kwargs["context"]
    assert turn.call_args.kwargs["session_id"] == "model-session"


@pytest.mark.asyncio
async def test_chat_endpoint_uses_the_model_before_missing_parameter_rules(model, monkeypatch):
    from features.assistant import api
    from features.assistant.tests.test_agent_session_safety import _bare_request, _seed_confirm_session

    turn, execute = model
    turn.return_value = decision("question", text="请选择设备", fields=[{
        "name": "device", "label": "设备", "options": [{"value": "DEV-1", "label": "设备一"}],
    }])
    saved = dict(api._agent_sessions)
    try:
        current = _seed_confirm_session(api, {})
        current["pending_plan"] = None
        monkeypatch.setattr(api, "cleanup_due", lambda: False)
        await api.agent_chat(_bare_request(), api.AgentChatRequest(session_id="s-confirm", message="烧写固件"))
        await asyncio.wait_for(agent._project_tasks[current["session_id"]], 5)
        assert current["messages"][-1]["kind"] == "question"
        assert "还缺少必要参数" not in current["messages"][-1]["content"]
        assert current["agent_backend"]["mode"] == "kkagent"
        execute.assert_not_awaited()
    finally:
        api._agent_sessions.clear()
        api._agent_sessions.update(saved)


@pytest.mark.asyncio
async def test_confirmed_model_tool_plan_submits_only_once(model, monkeypatch):
    from features.assistant import api
    from features.assistant.tests.test_agent_session_safety import _bare_request, _seed_confirm_session

    _, execute = model
    entered, release = asyncio.Event(), asyncio.Event()

    async def perform(*args, **kwargs):
        entered.set()
        await release.wait()
        return ToolResult(success=True, tool_name="devices_reboot", formatted_text="已提交")

    execute.side_effect = perform
    saved = dict(api._agent_sessions)
    try:
        current = _seed_confirm_session(api, {"type": "generic_action", "intent": {
            "tool_name": "devices_reboot", "params": {"devices": ["DEV-1"]},
        }})
        monkeypatch.setattr(api, "cleanup_due", lambda: False)
        body = api.AgentChatRequest(session_id="s-confirm", message="确认执行", execute=True)
        first = asyncio.create_task(api.agent_chat(_bare_request(), body))
        await entered.wait()
        # A second concurrent request must not inherit the in-flight turn; the
        # durable turn record rejects it before any model or tool work.
        with pytest.raises(ApiError) as conflict:
            await api.agent_chat(_bare_request(), body)
        assert conflict.value.status_code == 409
        release.set()
        await first
        assert execute.await_count == 1
        assert current["pending_plan"] is None
    finally:
        release.set()
        api._agent_sessions.clear()
        api._agent_sessions.update(saved)


@pytest.mark.asyncio
async def test_background_model_failure_reports_error_without_rule_replay(model, monkeypatch):
    from features.assistant import api
    from features.assistant.tests.test_agent_session_safety import _bare_request

    turn, _ = model
    turn.return_value = BridgeTurnResult(ok=False, error="模型不可用")
    saved = dict(api._agent_sessions)
    monkeypatch.setattr(api, "cleanup_due", lambda: False)
    try:
        response = await api.agent_chat(_bare_request(), api.AgentChatRequest(message="你好"))
        payload = json.loads(response.body)["data"]["session"]
        sid = payload["session_id"]
        assert payload["status"] == "thinking"
        await asyncio.wait_for(agent._project_tasks[sid], 5)
        current = api._agent_sessions[sid]
        assert len(api._agent_sessions) == len(saved) + 1
        assert len([item for item in current["messages"] if item["role"] == "user"]) == 1
        assert current["agent_backend"]["mode"] == "kkagent"
        assert current["agent_backend"]["state"] == "failed"
        assert current["messages"][-1]["data"]["quick_actions"][0]["action"] == "agent_retry"
        assert "还缺少必要参数" not in current["messages"][-1]["content"]
        assert current["status"] != "thinking"
        assert turn.await_count == 1
    finally:
        api._agent_sessions.clear()
        api._agent_sessions.update(saved)


@pytest.mark.asyncio
async def test_cancel_stops_a_background_model_turn(model):
    from features.assistant import api
    from features.assistant.tests.test_agent_session_safety import _bare_request

    turn, execute = model
    entered = asyncio.Event()

    async def wait(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    turn.side_effect = wait
    current = session()
    assert await agent.start_project_turn(current, _bare_request(), api.AgentChatRequest(message="查询设备"))
    task = agent._project_tasks[current["session_id"]]
    await entered.wait()
    current["status"] = "cancelled"
    agent.cancel_project_turn(current["session_id"])
    with pytest.raises(asyncio.CancelledError):
        await task
    assert current["agent_thinking"] is False
    assert current["session_id"] not in agent._project_tasks
    execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_followup_question_preserves_the_pending_confirmation(model):
    from features.assistant import api
    from features.assistant.tests.test_agent_session_safety import _bare_request

    turn, _ = model
    turn.return_value = decision("answer", text="当前计划会重启指定设备")
    current = session()
    current["pending_plan"] = {"type": "generic_action", "intent": {"tool_name": "devices_reboot"}}
    current["status"] = "planning"
    assert await agent.start_project_turn(current, _bare_request(), api.AgentChatRequest(message="解释一下当前计划"))
    await agent._project_tasks[current["session_id"]]
    assert current["status"] == "planning"
    assert current["pending_plan"]["type"] == "generic_action"


@pytest.mark.asyncio
async def test_flash_resources_are_model_queries_followed_by_a_generic_question(model, monkeypatch):
    turn, execute = model
    fields = [{"name": name, "label": label, "options": [{"value": value, "label": value}]}
              for name, label, value in [("device", "设备", "DEV-1"), ("firmware", "固件", "share-1"), ("aoa", "AOA", "profile-1")]]
    turn.side_effect = [decision("call", tool=name, params={}) for name in ("devices_list", "firmware_shares", "aoa_profiles")]
    turn.side_effect = [*turn.side_effect, decision("question", text="请选择烧写资源", fields=fields)]
    current = session()
    assert await agent.handle_project_turn(current, object(), request("烧写固件"))
    assert [call.args[2] for call in execute.await_args_list] == ["devices_list", "firmware_shares", "aoa_profiles"]
    assert [field["label"] for field in current["agent_question"]["fields"]] == ["设备", "固件", "AOA"]
    assert current.get("pending_plan") is None
    question_id = current["agent_question"]["id"]
    turn.side_effect = [decision("workflow", entities={"device_serials": ["DEV-1"], "firmware_share_id": "share-1",
                                                      "aoa_profile": "profile-1", "flash_only": True})]
    monkeypatch.setattr("features.assistant.workflow_execution.refresh_workflow_preflight",
                        lambda *args, **kwargs: {"ready": True, "checks": [], "blocks": []})
    assert await agent.handle_project_turn(current, object(), request("提交资源选择", action="agent_choices", params={
        "question_id": question_id, "values": {"device": "DEV-1", "firmware": "share-1", "aoa": "profile-1"},
    }))
    assert current["pending_plan"]["type"] == "workflow_draft"
    assert current["pending_plan"]["draft"]["device"]["serial"] == "DEV-1"
    assert execute.await_count == 3, "planning must never flash or run AOA"


@pytest.mark.asyncio
async def test_non_flash_command_uses_the_same_resource_question(model):
    turn, execute = model
    turn.side_effect = [decision("call", tool="reports_list", params={}), decision("question", text="选择报告", fields=[{
        "name": "report", "label": "报告", "options": [{"value": "report-1", "label": "昨天的报告"}],
    }])]
    current = session()
    assert await agent.handle_project_turn(current, object(), request("分析昨天跑失败的报告"))
    assert current["agent_question"]["fields"][0]["name"] == "report"
    assert execute.await_args.args[2] == "reports_list"


@pytest.mark.asyncio
async def test_model_can_navigate_to_a_registered_project_page(model):
    turn, execute = model
    turn.return_value = decision("navigate", page="reports", text="打开报告管理")
    current = session()
    assert await agent.handle_project_turn(current, object(), request("打开报告管理"))
    assert current["messages"][-1]["data"] == {"page": "reports", "auto_open": True}
    execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_model_cannot_execute_a_mutating_tool_without_confirmation(model):
    turn, execute = model
    turn.side_effect = [decision("call", tool="devices_reboot", params={"devices": ["DEV-1"]})]
    current = session()
    assert await agent.handle_project_turn(current, object(), request("重启 DEV-1"))
    execute.assert_not_awaited()
    assert current["pending_plan"]["type"] == "generic_action"
    assert current["status"] == "planning"


@pytest.mark.asyncio
async def test_routine_tool_keeps_its_existing_no_confirmation_policy(model, monkeypatch):
    turn, execute = model
    tool = replace(agent.registry.get("devices_list"), name="routine_update", is_readonly=False,
                   requires_confirm=False, is_dangerous=False, description="更新常规设置")
    monkeypatch.setitem(agent.registry._tools, tool.name, tool)
    turn.side_effect = [decision("call", tool=tool.name, params={}), decision("answer", text="操作完成")]
    current = session()
    assert await agent.handle_project_turn(current, object(), request("更新设置"))
    execute.assert_awaited_once()
    assert current.get("pending_plan") is None


def test_file_and_interactive_tools_are_described_as_unsupported_for_direct_calls():
    assert agent._schema(agent.registry.get("burn_firmware"))["supported"] is False


@pytest.mark.asyncio
async def test_model_cannot_replace_an_explicit_workflow_device(model, monkeypatch):
    turn, execute = model
    turn.side_effect = [decision("workflow", entities={"device_serials": [serial], "firmware_share_id": "share-1", "flash_only": True})
                        for serial in ("OTHER-DEVICE", "66df75a34ebde4a4")]
    monkeypatch.setattr("features.assistant.workflow_execution.refresh_workflow_preflight",
                        lambda *args, **kwargs: {"ready": True, "checks": [], "blocks": []})
    current = session()
    assert await agent.handle_project_turn(current, object(), request("设备66df75a34ebde4a4 烧写固件"))
    assert current["pending_plan"]["draft"]["device"]["serial"] == "66df75a34ebde4a4"
    assert "不得自动替换" in turn.call_args.kwargs["context"]
    execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_invalid_choice_is_rejected_before_another_model_call(model):
    turn, execute = model
    current = session()
    current["agent_question"] = {"id": "question-1", "fields": [{"name": "device", "label": "设备", "required": True,
                                                            "options": [{"value": "allowed"}]}]}
    assert await agent.handle_project_turn(current, object(), request(action="agent_choices", params={
        "question_id": "question-1", "values": {"device": "different"},
    }))
    turn.assert_not_awaited()
    execute.assert_not_awaited()
    assert "不在当前选项" in current["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_model_connection_failure_stays_in_the_model_backend(model):
    turn, execute = model
    turn.return_value = BridgeTurnResult(ok=False, error="模型连接失败")
    current = session()
    assert await agent.handle_project_turn(current, object(), request()) is True
    assert current["agent_backend"]["mode"] == "kkagent"
    assert current["agent_backend"]["state"] == "failed"
    assert current["agent_thinking"] is False
    execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_disabled_model_reports_the_actual_rule_backend(model, monkeypatch):
    from features.assistant import api
    from features.assistant.tests.test_agent_session_safety import _bare_request

    turn, execute = model
    monkeypatch.setenv("GMS_ASSISTANT_KKAGENT_ENABLED", "0")
    current = session()
    assert await agent.start_project_turn(current, _bare_request(), api.AgentChatRequest(message="设备列表")) is False
    assert current["agent_backend"]["mode"] == "rules"
    assert current["agent_backend"]["state"] == "disabled"
    turn.assert_not_awaited()
    execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_during_model_call_stops_tool_execution(model):
    turn, execute = model
    current = session()

    async def cancel(*args, **kwargs):
        current["status"] = "cancelled"
        return decision("call", tool="devices_list", params={})

    turn.side_effect = cancel
    assert await agent.handle_project_turn(current, object(), request())
    execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_deadline_cancels_a_stuck_call():
    with pytest.raises(asyncio.TimeoutError):
        async with agent._TurnDeadline(0.01):
            await asyncio.sleep(1)


@pytest.mark.parametrize("field", ["password", "api_token", "private_key"])
def test_resource_questions_cannot_request_credentials(field):
    with pytest.raises(ValueError):
        agent._question_fields([{"name": field}])


@pytest.mark.asyncio
async def test_first_inference_timeout_retries_with_the_new_native_session(model):
    turn, execute = model
    turn.side_effect = [BridgeTurnResult(ok=False, session_id="first-session", error="kkagent 回合超时", error_code="timeout"),
                        decision("question", text="请选择设备", fields=[{"name": "device", "label": "设备"}])]
    current = session()
    assert await agent.handle_project_turn(current, object(), request("烧写固件"))
    assert turn.await_count == 2
    assert turn.await_args_list[1].kwargs["session_id"] == "first-session"
    assert all(call.kwargs["timeout_seconds"] == 120 for call in turn.await_args_list)
    assert current["messages"][-1]["kind"] == "question"
    assert current["agent_backend"]["state"] == "ready"
    assert not current.get("agent_retry")
    execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_repeated_timeout_offers_explicit_retry_instead_of_missing_parameters(model):
    turn, execute = model
    turn.return_value = BridgeTurnResult(ok=False, error="kkagent 回合超时", error_code="timeout")
    current = session()
    assert await agent.handle_project_turn(current, object(), request("烧写固件"))
    assert turn.await_count == 2
    assert current["agent_backend"]["state"] == "timeout"
    assert current["steps"][-1]["status"] == "warning"
    assert "缺少" not in current["messages"][-1]["content"]
    assert current["messages"][-1]["data"]["quick_actions"][0]["params"]["retry_id"] == current["agent_retry"]["id"]
    execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_manual_retry_after_process_failure_corrects_invalid_json_in_fresh_session(model):
    turn, execute = model
    turn.side_effect = [
        BridgeTurnResult(ok=False, session_id="failed-native", error="kkagent 退出码 3", error_code="process_error"),
        BridgeTurnResult(ok=True, session_id="malformed-native", text="我先说明计划。"),
        BridgeTurnResult(ok=True, session_id="corrected-native", text='```JSON\n{"type":"answer","text":"已恢复"}\n```'),
    ]
    current = session()
    await agent.handle_project_turn(current, object(), request("说明报告管理功能"))
    retry_id = current["agent_retry"]["id"]
    await agent.handle_project_turn(current, object(), request(action="agent_retry", params={"retry_id": retry_id}))
    assert [call.kwargs["session_id"] for call in turn.await_args_list] == ["", "", ""]
    assert "只输出一个" in turn.await_args_list[-1].args[0]
    assert current["messages"][-1]["content"] == "已恢复"
    execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("indexed", [True, False])
async def test_vendor_property_model_failure_falls_back_to_exact_public_index(model, indexed):
    turn, execute = model
    turn.return_value = BridgeTurnResult(ok=False, error="kkagent 达到内部步数上限", error_code="max_turns")
    url = "https://source.android.com/docs/core/architecture/api-flags"
    row = {"snippet": "ro.board.api_level documents the chipset vendor API level.",
           "chapter": "Android 14 QPR3 and later", "extra": {"status": "indexed"},
           "source_anchors": [{"url": url + "#android-14"}], "source_revision": "rev1"}
    execute.return_value = ToolResult(success=True, tool_name="android_internals_search", data={
        "results": ([row] if indexed else []) + [
            {**row, "snippet": "ro.board.api_frozen is a different property."},
            {**row, "snippet": "ro.board.api_level restricted fixture",
             "source_anchors": [{"url": "https://example.test/docs/api-flags"}]},
        ],
    })
    current = session()
    await agent.handle_project_turn(current, object(), request("Android版本ro.board.api_level属性要求"))
    assert turn.await_count == 2
    execute.assert_awaited_once()
    assert execute.await_args.args[2:] == ("android_internals_search", {
        "query": "ro.board.api_level", "sources": ["web_documents"], "limit": 8,
    })
    answer = current["messages"][-1]["content"]
    assert url in answer
    assert ("索引修订 `rev1`" if indexed else "本地公开索引也未命中") in answer
    assert "restricted fixture" not in answer and "different property" not in answer
    assert current["agent_backend"]["state"] == "failed"
    assert "agent_retry" not in current


@pytest.mark.asyncio
async def test_manual_retry_keeps_observations_without_repeating_a_completed_write(model, monkeypatch):
    turn, execute = model
    tool = replace(agent.registry.get("devices_list"), name="routine_update", is_readonly=False,
                   requires_confirm=False, is_dangerous=False)
    monkeypatch.setitem(agent.registry._tools, tool.name, tool)
    turn.side_effect = [decision("call", tool=tool.name, params={}), decision("call", tool="devices_list", params={}),
                        BridgeTurnResult(ok=False, error="模型连接失败", error_code="process_error"),
                        decision("call", tool=tool.name, params={}), decision("answer", text="继续完成")]
    current = session()
    await agent.handle_project_turn(current, object(), request("更新设置并查询设备"))
    assert execute.await_count == 2
    retry_id = current["agent_retry"]["id"]
    assert "completed" not in json.dumps(current)
    await agent.handle_project_turn(current, object(), request(action="agent_retry", params={"retry_id": retry_id}))
    assert execute.await_count == 2
    assert turn.await_args_list[3].args[0] == "更新设置并查询设备"
    assert "DEVICE-1" in turn.await_args_list[3].kwargs["context"]
    assert current["messages"][-1]["content"] == "继续完成"
    assert not current.get("agent_retry")


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", ["retry_id", "owner", "workspace", "expired", "cancelled"])
async def test_retry_checkpoint_is_session_bound_and_expires(model, monkeypatch, mismatch):
    turn, execute = model
    turn.return_value = BridgeTurnResult(ok=False, error="模型连接失败")
    current = session()
    await agent.handle_project_turn(current, object(), request())
    retry_id = current["agent_retry"]["id"]
    if mismatch == "retry_id":
        retry_id = "stale"
    elif mismatch == "owner":
        current["owner_id"] = "another-user"
    elif mismatch == "workspace":
        current["workspace_context"]["worker_id"] = "other-worker"
    elif mismatch == "expired":
        now = agent.recovery.time.monotonic()
        monkeypatch.setattr(agent.recovery.time, "monotonic", lambda: now + 1000)
    else:
        agent.cancel_project_turn(current["session_id"])
    await agent.handle_project_turn(current, object(), request(action="agent_retry", params={"retry_id": retry_id}))
    assert turn.await_count == 1
    assert "重试已过期" in current["messages"][-1]["content"]
    execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_planning_deadline_reports_timeout_and_retains_progress(model, monkeypatch):
    turn, execute = model
    monkeypatch.setattr(agent.recovery, "TURN_TIMEOUT_SECONDS", 0.01)

    async def wait(*args, **kwargs):
        await asyncio.Event().wait()

    turn.side_effect = wait
    current = session()
    assert await agent.handle_project_turn(current, object(), request("烧写固件"))
    assert current["agent_backend"]["state"] == "timeout"
    assert current["agent_thinking"] is False
    assert current["agent_retry"]
    execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_guard_pauses_for_human_elevation_then_retries_the_exact_query(model, monkeypatch):
    from fastapi import HTTPException

    from features.assistant.executor import ActionExecutor
    from features.assistant.tests.test_agent_session_safety import _bare_request
    from features.auth import CurrentUser
    from features.firmware import shares_api

    turn, _ = model
    # Exercise the real executor dependency graph, rather than model-supplied permission flags.
    execute = ActionExecutor()
    monkeypatch.setattr(agent, "executor", execute)
    monkeypatch.setattr("features.auth.access.authentication_required", lambda: True)

    def gate(req):
        if not getattr(req.state, "is_elevated", False):
            raise HTTPException(403, {"message": "Elevation required", "elevation_required": True})

    monkeypatch.setattr("features.auth.access.require_elevated_admin", gate)
    read = Mock(return_value=[{"id": "share-1", "name": "Firmware", "filename": "update.img"}])
    monkeypatch.setattr(shares_api, "_load_records", read)
    turn.side_effect = [decision("call", tool="firmware_shares", params={}), decision("question", text="请选择固件", fields=[{
        "name": "firmware", "label": "固件", "options": [{"value": "share-1", "label": "Firmware"}],
    }])]
    current = session()
    req = _bare_request()
    req.state.current_user = CurrentUser("test-owner", "operator", "user", "Operator")
    req.state.auth_method = "session"
    current["owner_id"] = current["client_id"] = req.state.current_user.id
    await agent.handle_project_turn(current, req, request("烧写固件"))
    assert current["status"] == "awaiting_authorization"
    assert current["agent_backend"]["state"] == "awaiting_authorization"
    assert current["messages"][-1]["data"]["quick_actions"][0]["action"] == "agent_elevate_retry"
    assert turn.await_count == 1
    read.assert_not_called()
    retry_id = current["agent_retry"]["id"]
    # Sending retry without real elevation cannot bypass the same guard.
    await agent.handle_project_turn(current, req, request(action="agent_retry", params={"retry_id": retry_id}))
    assert turn.await_count == 1
    read.assert_not_called()
    retry_id = current["agent_retry"]["id"]
    req.state.is_elevated = True
    await agent.handle_project_turn(current, req, request(action="agent_retry", params={"retry_id": retry_id}))
    read.assert_called_once()
    assert turn.await_count == 2
    assert "share-1" in turn.await_args.kwargs["context"]
    assert current["agent_question"]["fields"][0]["options"][0]["value"] == "share-1"
    assert not current.get("agent_retry")


@pytest.mark.asyncio
@pytest.mark.parametrize(("question", "query"), [
    ("过GMS认证，Android17设备RAM要求，Go和非Go", "section:Low RAM;android=17"),
    ("GMS认证窗口时间", "section:topic:GMS approval windows by release"),
    ("Android 17 GMS 认证截止时间", "section:topic:GMS approval windows by release;android=17"),
])
async def test_partner_policy_chat_routes_without_disclosing_scan_to_model(model, monkeypatch, question, query):
    from features.assistant import api
    from features.assistant.tests.test_agent_session_safety import _bare_request, _seed_confirm_session

    turn, execute = model
    saved = dict(api._agent_sessions)
    try:
        current = _seed_confirm_session(api, {})
        current["pending_plan"] = None
        current["status"] = "idle"
        monkeypatch.setattr(api, "cleanup_due", lambda: False)
        await api.agent_chat(_bare_request(), api.AgentChatRequest(
            session_id="s-confirm", message=question))
        assert current["messages"][-1]["data"]["gms_policy_lookup"] == query
        assert "按条款与表格展示授权原文" in current["messages"][-1]["content"]
        turn.assert_not_awaited()
        execute.assert_not_awaited()
    finally:
        api._agent_sessions.clear()
        api._agent_sessions.update(saved)


@pytest.mark.asyncio
async def test_agent_rewrites_an_unlisted_certification_topic_for_the_protected_index(model):
    turn, execute = model
    turn.side_effect = [
        decision("answer", text="不应采纳的无证据政策数值"),
        decision("policy_lookup", keywords="device identity settings"),
    ]
    current = session()
    assert await agent.handle_project_turn(current, object(), request("Android17 GMS 认证的设备身份设置"))
    assert current["messages"][-1]["data"]["gms_policy_lookup"] == (
        "section:topic:device identity settings;android=17"
    )
    assert turn.await_count == 2
    execute.assert_not_awaited()
    assert all("不应采纳" not in message["content"] for message in current["messages"])


@pytest.mark.asyncio
async def test_external_knowledge_reuses_successful_queries_and_allows_next_page(model, monkeypatch):
    turn, execute = model
    monkeypatch.setattr(agent, "_now_iso", lambda: "2026-11-30T02:00:00+00:00")
    monkeypatch.setattr(session_log, "utc_iso_seconds_offset", lambda: "2026-11-30T02:00:02+00:00")
    execute.return_value = ToolResult(success=True, tool_name="android_internals_search", data={
        "results": [{"reference": "ref1", "source_revision": "rev1"}],
        "coverage_complete": False,
    })
    query = "section:POL-0123456789abcdef01234567"
    call = decision("call", tool="android_internals_search", params={"query": query + "|0"})
    next_page = decision("call", tool="android_internals_search", params={"query": query + "|3"})
    turn.side_effect = [call, call, decision("answer", text="初步结论"), call, next_page,
                        decision("answer", text="证据范围不完整")]
    current = session()
    assert await agent.handle_project_turn(current, object(), request("分析内存"))
    assert [entry.args[3]["query"] for entry in execute.await_args_list] == [query + "|0", query + "|3"]
    assert [step["duration_seconds"] for step in current["steps"] if step["title"] == "搜索外部知识源"] == [2, 2]
    assert "暂未找到足以确认答案" in current["messages"][-1]["content"]
    assert current["messages"][-1]["data"]["evidence_plan"]["has_unresolved_scope"]



@pytest.mark.asyncio
async def test_evidence_followup_cannot_start_workflow(model):
    turn, execute = model
    execute.return_value = ToolResult(success=True, tool_name="android_internals_search",
                                      data={"coverage_complete": False, "results": []})
    turn.side_effect = [
        decision("call", tool="android_internals_search", params={"query": "CDD"}),
        decision("answer", text="初步结论"),
        decision("workflow", entities={}),
        decision("answer", text="证据不足"),
    ]
    current = session()
    assert await agent.handle_project_turn(current, object(), request("查询 CDD"))
    assert execute.await_count == 1
    assert execute.await_args.args[3]["sources"] == ["web_documents"]
    assert execute.await_args.args[3]["cdd_only"] is True
    assert "暂未找到足以确认答案" in current["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_project_planner_legacy_knowledge_ask_uses_evidence_not_nested_model(model):
    turn, execute = model
    execute.return_value = ToolResult(success=True, tool_name="knowledge_search",
                                      data={"items": [{"reference": "r", "source_revision": "v",
                                                       "snippet": "Evidence"}]})
    turn.side_effect = [decision("call", tool="knowledge_ask", params={"question": "ADV处理流程"}),
                        decision("answer", text="文档证据")]
    current = session()
    assert await agent.handle_project_turn(current, object(), request("请查询上传的文档"))
    execute.assert_awaited_once()
    assert execute.await_args.args[2:] == (
        "knowledge_search", {"q": "bundle:overview:ADV处理流程", "limit": 10},
    )


@pytest.mark.asyncio
async def test_knowledge_miss_can_search_again_but_cannot_run_device_operation(model):
    from features.assistant.tests.test_agent_session_safety import _bare_request

    turn, execute = model
    execute.return_value = ToolResult(success=True, tool_name="knowledge_search", data={"items": []})
    turn.side_effect = [decision("workflow", entities={"flash_only": True}),
                        decision("call", tool="devices_lock", params={"devices": ["D1"]}),
                        decision("call", tool="knowledge_search", params={"q": "锁定命令"}),
                        decision("answer", text="硬编的命令"), decision("answer", claims=[])]
    current = session()
    assert await agent.start_project_turn(current, _bare_request(), request("设备锁定命令"))
    await asyncio.wait_for(agent._project_tasks[current["session_id"]], timeout=5)
    assert [call.args[2] for call in execute.await_args_list] == ["knowledge_search", "knowledge_search"]
    assert "暂未找到足以确认答案" in current["messages"][-1]["content"]
    assert not current.get("pending_plan")


@pytest.mark.asyncio
async def test_planner_drops_wrong_value_and_checks_the_current_quoted_revision(model):
    turn, execute = model
    row = {"doc_id": "doc", "reference": "ref", "source_revision": "r1", "title": "Fixture",
           "snippet": "The value must be at least 132776705."}
    execute.return_value = ToolResult(success=True, tool_name="knowledge_search", data={"items": [row]})
    cite = {"id": "E1", "quote": row["snippet"]}
    turn.side_effect = [decision("call", tool="knowledge_search", params={"q": "图形配置"}),
                        decision("answer", claims=[{"statement": "最低值 132383489", "citations": [cite]}]),
                        decision("answer", claims=[{"statement": "最低值 132776705", "citations": [cite]}])]
    current = session()
    assert await agent.handle_project_turn(current, object(), request("图形配置要求是什么"))
    assert [call.args[3]["q"] for call in execute.await_args_list] == ["图形配置", "read:ref"]
    assert "132776705" in current["messages"][-1]["content"]
    assert "132383489" not in current["messages"][-1]["content"]
    assert current["messages"][-1]["data"]["knowledge_sources"][0]["revision"] == "r1"


@pytest.mark.asyncio
async def test_policy_followup_uses_prior_topic_and_new_version_at_chat_entry(model, monkeypatch):
    from features.assistant import api, session_registry
    from features.assistant.tests.test_agent_session_safety import _bare_request, _seed_confirm_session

    turn, execute = model
    sessions = {}
    monkeypatch.setattr(api, "_agent_sessions", sessions)
    monkeypatch.setattr(session_registry, "_agent_sessions", sessions)
    monkeypatch.setattr(api, "cleanup_due", lambda: False)
    current = _seed_confirm_session(api, {})
    current["pending_plan"] = None
    current["status"] = "idle"
    for question in ("GMS Android 17 首发设备认证窗口", "那 Android 18 呢？"):
        await api.agent_chat(_bare_request(), api.AgentChatRequest(session_id="s-confirm", message=question))
    assert current["messages"][-1]["data"]["gms_policy_lookup"] == (
        "section:topic:GMS approval windows by release;android=18")
    assert [step["data"]["policy_message_id"] for step in current["steps"][-2:]] == [
        message["id"] for message in current["messages"] if message.get("data", {}).get("gms_policy_lookup")]
    turn.assert_not_awaited()
    execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_agent_compares_public_cdd_and_protected_policy_without_mixing_inputs(model):
    turn, execute = model
    turn.return_value = decision("policy_lookup", keywords="Vulkan support")
    ref = "POL-0123456789abcdef01234567"
    original = "Vulkan support is required in the scope below."
    execute.side_effect = [
        ToolResult(success=True, tool_name="android_internals_search", data={"results": [
            {"source_path": ref, "snippet": original}]}),
        ToolResult(success=True, tool_name="android_internals_search", data={"results": [
            {"token": ref, "kind": "cdd", "android_version": 17, "original": original,
             "url": "https://source.android.com/docs/compatibility/17/android-17-cdd#fixture",
             "condition": "Only devices in scope.", "requirement_id": "C-1-1"}]}),
    ]
    current = session()
    assert await agent.handle_project_turn(current, object(), request("Android 17 的 GMS 和 CDD 的 Vulkan 要求有什么差异？"))
    for entry in execute.await_args_list:
        assert entry.args[2] == "android_internals_search"
        assert entry.args[3]["cdd_only"] and entry.args[3]["android_api_level"] == 37
    message = current["messages"][-1]
    assert "Only devices in scope." in message["content"]
    assert message["data"]["gms_policy_with_cdd"] is True
    assert message["data"]["gms_policy_lookup"] == "section:topic:Vulkan support;android=17"
    turn.assert_awaited_once()
    assert original not in turn.await_args.kwargs["context"]


@pytest.mark.asyncio
async def test_multi_device_test_with_doc_url_skips_firmware_and_keeps_all_devices(model, monkeypatch):
    from features.assistant.tests.test_agent_session_safety import _bare_request

    turn, _execute = model
    turn.side_effect = [
        decision("workflow", entities={
            "device_serials": ["RK3588GMS3"],
            "flash_skip": True,
            "test_type": "GTS-INTERACTIVE",
            "test_module": "GtsBetocqAqtTests",
        }),
        decision("workflow", entities={
            "device_serials": ["RK3588GMS3", "RK3588GMS9"],
            "flash_skip": True,
            "test_type": "GTS-INTERACTIVE",
            "test_module": "GtsBetocqAqtTests",
        }),
    ]
    monkeypatch.setattr(
        "features.assistant.workflow_execution.workflow_preflight_lookups",
        lambda *_args, **_kwargs: {
            "share_lookup": lambda _s: {"ok": False},
            "device_lookup": lambda _s, _w: {"ok": True, "worker_id": "ats-worker-controller", "detail": "available"},
            "aoa_lookup": lambda _p, _o: {"ok": True},
            "suite_lookup": lambda _t, _w: {"ok": True, "tools_path": "/opt/android-gts/tools"},
        },
    )
    monkeypatch.setattr(
        "features.assistant.workflow_execution.workflow_execution_readiness_block",
        lambda *_args, **_kwargs: None,
    )
    current = session()
    msg = (
        "用RK3588GMS3 RK3588GMS9这2台设备，"
        "按照https://docs.partner.android.com/gms/testing/gts/gts-interactive#expandable-8"
        "说明帮我测试GtsBetocqAqtTests"
    )
    assert await agent.handle_project_turn(current, _bare_request(), request(msg))
    plan = current["pending_plan"]
    assert plan["type"] == "workflow_draft"
    assert plan["preflight"]["ready"] is True
    assert plan["draft"]["device"]["serials"] == ["RK3588GMS3", "RK3588GMS9"]
    assert plan["draft"]["firmware"]["mode"] == "skip"
    assert plan["draft"]["test"]["module"] == "GtsBetocqAqtTests"
    assert "不得自动替换" in turn.call_args.kwargs["context"]

