"""Durable Redmine runs are followed once, using the original owner and run id."""

import asyncio
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from features.assistant import project_agent, session_registry, session_store
from features.assistant import redmine_analysis as analysis
from features.assistant.kkagent_bridge import BridgeTurnResult
from features.assistant.session_log import _append_message, _append_step
from features.assistant.tools import registry
from features.auth import CurrentUser
from foundation.web.error_model import ApiError


def request():
    return SimpleNamespace(state=SimpleNamespace(current_user=CurrentUser(
        id="owner-a", username="qa", role="user"), auth_method="session"), headers={}, cookies={},
        client=SimpleNamespace(host="127.0.0.1", port=80), method="POST", url=None, query_params={})


def session():
    current = {"session_id": str(uuid.uuid4()), "client_id": "browser", "owner_id": "owner-a",
               "status": "idle", "messages": [], "steps": [], "pending_plan": None,
               "active_run": None, "workspace_context": {}, "created_at": session_registry._now_iso()}
    session_registry._agent_sessions[current["session_id"]] = current
    return current


def status(state, *, report="", issue_state=None, run_id="run-1", previous=""):
    return {"success": True, "data": {
        "run": {"run_id": run_id, "status": state},
        "issues": [{"issue_id": 661332, "status": issue_state or state,
                    "result": {"detailed_report": report},
                    "previous_analysis": {"result": {"detailed_report": previous}}}],
    }}


@pytest_asyncio.fixture
async def environment(monkeypatch, tmp_path):
    saved = dict(session_registry._agent_sessions)
    saved_tasks = dict(session_registry._agent_monitor_tasks)
    session_registry._agent_sessions.clear()
    session_registry._agent_monitor_tasks.clear()
    monkeypatch.setattr(session_store, "default_sessions_path", lambda: tmp_path / "anchors.json")
    monkeypatch.setattr(session_store, "default_transcripts_dir", lambda: tmp_path / "transcripts")
    monkeypatch.setattr(analysis, "POLL_SECONDS", 0)
    submit = AsyncMock(return_value={"success": True, "data": {
        "run_id": "run-1", "job_id": "job-1", "issue_id": 661332, "status": "pending", "queued": True,
    }})
    read = AsyncMock(return_value=status("completed", report="本次日志分析结果"))
    monkeypatch.setattr(analysis, "analyze_issue_for_assistant", submit)
    monkeypatch.setattr(analysis, "get_analysis_for_assistant", read)
    yield submit, read
    tasks = list(session_registry._agent_monitor_tasks.values())
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    session_registry._agent_sessions.clear()
    session_registry._agent_sessions.update(saved)
    session_registry._agent_monitor_tasks.clear()
    session_registry._agent_monitor_tasks.update(saved_tasks)


def test_monitor_tracks_real_activity_and_preserves_attempt_phase():
    """Polling alone must not advance the last real analysis activity."""
    from datetime import datetime

    stamp = datetime.now().isoformat(timespec="seconds")
    active = {}
    events = [
        {"event_type": "analysis_started", "attempt_no": 3, "created_at": stamp},
        {"event_type": "stage_changed", "summary": "结论复核", "created_at": stamp},
        {
            "event_type": "tool_started", "tool_name": "SDK 搜索",
            "created_at": stamp, "attempt_no": 3,
        },
    ]
    rendered = analysis._activity_summary(active, events)
    assert "第 3 次尝试 · 结论复核" in rendered
    assert "当前工具：SDK 搜索 · 已等待 00:" in rendered
    assert "最近活动：" in rendered
    saved = active["last_analysis_activity"]
    another_poll = analysis._activity_summary(active, [])
    assert active["last_analysis_activity"] == saved
    assert "第 3 次尝试" in another_poll
    analysis._activity_summary(active, [
        {"event_type": "tool_completed", "created_at": stamp},
    ])
    assert not active["current_tool"]


