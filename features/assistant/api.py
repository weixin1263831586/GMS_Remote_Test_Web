"""Conversation Agent router for guided GMS Remote Test workflows."""

import asyncio
import logging
import re
import uuid
from typing import Any, Literal

from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from features.assistant.context import record_user_message, update_context
from features.assistant.executor import executor
from features.assistant.knowledge_turn import is_read_only_knowledge, run_knowledge_turn
from features.assistant.plain_test_submission import (
    execute_plain_test_plan as _execute_plain_test_plan,
)
from features.assistant.plan_submission import submit_pending_plan_once
from features.assistant.policy_turn import (
    append_policy_reply,
    comparison_target,
    is_policy_comparison,
    session_policy_followup,
)
from features.assistant.response import (
    WEBAPP_PAGES,
    generate_capability_overview,
    generate_clarification,
    generate_page_overview,
    page_quick_actions,
)
from features.assistant.response import (
    generate as gen_response,
)
from features.assistant.session_log import (
    _append_message,
    _append_step,
    _format_params,
    begin_monitor_recovery,
    clear_legacy_monitor_steps,
)
from features.assistant.session_log import jsonable as _jsonable
from features.assistant.session_log import session_payload as _session_payload
from features.assistant.session_registry import (
    AgentRequestShim,
    _agent_monitor_tasks,
    _agent_sessions,
    _session_directory,
    cancel_monitor_task,
    cleanup_due,
    delete_session,
    session_owned_by,
    start_monitor_task,
)
from features.assistant.session_registry import (
    _restore_session_from_transcript as _restore_session_from_transcript,
)
from features.assistant.session_registry import (
    _session_directory_entry as _session_directory_entry,
)
from features.assistant.session_registry import (
    cleanup_sessions as _cleanup_sessions,
)
from features.assistant.session_registry import (
    expired_session_payload as _expired_session_payload,
)
from features.assistant.session_registry import (
    finish_run_state as _finish_run_state,
)
from features.assistant.session_registry import (
    get_or_create_session as _get_or_create_session,
)
from features.assistant.session_registry import (
    restore_session as _restore_session,
)
from features.assistant.test_runs import _monitor_agent_run
from features.assistant.tools import registry
from features.assistant.workflow_draft import (
    build_workflow_draft,
    detect_composite_intent,
    draft_blocks,
    extract_workflow_entities,
    summarize_draft,
    workflow_stage_label,
)
from features.assistant.workflow_execution import (
    WORKFLOW_PLAN_TYPE as _WORKFLOW_PLAN_TYPE,
)
from features.assistant.workflow_execution import (
    discard_stale_pending_plan as _discard_stale_pending_plan,
)
from features.assistant.workflow_execution import (
    execute_workflow_plan as _execute_workflow_plan,
)
from features.assistant.workflow_execution import (
    handle_workflow_plan_message as _handle_workflow_plan_message,
)
from features.assistant.workflow_execution import (
    is_workflow_confirm_message as _is_workflow_confirm_message,
)
from features.assistant.workflow_execution import (
    refresh_workflow_preflight as _refresh_workflow_preflight,
)
from features.assistant.workflow_execution import (
    wants_message_execution as _wants_message_execution,
)
from features.assistant.workspace import (
    _apply_workspace_tool_params,
    _extract_device_count,
    _missing_required_params,
    _normalize_workspace_context,
    _request_missing_params,
)
from features.auth import principal_actor_id, require_human_principal_when_auth_required
from features.users import get_client_id_from_request, owner_id_from_request
from foundation.observability.timestamps import utc_iso_seconds_offset
from foundation.web.error_model import ApiError
from foundation.web.responses import error_response, success_response


logger = logging.getLogger(__name__)
router = APIRouter()


def _chat_actor(request: Request, owner_id: str) -> str:
    try:
        return principal_actor_id(request)
    except HTTPException:
        return owner_id


def _finish_agent_chat(session):
    """Close a request-owned turn, then return the session payload."""
    from features.assistant.turn_task import release_assistant_turn

    status = session.get("status")
    if status == "cancelled":
        outcome = "cancelled"
    elif status == "error":
        outcome = "failed"
    else:
        outcome = "completed"
    release_assistant_turn(str(session.get("session_id") or ""), outcome, owner="request")
    return success_response({"session": _session_payload(session)}, "Agent updated")