@pytest.mark.parametrize("event", [
    {"event_type": "session_started"},
    {"event_type": "tool_started", "stage": "kkagent", "tool_name": "SDK 搜索"},
    {"event_type": "tool_completed", "stage": "kkagent", "tool_name": "SDK 搜索"},
    {"event_type": "tool_failed", "stage": "kkagent", "tool_name": "SDK 搜索"},
])
def test_monitor_advances_legacy_preflight_from_real_kkagent_events(event):
    active = {}
    analysis._activity_summary(active, [
        {"event_type": "analysis_started", "attempt_no": 1},
        {"event_type": "stage_changed", "summary": "正在执行 Controller 证据预采集（Redmine/设备快照）"},
        {"event_type": "tool_started", "stage": "preflight", "tool_name": "读取工单"},
    ])
    assert "证据预采集" in analysis._activity_summary(active, [])
    rendered = analysis._activity_summary(active, [event])
    assert "第 1 次尝试 · 正在执行 AI 取证分析" in rendered
    assert "证据预采集" not in rendered
    analysis._activity_summary(active, [
        {"event_type": "stage_changed", "summary": "正在复核结论与证据"},
        {"event_type": "tool_started", "stage": "kkagent", "tool_name": "SDK 搜索"},
    ])
    assert "正在复核结论与证据" in analysis._activity_summary(active, [])
    analysis._activity_summary(active, [
        {"event_type": "analysis_started", "attempt_no": 2},
        {"event_type": "stage_changed", "stage": "preflight", "summary": "正在执行 Controller 证据预采集"},
    ])
    assert "第 2 次尝试 · 正在执行 Controller 证据预采集" in analysis._activity_summary(active, [])


def test_tools_describe_single_issue_analysis_and_required_attachment_url():
    tool = registry.get(analysis.START_TOOL)
    assert tool and not tool.is_readonly and not tool.requires_confirm
    assert {item["name"] for item in tool.params if item.get("required")} == {"issue_ref"}
    assert registry.get(analysis.STATUS_TOOL).is_readonly
    assert analysis.START_TOOL in {item.tool.name for item in registry.find("分析 Redmine 工单", top_k=8)}
    attachment = registry.get("reports_extract_redmine_attachment")
    assert {item["name"] for item in attachment.params if item.get("required")} == {"issue_url"}


@pytest.mark.asyncio
async def test_submit_follows_original_run_until_current_report_is_ready(environment):
    submit, read = environment
    read.side_effect = [status("pending", report="旧结果", previous="历史报告"), status("running"),
                        status("completed", report="kernel_vendor.log：本次证据及结论")]
    current, req = session(), request()
    outcome = await analysis.start_analysis(current, req, {"issue_ref": "https://redmine.example.test/issues/661332"})
    assert outcome.success and current["status"] == "monitoring"
    task = session_registry._agent_monitor_tasks[current["session_id"]]
    await asyncio.wait_for(task, 2)
    assert submit.await_count == 1 and read.await_count == 3
    assert all(call.args[1] == "run-1" for call in read.await_args_list)
    assert all(call.args[0].state.current_user.id == "owner-a" for call in read.await_args_list)
    assert current["status"] == "idle" and current["active_run"] is None
    transcript = json.dumps(current["messages"], ensure_ascii=False)
    assert "本次证据及结论" in transcript and "旧结果" not in transcript and "历史报告" not in transcript
    assert current["steps"][-1]["status"] == "done"


@pytest.mark.asyncio
@pytest.mark.parametrize("summary", [
    "签名配置需要核对，尚未完成复测。", "\n保留总结正文与换行。\n", "原始总结\n\n" + "详细证据。" * 6000,
])
async def test_monitor_displays_kkagent_summary_without_a_wrapper_or_truncation(environment, summary):
    _, read = environment
    payload = status("completed", report=summary)
    payload["data"]["issues"][0]["result"]["output_style"] = "summary"
    read.return_value = payload
    current = session()
    await analysis.start_analysis(current, request(), {"issue_ref": "661332"})
    await asyncio.wait_for(session_registry._agent_monitor_tasks[current["session_id"]], 2)
    assert current["messages"][-1]["content"] == summary
    assert current["steps"][-1]["status"] == "done"
    assert current["active_run"] is None