def _queue_plain_test_plan(
    session: dict[str, Any], params: dict[str, Any], workspace: dict[str, Any],
    message: str,
) -> None:
    """Build one confirmed ATS-backed test plan for chat or explicit actions."""
    from features.assistant.plan_context import (
        _select_devices,
        _select_suite,
        build_test_plan,
        summarize_test_plan,
    )

    intent = dict(params or {})
    intent["device_count"] = len(intent.get("devices") or []) or _extract_device_count(message)
    selection = dict(workspace)
    if intent.get("worker_id"):
        selection["worker_id"] = intent["worker_id"]
    if intent.get("test_suite"):
        selection["suite_path"] = intent["test_suite"]
    devices, details = _select_devices(intent, selection)
    suite = _select_suite(intent, selection)
    plan = build_test_plan(intent, devices, details, suite, selection)
    session["pending_plan"] = plan
    session["status"] = "planning"
    _append_step(session, "生成测试计划", "done", "已根据设备与测试套件生成 ATS 执行计划", {"plan": plan})
    _append_message(session, "assistant", summarize_test_plan(plan), kind="plan", data={"plan": plan})


class AgentChatRequest(BaseModel):
    """Request body for Agent chat messages."""

    message: str = Field(default="", max_length=4000)
    session_id: str | None = None
    execute: bool = False
    action: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    workspace_context: dict[str, Any] = Field(default_factory=dict)
    images: list[str] = Field(default_factory=list)


class AnswerFeedbackRequest(BaseModel):
    reason: Literal["wrong_source", "missing_evidence", "wrong_scope", "wrong_value", "wrong_diagnosis"]


class _AssistantTurnSlots:
    """Bound concurrent AI assistant turns per owner and globally."""

    def __init__(self) -> None:
        import threading

        self._lock = threading.Lock()
        self._by_owner: dict[str, int] = {}
        self._total = 0

    @staticmethod
    def _limits() -> tuple[int, int]:
        from foundation.config.runtime_env import env_get

        def _parse(name: str, default: int) -> int:
            raw = str(env_get(name, str(default)) or str(default)).strip()
            try:
                val = int(raw)
            except ValueError:
                return default
            return max(1, val)

        return (
            _parse("GMS_ASSISTANT_MAX_CONCURRENT_PER_USER", 2),
            _parse("GMS_ASSISTANT_MAX_CONCURRENT_GLOBAL", 12),
        )

    def acquire(self, owner_id: str) -> str | None:
        per_user, global_cap = self._limits()
        key = owner_id or "anonymous"
        with self._lock:
            current = self._by_owner.get(key, 0)
            if current >= per_user:
                return f"当前账号同时进行中的 AI 对话已达上限（{per_user}），请等待上一轮完成"
            if self._total >= global_cap:
                return f"系统 AI 对话并发已达上限（{global_cap}），请稍后重试"
            self._by_owner[key] = current + 1
            self._total += 1
        return None

    def release(self, owner_id: str) -> None:
        key = owner_id or "anonymous"
        with self._lock:
            current = self._by_owner.get(key, 0)
            if current <= 1:
                self._by_owner.pop(key, None)
            else:
                self._by_owner[key] = current - 1
            self._total = max(0, self._total - 1)


_assistant_turn_slots = _AssistantTurnSlots()