@pytest.mark.asyncio
async def test_running_task_rejects_duplicate_submission(environment):
    submit, read = environment
    gate = asyncio.Event()

    async def wait(*args):
        await gate.wait()
        return status("completed", report="分析结果")

    read.side_effect = wait
    current = session()
    await analysis.start_analysis(current, request(), {"issue_ref": "661332"})
    duplicate = await analysis.start_analysis(current, request(), {"issue_ref": "661332"})
    assert not duplicate.success and duplicate.data["status_code"] == 409
    assert submit.await_count == 1
    gate.set()
    await asyncio.wait_for(session_registry._agent_monitor_tasks[current["session_id"]], 2)


@pytest.mark.asyncio
async def test_failed_submission_does_not_create_running_state(environment):
    submit, _ = environment
    submit.return_value = ApiError.dependency_unavailable("请配置 Redmine 凭据。").to_response()
    current = session()
    outcome = await analysis.start_analysis(current, request(), {"issue_ref": "661332"})
    assert not outcome.success and outcome.data["status_code"] == 503
    assert current["active_run"] is None and current["status"] == "idle"
    assert current["session_id"] not in session_registry._agent_monitor_tasks


@pytest.mark.asyncio
@pytest.mark.parametrize("dispatch", ["confirmed", "action", "rules"])
async def test_chat_dispatch_keeps_polling_the_background_analysis(environment, monkeypatch, dispatch):
    from features.assistant import api, intent

    submit, read = environment
    gate = asyncio.Event()

    async def wait(*args):
        await gate.wait()
        return status("completed", report="本次分析结果")

    read.side_effect = wait
    current = session()
    params = {"issue_ref": "661332"}
    if dispatch == "confirmed":
        current["pending_plan"] = {"type": "generic_action", "intent": {
            "tool_name": analysis.START_TOOL, "params": params, "category": "redmine",
        }}
    elif dispatch == "rules":
        monkeypatch.setenv("GMS_ASSISTANT_KKAGENT_ENABLED", "0")
        monkeypatch.setattr(intent, "resolve", lambda *_: SimpleNamespace(
            tool_name=analysis.START_TOOL, confidence=1, params=params,
            tool=registry.get(analysis.START_TOOL), is_run_test=False, needs_confirm=False,
        ))
    monkeypatch.setattr(api, "cleanup_due", lambda: False)
    monkeypatch.setattr(api, "get_client_id_from_request", lambda req: "browser")
    response = await api.agent_chat(request(), api.AgentChatRequest(
        session_id=current["session_id"], message="分析工单661332", execute=dispatch == "confirmed",
        action=analysis.START_TOOL if dispatch == "action" else None, params=params,
    ))
    assert json.loads(response.body)["data"]["session"]["status"] == "monitoring"
    assert current["pending_plan"] is None and submit.await_count == 1
    gate.set()
    await asyncio.wait_for(session_registry._agent_monitor_tasks[current["session_id"]], 2)


@pytest.mark.asyncio
async def test_concurrent_submissions_are_rejected_before_enqueueing_twice(environment):
    submit, _ = environment
    entered, release = asyncio.Event(), asyncio.Event()
    acknowledgement = submit.return_value

    async def enqueue(*args):
        entered.set()
        await release.wait()
        return acknowledgement

    submit.side_effect = enqueue
    current = session()
    first = asyncio.create_task(analysis.start_analysis(current, request(), {"issue_ref": "661332"}))
    try:
        await entered.wait()
        duplicate = await analysis.start_analysis(current, request(), {"issue_ref": "661332"})
        assert not duplicate.success and duplicate.data["status_code"] == 409
        assert submit.await_count == 1
    finally:
        release.set()
        outcome = await asyncio.wait_for(first, 2)
    assert outcome.success and "_redmine_submitting" not in current
    task = session_registry._agent_monitor_tasks.get(current["session_id"])
    if task:
        await asyncio.wait_for(task, 2)


@pytest.mark.asyncio
async def test_query_excludes_stale_or_foreign_run_results(environment):
    _, read = environment
    read.return_value = status("running", report="旧结果", previous="历史报告")
    outcome = await analysis.query_analysis(session(), request(), {"run_id": "run-1"})
    assert "旧结果" not in json.dumps(outcome.to_dict(), ensure_ascii=False)
    assert "历史报告" not in json.dumps(outcome.to_dict(), ensure_ascii=False)
    read.return_value = status("completed", report="错误任务", run_id="run-2")
    outcome = await analysis.query_analysis(session(), request(), {"run_id": "run-1"})
    assert not outcome.success and outcome.data["status_code"] == 502


@pytest.mark.asyncio
async def test_model_turn_submits_analysis_without_waiting_or_calling_report_parser(environment, monkeypatch):
    submit, read = environment
    gate = asyncio.Event()

    async def wait(*args):
        await gate.wait()
        return status("completed", report="基于日志的分析")

    read.side_effect = wait
    monkeypatch.setenv("GMS_ASSISTANT_KKAGENT_ENABLED", "1")
    monkeypatch.setattr(project_agent.kkagent_bridge, "availability", lambda: {"available": True})
    model = AsyncMock(return_value=BridgeTurnResult(ok=True, text=json.dumps({
        "type": "call", "tool": analysis.START_TOOL,
        "params": {"issue_ref": "https://redmine.example.test/issues/661332"},
    })))
    monkeypatch.setattr(project_agent.kkagent_bridge, "run_turn", model)
    current = session()
    await project_agent.handle_project_turn(current, request(), SimpleNamespace(
        message="分析 https://redmine.example.test/issues/661332", action=None, params={}))
    assert submit.await_count == 1 and model.await_count == 1
    assert current["status"] == "monitoring"
    assert analysis.START_TOOL in model.await_args.kwargs["context"]
    gate.set()
    await asyncio.wait_for(session_registry._agent_monitor_tasks[current["session_id"]], 2)


@pytest.mark.asyncio
async def test_anchor_resumes_run_and_retains_conversation(environment, monkeypatch):
    from features.assistant import api

    _, read = environment
    current = session()
    _append_message(current, "user", "原始工单请求")
    gate = asyncio.Event()

    async def pending(*args):
        await gate.wait()
        return status("pending")

    read.side_effect = pending
    await analysis.start_analysis(current, request(), {"issue_ref": "661332"})
    sid = current["session_id"]
    task = session_registry._agent_monitor_tasks[sid]
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    session_registry._agent_monitor_tasks.pop(sid, None)
    session_registry._agent_sessions.pop(sid)
    assert session_registry.restore_session(sid, "other-browser", "other-owner") is None
    read.side_effect = None
    read.return_value = status("completed", report="恢复后的本次结果")
    monkeypatch.setattr(api, "get_client_id_from_request", lambda req: "browser-new")
    await api.get_agent_session(sid, request())
    await asyncio.wait_for(session_registry._agent_monitor_tasks[sid], 2)
    restored = session_registry._agent_sessions[sid]
    transcript = json.dumps(restored["messages"], ensure_ascii=False)
    assert "原始工单请求" in transcript and transcript.count("恢复后的本次结果") == 1
    assert not any(step["status"] == "running" for step in restored["steps"])
    await api.get_agent_session(sid, request())
    assert json.dumps(restored["messages"], ensure_ascii=False).count("恢复后的本次结果") == 1