@router.post("/api/agent/chat")
async def agent_chat(request: Request, req: AgentChatRequest = Body(...)):
    """Chat with the local GMS workflow Agent."""
    require_human_principal_when_auth_required(request)
    if cleanup_due():
        await _cleanup_sessions()
    message = (req.message or "").strip()
    if not message and not req.images:
        return error_response("Message cannot be empty", 400)
    if req.images:
        if req.execute or req.action:
            return error_response("图片仅支持发送分析，不支持直接执行操作", 400)
        if not message:
            message = "请分析图片内容。"
        if len(req.images) > 3:
            return error_response("每次最多发送 3 张图片", 400)

    client_id = get_client_id_from_request(request)
    owner_id = owner_id_from_request(request)
    session = await _get_or_create_session(req.session_id, client_id, owner_id)
    if session.get("agent_image_busy"):
        return error_response("本轮图片分析尚未完成", 409)
    quota_error = _assistant_turn_slots.acquire(owner_id)
    if quota_error:
        return error_response(quota_error, 429)
    from features.assistant.turn_task import (
        release_assistant_turn,
        start_assistant_turn,
        turn_owner,
    )

    slot_bound_to_turn = False
    slot_released = False

    def _release_slot_once() -> None:
        nonlocal slot_released
        if not slot_released:
            slot_released = True
            _assistant_turn_slots.release(owner_id)

    try:
        start_assistant_turn(
            session,
            _chat_actor(request, owner_id),
            on_close=_release_slot_once,
        )
        slot_bound_to_turn = True
        return await _run_agent_chat(request, req, session, message)
    except BaseException:
        # Includes cancellation of the HTTP coroutine. A handed-off model
        # loop retains its own execution; a request failure must not leave
        # the request-owned task permanently running or mask the exception.
        if slot_bound_to_turn:
            try:
                release_assistant_turn(session["session_id"], "failed", owner="request")
            except Exception:
                logger.exception("Failed to close interrupted assistant request")
        raise
    finally:
        if not slot_bound_to_turn:
            _release_slot_once()
        elif turn_owner(session["session_id"]) == "request":
            release_assistant_turn(session["session_id"], "completed", owner="request")


async def _run_agent_chat(request: Request, req: AgentChatRequest, session: dict, message: str):
    """Execute only after the request has acquired its turn."""
    if req.images:
        from features.assistant.image_input import analyze_image_turn
        from features.assistant.turn_task import release_assistant_turn

        response = await analyze_image_turn(session, message, req.images)
        release_assistant_turn(
            session["session_id"],
            "failed" if getattr(response, "status_code", 200) >= 400 else "completed",
            owner="request",
        )
        return response
    if req.workspace_context:
        supplied_workspace = _normalize_workspace_context(req.workspace_context)
        session["workspace_context"] = {
            **(session.get("workspace_context") or {}),
            **supplied_workspace,
        }
    workspace = session.get("workspace_context") or _normalize_workspace_context({})
    _append_message(session, "user", message)
    record_user_message(session, message)

    # --- 0. WorkflowDraft 待确认计划：显式 plan 操作（重新规划/取消/状态）---
    workflow_pending = session.get("pending_plan")
    workflow_action_map = {
        "workflow_replan": "重新规划",
        "workflow_cancel": "取消计划",
        "workflow_status": "计划状态",
    }
    if (
        workflow_pending
        and workflow_pending.get("type") == _WORKFLOW_PLAN_TYPE
        and not _wants_message_execution(req, message)
    ):
        if req.action in workflow_action_map:
            await _handle_workflow_plan_message(
                session, workflow_action_map[req.action], workflow_pending, request
            )
            return _finish_agent_chat(session)
        # 确认执行类消息直接放行到第 1 段确认链；其余先尝试计划修改。
        if not _is_workflow_confirm_message(message):
            handled = await _handle_workflow_plan_message(session, message, workflow_pending, request)
            if handled:
                return _finish_agent_chat(session)

    # --- 1. Check pending plan confirmation ---
    pending_plan = session.get("pending_plan")
    wants_execute = req.execute or _is_workflow_confirm_message(message)
    if wants_execute and (session.get("agent_thinking") or session.get("status") == "thinking"):
        _append_message(session, "assistant", "Agent 正在规划，请等待当前计划生成后再确认执行。")
        return _finish_agent_chat(session)
    if pending_plan and wants_execute:
        if pending_plan.get("type") == "generic_action":
            intent_data = pending_plan.get("intent")

            if isinstance(intent_data, dict):
                tool_name = intent_data.get("tool_name", "")
                params = _apply_workspace_tool_params(
                    tool_name, intent_data.get("params", {}), workspace
                )
                category = intent_data.get("category", "")
            else:
                tool_name = getattr(intent_data, "tool_name", "")
                params = _apply_workspace_tool_params(
                    tool_name, getattr(intent_data, "params", {}), workspace
                )
                category = ""
            tool = registry.get(tool_name)
            missing = _missing_required_params(tool, params)
            if missing:
                _request_missing_params(session, missing)
                return _finish_agent_chat(session)
            from features.assistant.project_agent import execute_confirmed_tool

            submitted, repeat_hint = await submit_pending_plan_once(
                pending_plan, lambda _plan: execute_confirmed_tool(session, request, tool_name, params))
            if submitted is None:
                _append_message(session, "assistant", repeat_hint)
                return _finish_agent_chat(session)
            tool_result = submitted["outcome"]

            update_context(
                session, tool_name=tool_result.tool_name,
                category=category or (tool.category if tool else ""),
                entities=tool_result.entities,
                result_summary=tool_result.formatted_text[:200] if tool_result.formatted_text else "",
            )

            resp = gen_response(tool_result)
            _append_message(session, "assistant", resp.content, kind=resp.kind, data=resp.to_message_data(), private_params=params)
            session["pending_plan"] = None
            active_run = session.get("active_run") or {}
            session["status"] = (
                "monitoring"
                if active_run.get("redmine_run_id") or active_run.get("automation_run_id")
                else "idle"
            )
        elif pending_plan.get("type") == "test_execution":
            # 确认提交状态机在 test_runs：同一计划只提交一次。
            result, repeat_hint = await submit_pending_plan_once(
                pending_plan,
                lambda _plan: _execute_plain_test_plan(session, request, _plan))
            if result is None:
                _append_message(session, "assistant", repeat_hint)
            elif not result.get("success"):
                _append_message(session, "assistant", f"执行失败：{result.get('error') or result.get('message')}")
        elif pending_plan.get("type") == _WORKFLOW_PLAN_TYPE:
            # 阻塞未解除时禁用执行，明确告知原因；不再出现“不能执行”
            # 与“确认后启动”并存。确认时重刷新预检以带上创建者权限状态
            # （提权可能发生在计划生成之后）。
            if not pending_plan.get("submit_state"):
                pending_plan["preflight"] = _refresh_workflow_preflight(
                    session, pending_plan.get("draft") or {}, request=request
                )
            preflight = pending_plan.get("preflight") or {}
            if not preflight.get("ready"):
                blocks = preflight.get("blocks") or draft_blocks(pending_plan.get("draft") or {})
                reasons = "\n".join(f"- {item.get('reason') or item.get('stage')}" for item in blocks) or "- 计划预检未通过"
                _append_message(
                    session, "assistant",
                    "当前工作流存在阻塞项，暂不能执行：\n" + reasons +
                    "\n解决后输入“重新规划”刷新预检。",
                    kind="plan",
                )
            else:
                result, repeat_hint = await submit_pending_plan_once(
                    pending_plan,
                    lambda _plan: _execute_workflow_plan(
                        session, request, pending_plan.get("draft") or {}))
                if result is None:
                    _append_message(session, "assistant", repeat_hint)
                elif not result.get("success"):
                    _append_message(session, "assistant", f"执行失败：{result.get('error') or result.get('message')}")
        else:
            session["pending_plan"] = None
            session["status"] = "idle"
            _append_message(session, "assistant", "待执行计划格式已失效，请重新发起操作。")
        return _finish_agent_chat(session)

    # Restricted shared scan content is displayed only through a human-authorized API.
    # Keep the query, not the retrieved policy body, in the durable transcript.
    if not req.action and not req.execute and not session.get("agent_thinking") and session.get("status") != "thinking":
        from features.gms import policy_lookup_target

        target, compare = session_policy_followup(session, message)
        if not target:
            compare = is_policy_comparison(message)
            target = comparison_target(message) if compare else policy_lookup_target(message)
        if target:
            await append_policy_reply(session, request, message, target, execute=executor.execute, compare=compare)
            return _finish_agent_chat(session)

    # Model-led discovery covers the project tool catalog; rules remain a fallback.
    if not req.action or req.action in {"agent_choices", "agent_retry"}:
        from features.assistant.project_agent import start_project_turn

        if await start_project_turn(session, request, req):
            return _finish_agent_chat(session)
        if not req.action and not req.execute:
            from features.gms import is_partner_policy_question, policy_topic_target

            compare = is_policy_comparison(message)
            if (compare or is_partner_policy_question(message)) and (target := policy_topic_target(message, message)):
                await append_policy_reply(session, request, message, target, execute=executor.execute, compare=compare)
                return _finish_agent_chat(session)
            if is_read_only_knowledge(message):
                if not await run_knowledge_turn(session, request, req, execute=executor.execute, infer=None):
                    _append_message(session, "assistant", "暂未找到足以确认答案的原文。可补充技术术语、Android 版本或文档名称。")
                return _finish_agent_chat(session)

    # --- 2. Resolve intent through multi-stage router ---
    from features.assistant.intent import resolve as resolve_intent

    # --- 1b. 复合工作流：烧写/AOA/测试 ≥2 类意图 → WorkflowDraft ---
    # 一句话生成完整多阶段计划；执行仍走 automation 状态机。
    if detect_composite_intent(message):
        entities = extract_workflow_entities(message)
        test_requested = bool(
            entities.get("test_type")
            or entities.get("test_module")
            or re.search(r"测试|test|跑", message, re.IGNORECASE)
        )
        if not test_requested:
            entities["flash_only"] = True
        # 约束冻结与 kkagent 路径（project_agent._make_workflow）同源同义：
        # 本轮显式给出 > 上一轮冻结值；作用域绑定未提交计划（取消/提交
        # 执行时由 workflow_execution 清空）。两条后端建计划路径必须保持
        # 一致的生命周期，否则回退路径会静默丢失/复活约束。
        from features.assistant.workflow_draft import (
            constraint_conflicts,
            freeze_user_constraints,
        )
        constraints = freeze_user_constraints(
            entities, session.get("workflow_user_constraints")
        )
        session["workflow_user_constraints"] = constraints
        conflicts = constraint_conflicts(entities, constraints)
        if conflicts:
            session["status"] = "idle"
            _append_message(
                session, "assistant",
                "与用户已明确的要求冲突：" + "；".join(conflicts),
            )
            return _finish_agent_chat(session)
        draft = build_workflow_draft(entities, workspace)
        draft["user_constraints"] = constraints
        draft["operation_id"] = str(uuid.uuid4())
        preflight = _refresh_workflow_preflight(session, draft, request=request)
        session["pending_plan"] = {
            "type": _WORKFLOW_PLAN_TYPE,
            "draft": draft,
            "preflight": preflight,
            "intent": {"tool_name": "workflow_draft", "params": entities, "category": "workflow"},
        }
        session["status"] = "planning"
        _append_step(
            session, "生成工作流计划", "done",
            f"已解析为 {workflow_stage_label(draft)} 多阶段工作流",
            {"plan": draft, "preflight": preflight},
        )
        _append_message(
            session, "assistant", summarize_draft(draft, preflight),
            kind="plan",
            data={"plan": {"type": _WORKFLOW_PLAN_TYPE, "draft": draft, "preflight": preflight}},
        )
        return _finish_agent_chat(session)

    if req.action:
        # Legacy clients may submit test_start as an explicit action. They
        # receive the same confirmation plan; never dispatch the HTTP route.
        if req.action == "test_start":
            _queue_plain_test_plan(session, _jsonable(req.params or {}), workspace, message)
            return _finish_agent_chat(session)
        tool = registry.get(req.action)
        if not tool:
            _append_message(session, "assistant", f"未知操作：{req.action}")
            session["status"] = "idle"
            return _finish_agent_chat(session)

        params = _apply_workspace_tool_params(
            tool.name, _jsonable(req.params or {}), workspace
        )
        missing = _missing_required_params(tool, params)
        if missing:
            _request_missing_params(session, missing)
            return _finish_agent_chat(session)
        if tool.requires_confirm and not req.execute:
            session["pending_plan"] = {
                "intent": {"tool_name": tool.name, "params": params, "category": tool.category},
                "type": "generic_action",
            }
            session["status"] = "planning"
            _append_message(
                session,
                "assistant",
                "此操作需要确认：**" + tool.display_name + "**\n\n"
                "参数：" + _format_params(params) + "\n\n"
                "输入\"确认执行\"或点击执行按钮后启动。",
                kind="plan",
                data={"plan": {"tool_name": tool.name, "params": params, "type": "generic_action"}},
            )
            return _finish_agent_chat(session)

        tool_result = await executor.execute(session, request, tool.name, params)
        update_context(
            session,
            tool_name=tool_result.tool_name,
            category=tool.category,
            entities=tool_result.entities,
            result_summary=tool_result.formatted_text[:200] if tool_result.formatted_text else "",
        )
        resp = gen_response(tool_result)
        _append_message(session, "assistant", resp.content, kind=resp.kind, data=resp.to_message_data(), private_params=params)
        if not _discard_stale_pending_plan(session):
            active_run = session.get("active_run") or {}
            session["status"] = (
                "monitoring"
                if active_run.get("redmine_run_id") or active_run.get("automation_run_id")
                else "idle"
            )
        return _finish_agent_chat(session)

    intent = resolve_intent(message, session)

    # --- 2a. Low confidence: ask for clarification ---
    if not intent.tool_name or intent.confidence < 0.3:
        scored = registry.find(message, top_k=3, min_score=0.5)
        if scored:
            suggestions = [
                {"label": s.tool.display_name, "action": s.tool.name, "description": s.tool.description}
                for s in scored[:3]
            ]
            resp = generate_clarification(suggestions)
            _append_message(session, "assistant", resp.content, kind=resp.kind, data=resp.to_message_data())
        else:
            _append_message(session, "assistant", generate_capability_overview(), data={"page": "agent"})
        # 未识别消息不再清空待确认的工作流计划：草案保留在会话中，
        # 用户仍可“重新规划/取消计划”。
        if not _discard_stale_pending_plan(session):
            session["status"] = "idle"
        return _finish_agent_chat(session)

    # --- 2b. Capabilities: special handling ---
    if intent.tool_name == "agent_capabilities":
        text = generate_capability_overview()
        _append_message(session, "assistant", text, data={"page": "agent"})
        session["status"] = "idle"
        session["pending_plan"] = None
        return _finish_agent_chat(session)

    if intent.tool_name == "page_overview":
        _append_message(
            session,
            "assistant",
            generate_page_overview(),
            data={
                "page": "agent",
                "quick_actions": page_quick_actions(),
            },
        )
        session["status"] = "idle"
        session["pending_plan"] = None
        return _finish_agent_chat(session)

    if intent.tool_name == "greeting":
        _append_message(session, "assistant", "你好，我是 GMS 远程测试 Agent。可以查设备/套件/报告/状态，也能生成测试计划、做 retry 和失败分析；问「每个页面功能」可以看完整页面说明。", data={"page": "agent"})
        session["status"] = "idle"
        session["pending_plan"] = None
        return _finish_agent_chat(session)

    # --- 2c. Navigate: special handling ---
    if intent.tool_name == "navigate":
        page = intent.params.get("page", "")
        if page:
            name, _desc = WEBAPP_PAGES.get(page, (page, ""))
            _append_message(session, "assistant", f"已打开「{name}」页面。", data={"page": page, "auto_open": True})
        else:
            _append_message(session, "assistant", "没有识别到要打开的页面。", data={"page": "agent"})
        session["status"] = "idle"
        session["pending_plan"] = None
        return _finish_agent_chat(session)

    # --- 2d. Run test: only a confirmed ATS plan may start execution ---
    if intent.is_run_test:
        _queue_plain_test_plan(session, intent.params, workspace, message)
        return _finish_agent_chat(session)

    tool_params = _apply_workspace_tool_params(
        intent.tool_name, intent.params, workspace
    )
    missing = _missing_required_params(intent.tool, tool_params)
    if missing:
        _request_missing_params(session, missing)
        return _finish_agent_chat(session)

    # --- 2e. Dangerous/confirm-required: show confirmation plan ---
    if intent.needs_confirm and not req.execute:
        tool = intent.tool
        tool_display = tool.display_name if tool else intent.tool_name
        plan_text = (
            "⚠️ 此操作需要确认：**" + tool_display + "**\n\n"
            "参数：" + _format_params(tool_params) + "\n\n"
            "输入\"确认执行\"或点击执行按钮后启动。"
        )
        session["pending_plan"] = {
            "intent": {
                "tool_name": intent.tool_name,
                "params": _jsonable(tool_params),
                "category": tool.category if tool else "",
            },
            "type": "generic_action",
        }
        session["status"] = "planning"
        _append_message(session, "assistant", plan_text, kind="plan",
                        data={"plan": {"tool_name": intent.tool_name, "params": tool_params, "type": "generic_action"}})
        return _finish_agent_chat(session)

    # --- 3. Execute tool ---
    tool_result = await executor.execute(session, request, intent.tool_name, tool_params)

    # --- 4. Update context ---
    update_context(
        session,
        tool_name=tool_result.tool_name,
        category=intent.tool.category if intent.tool else "",
        entities=tool_result.entities,
        result_count=len(tool_result.entities.get(next(iter(tool_result.entities.keys())), [])) if tool_result.entities else 0,
        result_summary=tool_result.formatted_text[:200] if tool_result.formatted_text else "",
    )

    # --- 5. Generate and send response ---
    resp = gen_response(tool_result)
    _append_message(session, "assistant", resp.content, kind=resp.kind, data=resp.to_message_data(), private_params=tool_params)

    # 普通读工具查询收敛 pending_plan：未提交工作流计划保留（审核不变量）。
    if not _discard_stale_pending_plan(session):
        session["status"] = "monitoring" if (session.get("active_run") or {}).get("redmine_run_id") else "idle"
    return _finish_agent_chat(session)