@pytest.mark.asyncio
async def test_old_monitor_cannot_finish_replacement_run(environment):
    _, read = environment
    entered, release = asyncio.Event(), asyncio.Event()

    async def wait(*args):
        entered.set()
        await release.wait()
        return status("completed", report="旧监控结果")

    read.side_effect = wait
    current = session()
    await analysis.start_analysis(current, request(), {"issue_ref": "661332"})
    task = session_registry._agent_monitor_tasks[current["session_id"]]
    await entered.wait()
    replacement = {"redmine_run_id": "run-new", "redmine_issue_id": 661333, "monitor_token": "replacement"}
    current["active_run"] = replacement
    release.set()
    await asyncio.wait_for(task, 2)
    assert current["active_run"] is replacement
    assert "旧监控结果" not in json.dumps(current["messages"], ensure_ascii=False)


@pytest.mark.asyncio
async def test_cancel_keeps_a_replacement_registered_after_the_observed_token(environment, monkeypatch):
    from features.assistant import api

    current = session()
    current["status"] = "monitoring"
    current["active_run"] = {
        "monitor_token": "old", "cluster_job_id": "old-job", "redmine_run_id": "run-1",
    }
    replacement = {"monitor_token": "new", "cluster_job_id": "new-job"}

    def swap(_session_id):
        current["active_run"] = replacement

    monkeypatch.setattr(api, "get_client_id_from_request", lambda req: "browser")
    monkeypatch.setattr(api, "cancel_monitor_task", swap)
    await api.cancel_agent_session(current["session_id"], request())
    assert current["active_run"] is replacement
    assert current["status"] == "monitoring"


@pytest.mark.asyncio
async def test_cancel_only_stops_tracking_and_retains_run_for_followup(environment, monkeypatch):
    from features.assistant import api

    submit, read = environment
    gate = asyncio.Event()

    async def pending(*args):
        await gate.wait()
        return status("pending")

    read.side_effect = pending
    current = session()
    await analysis.start_analysis(current, request(), {"issue_ref": "661332"})
    task = session_registry._agent_monitor_tasks[current["session_id"]]
    monkeypatch.setattr(api, "get_client_id_from_request", lambda req: "browser")
    await api.cancel_agent_session(current["session_id"], request())
    await asyncio.gather(task, return_exceptions=True)
    assert current["status"] == "cancelled" and current["active_run"] is None
    assert submit.await_count == 1
    assert "后台任务仍可" in current["messages"][-1]["content"]
    assert "run-1" in project_agent._context(current, [])


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage,label", [("timeout", "分析失败"), ("claim_review_failed", "报告结论复核未通过")])
async def test_failed_run_does_not_deliver_previous_report(environment, failure_stage, label):
    _, read = environment
    payload = status("failed", report="旧结果", issue_state="failed", previous="历史报告")
    payload["data"]["issues"][0]["ai_execution"] = {"failure_stage": failure_stage}
    read.return_value = payload
    current = session()
    await analysis.start_analysis(current, request(), {"issue_ref": "661332"})
    await asyncio.wait_for(session_registry._agent_monitor_tasks[current["session_id"]], 2)
    assert label in current["messages"][-1]["content"]
    assert "旧结果" not in current["messages"][-1]["content"]
    assert current["steps"][-1]["status"] == "warning"


@pytest.mark.asyncio
async def test_monitor_timeout_does_not_resubmit_or_cancel_analysis(environment, monkeypatch):
    submit, read = environment
    monkeypatch.setattr(analysis, "MAX_TRACKING_SECONDS", 0)
    current = session()
    await analysis.start_analysis(current, request(), {"issue_ref": "661332"})
    await asyncio.wait_for(session_registry._agent_monitor_tasks[current["session_id"]], 2)
    assert submit.await_count == 1
    read.assert_not_awaited()
    assert current["status"] == "idle"
    assert "等待超时" in current["steps"][-1]["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("error, attempts", [(ApiError.not_found("分析任务不存在。"), 1),
                                          (ApiError.dependency_unavailable("依赖暂不可用。"), 3)])