@router.get("/api/agent/sessions")
async def list_agent_sessions(request: Request):
    """List this client's Agent sessions (live + recoverable anchors)."""
    require_human_principal_when_auth_required(request)
    return success_response({"sessions": _session_directory(owner_id_from_request(request))})


@router.delete("/api/agent/sessions/{session_id}")
async def delete_agent_session(session_id: str, request: Request):
    """Discard one Agent session: drop live state and its recovery anchor."""
    require_human_principal_when_auth_required(request)
    return delete_session(session_id, get_client_id_from_request(request), owner_id_from_request(request))


@router.get("/api/agent/sessions/{session_id}/images/{image_id}")
async def get_agent_image(session_id: str, image_id: str, request: Request):
    """Serve a private image for its original session owner."""
    require_human_principal_when_auth_required(request)
    from features.assistant import session_store

    owner = owner_id_from_request(request)
    session = _agent_sessions.get(session_id) or session_store.load_transcript(session_id)
    image = session_store.read_session_image(session, image_id, owner) if session else None
    if image is None:
        return error_response("图片不存在或无权访问", 404)
    content, mime = image
    return Response(content, media_type=mime, headers={
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": "inline",
        "Cross-Origin-Resource-Policy": "same-origin",
    })


@router.get("/api/agent/sessions/{session_id}")
async def get_agent_session(session_id: str, request: Request):
    """Get Agent session status."""
    require_human_principal_when_auth_required(request)
    client_id = get_client_id_from_request(request)
    owner_id = owner_id_from_request(request)
    session = _agent_sessions.get(session_id)
    if not session_owned_by(session, owner_id):
        # Controller 重启后内存会话丢失；优先从落盘对话记录恢复消息正文，
        # 活跃运行再叠加持久锚点续接监控协程直到任务终态。
        session = _restore_session(session_id, client_id, owner_id)
        if session and (session_id not in _agent_monitor_tasks or _agent_monitor_tasks[session_id].done()):
            request_shim = AgentRequestShim(request)
            redmine_active = bool((session.get("active_run") or {}).get("redmine_run_id"))
            begin_monitor_recovery(session, session.get("active_run") or {})
            if redmine_active:
                from features.assistant.redmine_analysis import monitor_redmine_run

                start_monitor_task(session_id, monitor_redmine_run(session_id, request_shim, session['active_run'].get('monitor_token')))
            elif (session.get("active_run") or {}).get("automation_run_id"):
                # 工作流 run 只在锚点保留 automation_run_id，监控续接走
                # workflow 监视器（token=None 与恢复锚点 active_run 匹配）。
                from features.assistant.workflow_execution import monitor_workflow_run

                start_monitor_task(session_id, monitor_workflow_run(session_id, request_shim, session['active_run'].get('monitor_token')))
            else:
                start_monitor_task(session_id, _monitor_agent_run(session_id, request_shim, session['active_run'].get('monitor_token')))
        if not session:
            # 无活跃运行的重启恢复：从落盘记录重建只读对话历史。
            session = _restore_session_from_transcript(session_id, client_id, owner_id)
    if not session_owned_by(session, owner_id):
        return success_response(_expired_session_payload(session_id), "Agent session expired")
    clear_legacy_monitor_steps(session)
    active = session.get("active_run") or {}
    task = _agent_monitor_tasks.get(session_id)
    if active.get("redmine_run_id") and (task is None or task.done()):
        from features.assistant.redmine_analysis import monitor_redmine_run

        begin_monitor_recovery(session, active)
        start_monitor_task(session_id, monitor_redmine_run(
            session_id, AgentRequestShim(request), active.get("monitor_token"),
        ))
    return success_response({"session": _session_payload(session)})


@router.get("/api/agent/sessions/{session_id}/handoff")
async def get_agent_session_handoff(
    session_id: str,
    request: Request,
    run_id: str = Query(default="", max_length=128),
):
    """Export a sanitized, structured kkagent handoff bundle for an owner-scoped session."""
    require_human_principal_when_auth_required(request)
    client_id = get_client_id_from_request(request)
    owner_id = owner_id_from_request(request)
    session = _agent_sessions.get(session_id)
    if not session_owned_by(session, owner_id):
        session = _restore_session(session_id, client_id, owner_id) or _restore_session_from_transcript(
            session_id, client_id, owner_id,
        )
    if not session_owned_by(session, owner_id):
        raise ApiError.not_found("Agent session not found or expired")
    from features.assistant.handoff import build_kkagent_handoff
    from features.auth import get_authenticated_user

    principal = get_authenticated_user(request)
    is_admin = bool(principal is not None and principal.role == "admin")
    bundle = await asyncio.to_thread(
        build_kkagent_handoff,
        session,
        run_id=run_id,
        owner_id=owner_id,
        is_admin=is_admin,
    )
    return success_response({"handoff": bundle})


@router.put("/api/agent/sessions/{session_id}/messages/{message_id}/feedback")
async def record_answer_feedback(session_id: str, message_id: str, request: Request, req: AnswerFeedbackRequest):
    """Save an owner's review label with the retained answer."""
    require_human_principal_when_auth_required(request)
    from features.assistant import session_store

    owner = owner_id_from_request(request)
    try:
        feedback = session_store.save_answer_feedback(session_id, message_id, owner=owner,
                                                      feedback={"reason": req.reason, "recorded_at": utc_iso_seconds_offset()})
    except OSError as exc:
        raise ApiError.dependency_unavailable("反馈暂未保存，请重试") from exc
    if not feedback:
        raise ApiError.not_found("会话或回答不存在")
    live = _agent_sessions.get(session_id) or {}
    if session_owned_by(live, owner):
        message = next((item for item in live.get("messages", []) if item.get("id") == message_id), None)
        if message:
            message.setdefault("data", {})["answer_feedback"] = feedback
    return success_response({"feedback": feedback})