async def test_monitor_read_failure_preserves_run_without_resubmission(environment, error, attempts):
    submit, read = environment
    read.return_value = error.to_response()
    current = session()
    await analysis.start_analysis(current, request(), {"issue_ref": "661332"})
    await asyncio.wait_for(session_registry._agent_monitor_tasks[current["session_id"]], 2)
    assert read.await_count == attempts and submit.await_count == 1
    assert current["status"] == "idle" and current["active_run"] is None
    assert "无法继续跟踪" in current["messages"][-1]["content"]
    assert "run-1" in project_agent._context(current, [])


@pytest.mark.asyncio
@pytest.mark.parametrize("params", [
    {"issue_ref": "661332", "output_style": "summary"},
    {"issue_ref": "661332", "worker_id": "foreign-worker"},
    None,
])
async def test_invalid_submission_reports_not_submitted_and_parameters_to_correct(environment, params):
    submit, _ = environment
    current = session()
    outcome = await analysis.start_analysis(current, request(), params)
    assert not outcome.success and outcome.data["status_code"] == 400
    assert "任务尚未提交" in outcome.formatted_text
    action = outcome.data["next_actions"][0]
    assert action["allowed_parameters"] == ["analysis_hint", "analysis_mode", "issue_ref"]
    submit.assert_not_awaited()
    assert current["active_run"] is None
    assert current["session_id"] not in session_registry._agent_monitor_tasks


@pytest.mark.asyncio
async def test_model_corrects_extra_redmine_parameters_before_dispatch(environment, monkeypatch):
    submit, _ = environment
    monkeypatch.setenv("GMS_ASSISTANT_KKAGENT_ENABLED", "1")
    monkeypatch.setattr(project_agent.kkagent_bridge, "availability", lambda: {"available": True})
    reference = "https://redmine.example.test/issues/661332"
    bad = {"type": "call", "tool": analysis.START_TOOL,
           "params": {"issue_ref": reference, "analysis_hint": "检查日志末尾", "output_style": "summary"}}
    good = {"type": "call", "tool": analysis.START_TOOL,
            "params": {"issue_ref": reference, "analysis_hint": "检查日志末尾"}}

    async def turn(*args, **kwargs):
        if turn.calls == 0:
            assert submit.await_count == 0
            assert "tool_contracts" in kwargs["context"]
            value = bad
        else:
            assert submit.await_count == 0
            context = json.loads(kwargs["context"])
            correction = context["observations"][-1]
            assert correction["unexpected_parameters"] == ["output_style"]
            assert correction["tool_schema"]["name"] == analysis.START_TOOL
            value = good
        turn.calls += 1
        return BridgeTurnResult(ok=True, text=json.dumps(value))

    turn.calls = 0
    monkeypatch.setattr(project_agent.kkagent_bridge, "run_turn", turn)
    current, req = session(), request()
    await project_agent.handle_project_turn(current, req, SimpleNamespace(
        message=f"分析 {reference}，检查日志末尾", action=None, params={},
    ))
    assert turn.calls == 2 and submit.await_count == 1
    assert submit.await_args.args == (req, reference, "incremental", "检查日志末尾")
    assert not any(step["status"] == "warning" for step in current["steps"])
    await asyncio.wait_for(session_registry._agent_monitor_tasks[current["session_id"]], 2)