@router.post("/api/agent/sessions/{session_id}/cancel")
async def cancel_agent_session(session_id: str, request: Request):
    """Cancel Agent monitoring state. Running tests should still be stopped from the test page."""
    require_human_principal_when_auth_required(request)
    client_id = get_client_id_from_request(request)
    owner_id = owner_id_from_request(request)
    session = _agent_sessions.get(session_id)
    if not session_owned_by(session, owner_id):
        session = _restore_session(session_id, client_id, owner_id)
    if not session_owned_by(session, owner_id):
        return success_response(_expired_session_payload(session_id), "Agent session expired")
    from features.assistant.project_agent import cancel_project_turn, project_turn_running
    from features.assistant.turn_task import (
        release_assistant_turn,
        request_stop_assistant_turn,
        turn_owner,
    )

    observed_token = (session.get("active_run") or {}).get("monitor_token")
    request_stop_assistant_turn(session_id)
    cancel_monitor_task(session_id)
    redmine_active = bool((session.get("active_run") or {}).get("redmine_run_id"))
    _finish_run_state(session, "cancelled", monitor_token=observed_token)
    cancel_project_turn(session_id)
    # A request still inside the HTTP handler confirms its own exit. A handed
    # off model loop confirms from its finally; if that loop has already
    # exited, confirm here.
    if not project_turn_running(session_id) and turn_owner(session_id) == "background":
        release_assistant_turn(session_id, "cancelled", owner=None)
    from .session_log import close_unowned_steps

    close_unowned_steps(session, detail="本会话已取消，执行结果未确认。")
    detail = ("已停止跟踪 Redmine 分析；后台任务仍可在 Redmine 单号分析页面查看或停止。"
              if redmine_active else "如果测试仍在运行，请到测试界面停止测试")
    _append_step(session, "Agent 已取消", "warning", detail)
    _append_message(session, "assistant", detail if redmine_active else "Agent 会话已取消。如果测试仍在运行，请到测试界面停止测试。")
    return success_response({"session": _session_payload(session)})