@pytest.mark.asyncio
async def test_recovery_clears_after_first_successful_read_without_finishing_run(environment, monkeypatch):
    from features.assistant.session_log import RECOVERY_STEP_TITLE, begin_monitor_recovery

    _submit, read = environment
    monkeypatch.setattr(analysis, "POLL_SECONDS", 0.01)
    first_poll = asyncio.Event()
    finish_backend = asyncio.Event()

    async def poll(*_args):
        first_poll.set()
        return (status("completed", report="本次工单分析证据")
                if finish_backend.is_set() else status("running"))

    read.side_effect = poll
    current, req = session(), request()
    await analysis.start_analysis(current, req, {"issue_ref": "661332"})
    active = current["active_run"]
    original_id = active["redmine_step_id"]
    original_start = current["steps"][-1]["started_at"]
    begin_monitor_recovery(current, active)
    begin_monitor_recovery(current, active)
    assert active["monitor_recovering"] is True
    assert active["monitor_step_id"] == original_id
    assert len(current["steps"]) == 2
    await asyncio.wait_for(first_poll.wait(), 2)
    await asyncio.sleep(0.03)
    assert "monitor_recovering" not in active
    assert not any(s["title"] == RECOVERY_STEP_TITLE for s in current["steps"])
    assert current["steps"][-1]["id"] == original_id
    assert current["steps"][-1]["started_at"] == original_start
    assert any(s["title"] == "Redmine #661332 分析" and s["status"] == "running"
               for s in current["steps"])
    finish_backend.set()
    await asyncio.wait_for(session_registry._agent_monitor_tasks[current["session_id"]], 2)
    assert not any(s["title"] in {RECOVERY_STEP_TITLE, "会话已恢复"}
                   for s in current["steps"])
    assert any(s["title"] == "Redmine #661332 分析" and s["status"] == "done"
               for s in current["steps"])


@pytest.mark.asyncio
async def test_repeated_restarts_deduplicate_old_recovery_steps(environment, monkeypatch):
    from features.assistant import api
    from features.assistant.session_log import RECOVERY_STEP_TITLE, begin_monitor_recovery

    _submit, read = environment
    monkeypatch.setattr(analysis, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(api, "get_client_id_from_request", lambda _req: "browser")
    finish_backend = asyncio.Event()

    async def poll(*_args):
        return (status("completed", report="恢复后的结论")
                if finish_backend.is_set() else status("running"))

    read.side_effect = poll
    current, req = session(), request()
    await analysis.start_analysis(current, req, {"issue_ref": "661332"})
    sid = current["session_id"]
    active = current["active_run"]
    for _ in range(4):
        _append_step(current, "会话已恢复", "done", "已重新关联后台任务监控。")
    active.pop("recovery_step_id", None)  # Legacy code did not retain it.
    begin_monitor_recovery(current, active)
    assert not any(s["title"] in {RECOVERY_STEP_TITLE, "会话已恢复"}
                   for s in current["steps"])
    original_id = active["redmine_step_id"]
    assert active["monitor_step_id"] == original_id
    anchor = session_store.load_anchors()[sid]["active_run"]
    assert anchor["redmine_step_id"] == original_id
    assert "monitor_recovering" not in anchor and "recovery_step_id" not in anchor

    for _ in range(2):
        task = session_registry._agent_monitor_tasks[sid]
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        session_registry._agent_monitor_tasks.pop(sid, None)
        session_registry._agent_sessions.pop(sid, None)
        await api.get_agent_session(sid, req)
        restored = session_registry._agent_sessions[sid]
        assert not any(s["title"] in {RECOVERY_STEP_TITLE, "会话已恢复"}
                       for s in restored["steps"])
        assert restored["active_run"]["monitor_step_id"] == original_id
        assert restored["active_run"]["monitor_recovering"] is True
        assert restored["steps"][-1]["id"] == original_id
        assert restored["steps"][-1]["status"] == "running"

    finish_backend.set()
    await asyncio.wait_for(session_registry._agent_monitor_tasks[sid], 2)
    restored = session_registry._agent_sessions[sid]
    assert restored["active_run"] is None
    assert not any(s["title"] in {RECOVERY_STEP_TITLE, "会话已恢复"}
                   for s in restored["steps"])
    disk = session_store.load_transcript(sid)
    assert disk and not any(s["title"] in {RECOVERY_STEP_TITLE, "会话已恢复"}
                            for s in disk["steps"])
