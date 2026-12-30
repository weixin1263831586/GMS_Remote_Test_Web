"""Model-led project tool discovery; authorization and execution stay in Controller."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from typing import Any

from features.assistant import kkagent_bridge, native_runtime
from features.assistant import planning_recovery as recovery
from features.assistant.executor import executor
from features.assistant.knowledge_answer import (
    KNOWLEDGE_TOOLS,
    knowledge_rows,
    planner_evidence,
    verified_planner_answer,
)
from features.assistant.knowledge_turn import is_public_cdd_question, is_read_only_knowledge, run_knowledge_turn
from features.assistant.policy_turn import append_policy_reply, is_policy_comparison
from features.assistant.protocol_packs import (
    FULL_PROTOCOL,
    build_turn_protocol,
    select_contract_tool_names,
)
from features.assistant.report_query import apply_report_goal_params
from features.assistant.response import external_knowledge_warnings
from features.assistant.route_invocation import _UNSUPPORTED_DIRECT_TOOLS
from features.assistant.session_log import (
    _append_message,
    _append_step,
    _format_params,
    _persist_transcript,
    close_unowned_steps,
)
from features.assistant.session_registry import _now_iso
from features.assistant.tools import registry
from features.assistant.workflow_draft import build_workflow_draft, extract_workflow_entities, summarize_draft
from features.assistant.workflow_execution import (
    discard_stale_pending_plan,
    has_unsubmitted_workflow_plan,
    workflow_plan_busy_hint,
)
from features.assistant.workspace import _apply_workspace_tool_params, _missing_required_params
from features.gms import is_partner_policy_question, policy_android_versions, policy_topic_target
from foundation.config.runtime_env import env_get
from foundation.retrieval import (
    compact_observation,
    evidence_followup_required,
    evidence_plan_context,
    summarize_evidence,
)
from foundation.security.redaction import redact_sensitive_data
from foundation.task_runtime.tasks import cancel_keyed_task, finish_keyed_task, start_keyed_task


def _configured_int(env_key: str, default: int, *, low: int, high: int) -> int:
    try:
        value = int(str(env_get(env_key, str(default)) or default).strip())
    except ValueError:
        value = default
    return max(low, min(high, value))


MAX_ROUNDS = _configured_int("GMS_ASSISTANT_MAX_ROUNDS", 16, low=4, high=32)
CONTEXT_BUDGET_BYTES = _configured_int(
    "GMS_ASSISTANT_CONTEXT_BUDGET_BYTES", 120_000, low=40_000, high=240_000
)
logger = logging.getLogger(__name__)
_project_tasks: dict[str, asyncio.Task] = {}
_PROTOCOL = FULL_PROTOCOL


def _schema(tool) -> dict[str, Any]:
    return {"name": tool.name, "description": tool.description, "params": tool.params,
            "readonly": tool.is_readonly, "confirmation_required": tool.requires_confirm or tool.is_dangerous,
            "supported": tool.name not in _UNSUPPORTED_DIRECT_TOOLS and (bool(tool.executor_ref) or tool.name in executor._handlers)}


def _parse(text: str) -> dict[str, Any]:
    raw = text.strip().lstrip("\ufeff")
    fence = re.fullmatch(r"```(?:json)?\s*([\s\S]+?)\s*```", raw, re.IGNORECASE)
    if fence:
        raw = fence[1]
    value = json.loads(raw)
    if not isinstance(value, dict) or value.get("type") not in (
            "discover", "describe", "call", "question", "answer", "navigate", "workflow", "policy_lookup"):
        raise ValueError("model response must be a recognized JSON decision")
    return value


def _question_fields(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not 1 <= len(value) <= 8:
        raise ValueError("invalid question fields")
    fields, seen = [], set()
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("invalid question field")
        name = str(item.get("name") or "")
        if (not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", name) or name in seen
                or re.search(r"password|secret|token|private_key", name, re.I)):
            raise ValueError("invalid or sensitive question field")
        seen.add(name)
        options = item.get("options") or []
        if not isinstance(options, list) or len(options) > 100:
            raise ValueError("invalid question options")
        fields.append({"name": name, "label": str(item.get("label") or name)[:100],
                       "required": bool(item.get("required", True)), "options": [
                           {"value": str(option["value"])[:2048], "label": str(option.get("label") or option["value"])[:256]}
                           for option in options if isinstance(option, dict) and option.get("value") is not None]})
    return fields


def _choice_message(session: dict, params: dict) -> str:
    question = session.get("agent_question") or {}
    if not question or params.get("question_id") != question.get("id"):
        raise ValueError("资源选择已过期，请按当前问题重新选择")
    values = params.get("values")
    if not isinstance(values, dict):
        raise ValueError("请选择所需资源")
    accepted = {}
    for field in question["fields"]:
        value = str(values.get(field["name"]) or "")[:2048]
        if field["required"] and not value:
            raise ValueError(f"请选择{field['label']}")
        if value and field["options"] and value not in {item["value"] for item in field["options"]}:
            raise ValueError(f"{field['label']}不在当前选项中，请重新查询")
        accepted[field["name"]] = value
    session.pop("agent_question", None)
    return "用户已选择资源：" + json.dumps(accepted, ensure_ascii=False)


def _context(session: dict, observations: list, *, message: str = "") -> str:
    from features.assistant.owner_preferences import load_owner_preferences
    from features.assistant.response import WEBAPP_PAGES

    tools = {tool.name: tool.description[:48] for tool in registry.get_all_tools()
             if tool.category != "agent"}
    redmine_runs = {}
    for item in session.get("messages") or []:
        data = item.get("data") or {}
        if data.get("redmine_run_id") and data.get("redmine_issue_id"):
            redmine_runs[data["redmine_run_id"]] = {key: data[key] for key in ("redmine_run_id", "redmine_issue_id")}
    evidence, _ = planner_evidence(observations)
    turn_protocol, active_domains = build_turn_protocol(session, observations, message=message)
    contract_names = select_contract_tool_names(active_domains)
    payload = {
        "protocol": turn_protocol, "active_domains": active_domains, "tools": tools,
        "tool_contracts": [_schema(tool) for name in contract_names
                           if (tool := registry.get(name))],
        "pages": {key: value[0] for key, value in WEBAPP_PAGES.items()},
        "workspace": session.get("workspace_context") or {},
        "pending_plan": session.get("pending_plan"),
        "active_run": {key: value for key, value in (session.get("active_run") or {}).items()
                       if key in {"redmine_run_id", "redmine_issue_id", "automation_run_id", "cluster_job_id"}},
        "redmine_runs": list(redmine_runs.values())[-4:],
        "history": [{"role": item.get("role"), "content": str(item.get("content") or "")[:800]}
                    for item in (session.get("messages") or [])[-6:]],
        "observations": [{key: val for key, val in item.items() if key != "knowledge_rows"}
                         for item in observations[-8:]],
        "evidence_plan": evidence_plan_context(observations),
    }
    if evidence:
        payload["knowledge_evidence"] = [item.prompt_row() for item in evidence]
    owner_prefs = load_owner_preferences(session.get("owner_id"))
    if owner_prefs:
        payload["owner_preferences"] = owner_prefs
    payload = redact_sensitive_data(payload)
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    while len(encoded.encode("utf-8")) > CONTEXT_BUDGET_BYTES:
        if len(payload["observations"]) > 1:
            payload["observations"].pop(0)
        elif payload["history"]:
            payload["history"].pop(0)
        elif isinstance(payload["tools"], dict):
            payload["tools"] = list(payload["tools"])
        elif payload.get("owner_preferences"):
            payload.pop("owner_preferences", None)
        elif payload.get("knowledge_evidence"):
            payload["knowledge_evidence"].pop()
        else:
            raise ValueError("project context exceeds model budget")
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return encoded


async def start_project_turn(session: dict, request, req) -> bool:
    """Return immediately; session polling observes the model's bounded tool loop."""
    backend_pref = env_get("GMS_ASSISTANT_BACKEND", "").strip().lower()
    kkagent_enabled = env_get("GMS_ASSISTANT_KKAGENT_ENABLED", "1").lower() not in {"0", "false", "off"}
    valid_backends = {"", "auto", "kkagent", "native", "rules"}
    if backend_pref not in valid_backends:
        session["agent_backend"] = {
            "mode": "rules",
            "state": "unavailable",
            "detail": f"未知的 GMS_ASSISTANT_BACKEND 配置：{backend_pref}",
        }
        return False
    # 兼容旧开关：未显式指定 GMS_ASSISTANT_BACKEND 时，KKAGENT_ENABLED=0 仍作为全局关闭模型驱动的快捷开关；
    # 若需禁用 kkagent 并回落 native_ai，可显式设置 GMS_ASSISTANT_BACKEND=auto 或 native。
    if backend_pref == "rules" or (not backend_pref and not kkagent_enabled):
        session["agent_backend"] = {"mode": "rules", "state": "disabled", "detail": "模型驱动已禁用，使用规则路由"}
        return False
    kkagent_ready = (
        backend_pref in {"", "auto", "kkagent"}
        and kkagent_enabled
        and bool(kkagent_bridge.availability()["available"])
    )
    native_ready = (
        backend_pref in {"", "auto", "native"}
        and not kkagent_ready
        and native_runtime.native_available()
    )
    if not kkagent_ready and not native_ready:
        if backend_pref == "native":
            detail = "本地模型不可用"
        elif backend_pref == "auto" and not kkagent_enabled:
            detail = "本地模型不可用（kkagent 已禁用）"
        elif backend_pref == "kkagent" and not kkagent_enabled:
            detail = "kkagent 已禁用"
        else:
            detail = "kkagent 未安装"
        session["agent_backend"] = {"mode": "rules", "state": "unavailable", "detail": detail}
        return False
    backend_mode = "native_ai" if native_ready else "kkagent"
    infer_fn = native_runtime.run_native_turn if native_ready else kkagent_bridge.run_turn
    sid = session["session_id"]
    previous = _project_tasks.get(sid)
    if previous and not previous.done():
        _append_message(session, "assistant", "Agent 正在处理上一条指令，请稍候。")
        return True
    from features.assistant.session_registry import AgentRequestShim

    close_unowned_steps(session, planning_only=True)
    shim = AgentRequestShim(request)
    prior_status = session.get("status")
    session["status"] = "thinking"
    session["agent_backend"] = {"mode": backend_mode, "state": "connecting"}

    started = False

    def restore_status():
        if session.get("status") == "thinking":
            session["status"] = ("planning" if session.get("pending_plan") else
                                 prior_status if prior_status in {"running", "monitoring"} and session.get("active_run") else "idle")
        _persist_transcript(session)

    async def run():
        nonlocal started
        started = True
        try:
            message = req.message or ""
            handled = not (is_partner_policy_question(message) or is_policy_comparison(message)) and await run_knowledge_turn(
                session, shim, req, execute=executor.execute, infer=infer_fn)
            if not handled and session.get("status") != "cancelled":
                handled = await handle_project_turn(session, shim, req)
            if not handled and session.get("status") != "cancelled":
                session["agent_backend"] = {"mode": backend_mode, "state": "failed", "detail": "模型暂不可用"}
                _append_message(session, "assistant", "模型暂不可用，请稍后重试。")
        except asyncio.CancelledError:
            raise
        except Exception:
            from foundation.web.error_model import record_internal_error

            record_internal_error(logger, "处理 Agent 指令", "project_agent.background")
            session["agent_backend"] = {"mode": backend_mode, "state": "failed", "detail": "Agent 处理失败"}
            _append_message(session, "assistant", "Agent 本轮处理失败，请重试；未提交新的执行计划。")
        finally:
            finish_keyed_task(_project_tasks, sid, asyncio.current_task())
            restore_status()
            from features.assistant.turn_task import release_assistant_turn

            if session.get("status") == "cancelled":
                outcome = "cancelled"
            elif (session.get("agent_backend") or {}).get("state") == "failed":
                outcome = "failed"
            else:
                outcome = "completed"
            release_assistant_turn(sid, outcome, owner="background")

    def before_start_cancelled(done):
        if not started and done.cancelled() and sid not in _project_tasks:
            restore_status()

    from features.assistant.turn_task import handoff_assistant_turn
    from features.assistant.turn_task import release_assistant_turn as release_turn

    handoff_assistant_turn(sid)
    try:
        start_keyed_task(_project_tasks, sid, run(), on_done=before_start_cancelled)
    except Exception:
        release_turn(sid, "failed", owner="background")
        raise
    return True


def project_turn_running(session_id: str) -> bool:
    """Whether the model loop for this session has not exited."""
    task = _project_tasks.get(session_id)
    return task is not None and not task.done()


def cancel_project_turn(session_id: str) -> None:
    recovery.discard(session_id)
    cancel_keyed_task(_project_tasks, session_id, detach=False)


def _make_workflow(
    session: dict, entities: Any, source_message: str = "", request: Any = None
) -> None:
    from features.assistant.workflow_draft import (
        constraint_conflicts,
        freeze_user_constraints,
    )
    from features.assistant.workflow_execution import refresh_workflow_preflight

    if not isinstance(entities, dict):
        raise ValueError("invalid workflow entities")
    serials = entities.get("device_serials") or []
    if not isinstance(serials, list) or any(not isinstance(serial, str) for serial in serials):
        raise ValueError("设备序列号必须是字符串数组")
    # 原始用户约束（跨轮次冻结，作用域=当前未提交计划）：本轮显式给出 >
    # 上一轮冻结值；模型实体只允许补全未提及字段，不得替换/回退已冻结的
    # 约束。作用域边界在 workflow_execution：取消计划、提交执行时清空，
    # 独立新任务不被上一轮计划的要求污染。
    stated = extract_workflow_entities(source_message)
    if re.search(r"(?:设备|device)\s*[:：]?\s*[A-Za-z0-9]", source_message, re.I):
        specified = stated.get("device_serials") or []
        if specified and serials != specified:
            raise ValueError("用户明确指定了设备，不得自动替换：" + ", ".join(specified))
    constraints = freeze_user_constraints(
        stated, session.get("workflow_user_constraints")
    )
    session["workflow_user_constraints"] = constraints
    conflicts = constraint_conflicts(entities, constraints)
    if conflicts:
        raise ValueError("与用户已明确的要求冲突：" + "；".join(conflicts))
    draft = build_workflow_draft(entities, session.get("workspace_context") or {})
    draft["user_constraints"] = constraints
    draft["operation_id"] = str(uuid.uuid4())
    preflight = refresh_workflow_preflight(session, draft, request=request)
    plan = {"type": "workflow_draft", "draft": draft, "preflight": preflight}
    session["pending_plan"] = plan
    session["status"] = "planning"
    _append_step(session, "生成工作流计划", "done", "已生成 ATS 工作流，等待确认", {"plan": draft})
    _append_message(session, "assistant", summarize_draft(draft, preflight), kind="plan", data={"plan": plan})


async def execute_confirmed_tool(session, request, tool_name, params):
    outcome = await executor.execute(session, request, tool_name, params)
    return {"success": outcome.success, "outcome": outcome}


async def handle_project_turn(session: dict, request, req) -> bool:
    """Use rules only when disabled/uninstalled, never after a runtime failure."""
    if env_get("GMS_ASSISTANT_KKAGENT_ENABLED", "1").lower() in {"0", "false", "off"}:
        return False
    if not kkagent_bridge.availability()["available"] and not native_runtime.native_available():
        session["agent_backend"] = {"mode": "rules", "state": "unavailable", "detail": "kkagent 未安装"}
        return False
    if session.get("agent_thinking"):
        _append_message(session, "assistant", "Agent 正在处理上一条指令，请稍候。")
        return True
    try:
        if req.action == "agent_retry":
            state = recovery.restore(session, str(req.params.get("retry_id") or ""))
            message = state.message
        else:
            message = req.message
            if req.action == "agent_choices":
                message = _choice_message(session, req.params)
            recovery.discard(session["session_id"])
            session.pop("agent_retry", None)
            state = recovery.PlanningState(message)
    except ValueError as exc:
        _append_message(session, "assistant", str(exc))
        return True
    session["agent_thinking"] = True
    if session.get("status") == "cancelled":
        session["status"] = "idle"
    observations = state.observations
    compare_policy = is_policy_comparison(message)
    protected_policy = compare_policy or is_partner_policy_question(message)
    read_only_knowledge = not getattr(req, "execute", False) and not protected_policy and is_read_only_knowledge(message)
    cdd_only = read_only_knowledge and is_public_cdd_question(message)
    # A short technical abbreviation is ambiguous without local product context.
    # Seed the ordinary owner-scoped lookup before asking the model to interpret it.
    acronym = re.fullmatch(
        r"\s*([A-Za-z][A-Za-z0-9_-]{1,15})\s*(?:机制|原理|配置|功能|介绍|说明|是什么)[？?。]?\s*",
        message or "",
    )
    if acronym and not state.rounds and not state.pending_call and not observations:
        state.pending_call = {"type": "call", "tool": "knowledge_search",
                              "params": {"q": acronym.group(1), "limit": 5}}
    failure = False
    try:
        async with _TurnDeadline(recovery.TURN_TIMEOUT_SECONDS):
            while state.rounds < MAX_ROUNDS or state.pending_call:
                if state.pending_call:
                    decision = state.pending_call
                    state.pending_call = None
                else:
                    result, decision = await recovery.infer(
                        session, state, _context(session, observations, message=message), _parse
                    )
                    if session.get("status") == "cancelled":
                        return True
                    if not result.ok:
                        failure = True
                        public_answer = None
                        if (req.action in (None, "", "agent_retry") and not getattr(req, "execute", False)
                                and not state.completed):
                            from features.assistant.public_knowledge import lookup_vendor_property

                            public_answer = await lookup_vendor_property(session, request, message)
                        recovery.fail(session, state, result.error or "模型未响应", result.error_code,
                                      fallback_answer=public_answer or "")
                        return True
                    session["agent_backend"] = {"mode": "kkagent", "state": "ready"}
                    state.rounds += 1
                kind = decision.get("type")
                if kind == "policy_lookup":
                    if read_only_knowledge:
                        observations.append({"error": "本轮使用知识空间或公开资料。"})
                        continue
                    keywords = decision.get("keywords")
                    target = policy_topic_target(message, keywords) if isinstance(keywords, str) else ""
                    if not target:
                        observations.append({"error": "请提供要检索的官方章节英文关键词。"})
                        continue
                    await append_policy_reply(session, request, message, target, execute=executor.execute,
                                              compare=compare_policy)
                    return True
                if (protected_policy and not getattr(req, "execute", False)
                        and kind != "question"):
                    observations.append({"error": "该问题需要 GMS/VSR 官方政策证据，请使用 policy_lookup。"})
                    continue
                supplementing = any(item.get("evidence_followup") for item in observations
                                    if isinstance(item, dict))
                if (supplementing or read_only_knowledge) and kind in {"workflow", "navigate"}:
                    observations.append({"error": "补证阶段仅允许只读查询或回答。"})
                    continue
                if kind in {"discover", "describe"}:
                    names = decision.get("tools") or []
                    if kind == "discover":
                        names = [item.tool.name for item in registry.find(str(decision.get("query") or ""), top_k=8)]
                    observations.append({"tools": [_schema(tool) for name in names[:12] if (tool := registry.get(str(name)))]})
                    continue
                if kind == "call":
                    raw_tool_name = str(decision.get("tool") or "")
                    tool = registry.get(raw_tool_name)
                    params = decision.get("params") or {}
                    if not tool or not isinstance(params, dict) or tool.category == "agent":
                        suggested = [
                            item.tool.name
                            for item in registry.find(raw_tool_name, top_k=3)
                            if item.tool.category != "agent"
                        ] if raw_tool_name else []
                        error_obs: dict[str, Any] = {
                            "tool": raw_tool_name,
                            "error": "未知工具或参数类型无效，请使用 discover 或从 suggested_tools 选择并按 params 传 dict",
                        }
                        if suggested:
                            error_obs["suggested_tools"] = suggested
                        observations.append(error_obs)
                        continue
                    if read_only_knowledge and tool.name not in KNOWLEDGE_TOOLS:
                        observations.append({"error": "本轮只读取知识证据。请查询文档、公开资料或说明缺少的信息。"})
                        continue
                    if cdd_only:
                        if tool.name != "android_internals_search":
                            observations.append({"error": "本轮仅查询公开 CDD 原文，请使用 android_internals_search。"})
                            continue
                        params = {**params, "sources": ["web_documents"], "cdd_only": True}
                        versions = policy_android_versions(message)
                        if len(versions) == 1 and versions[0].isdecimal():
                            params["android_api_level"] = int(versions[0]) + 20
                    if tool.name == "knowledge_ask":
                        # The model already owns answer synthesis. Convert its
                        # legacy Q&A selection to the same evidence-only boundary.
                        question = str(params.get("question") or "").strip()
                        if not question:
                            observations.append({"error": "知识问答缺少问题"})
                            continue
                        tool = registry.get("knowledge_search")
                        if tool is None:
                            observations.append({"error": "知识检索工具不可用"})
                            continue
                        params = {"q": "bundle:overview:" + question[:300], "limit": 10,
                                  **({"space_id": params["space_id"]} if params.get("space_id") else {})}
                    if tool.name in {"redmine_issue_analyze", "redmine_issue_analysis_status"}:
                        unexpected = set(params) - {item["name"] for item in tool.params}
                        if unexpected:
                            observations.append({
                                "tool": tool.name, "error": "参数校验未通过，工具尚未调用；请按工具定义纠正参数后重试。",
                                "unexpected_parameters": sorted(unexpected), "tool_schema": _schema(tool),
                            })
                            continue
                    params = _apply_workspace_tool_params(tool.name, params, session.get("workspace_context") or {})
                    params = apply_report_goal_params(tool.name, params, message)
                    if not _schema(tool)["supported"]:
                        observations.append({"tool": tool.name, "error": "该工具需要页面文件或交互；烧写和测试应生成 workflow"})
                        continue
                    missing = _missing_required_params(tool, params)
                    if missing:
                        observations.append({
                            "tool": tool.name,
                            "error": "缺少参数，请查询资源后用 question 补齐或按 tool_schema 补全必填参数",
                            "missing": missing,
                            "tool_schema": _schema(tool),
                        })
                        continue
                    if supplementing and (not tool.is_readonly or tool.requires_confirm or tool.is_dangerous):
                        observations.append({"error": "补证阶段禁止写操作，请根据已取得证据回答。"})
                        continue
                    if tool.requires_confirm or tool.is_dangerous:
                        # 已有未提交工作流计划时不得隐式覆盖（审核不变量，
                        # 与规则路由同一状态机语义）；用户先处理当前计划。
                        if has_unsubmitted_workflow_plan(session):
                            _append_message(session, "assistant",
                                            workflow_plan_busy_hint(tool.display_name))
                            return True
                        plan = {"type": "generic_action", "intent": {"tool_name": tool.name, "params": params, "category": tool.category}}
                        session["pending_plan"] = plan
                        session["status"] = "planning"
                        _append_message(session, "assistant", f"已生成「{tool.display_name}」计划：\n"
                                            + _format_params(params) + "\n请确认执行。", kind="plan", data={"plan": plan}, private_params=params)
                        return True
                    key = recovery.operation_key(tool.name, params)
                    if key in state.successful_retrievals and (supplementing or tool.name in {"android_internals_search", "knowledge_search"}):
                        observations.append({"tool": tool.name,
                                             "error": "相同检索已执行，请缩小范围、翻页或核验原文。"})
                        continue
                    if not tool.is_readonly and key in state.completed:
                        observations.append(state.completed[key])
                        continue
                    if not tool.is_readonly:
                        # An interrupted write has an uncertain outcome; do not dispatch it again.
                        state.completed[key] = {"tool": tool.name, "error": "操作已开始但回执未确认，请先查询状态，禁止重复提交"}
                    started_at = _now_iso()
                    outcome = await executor.execute(session, request, tool.name, params)
                    if tool.name == "reports_list":
                        state.report_actions = list(outcome.quick_actions) if outcome.success else []
                    safe_payload = redact_sensitive_data(outcome.to_dict())
                    safe = compact_observation(safe_payload)
                    observation = {"tool": tool.name, "result": safe}
                    if outcome.success and tool.name in KNOWLEDGE_TOOLS:
                        observation["knowledge_rows"] = knowledge_rows(tool.name, safe_payload.get("data"), params)
                    if json.loads(safe).get("observation_truncated"):
                        safe_payload = {**safe_payload, "observation_truncated": True}
                    evidence = summarize_evidence(tool.name, safe_payload) if tool.is_readonly else None
                    if evidence is not None:
                        observation["evidence"] = evidence
                        if outcome.success:
                            state.successful_retrievals.add(key)
                    observations.append(observation)
                    if not tool.is_readonly:
                        state.completed[key] = observation
                    if tool.name == "redmine_issue_analyze" and outcome.success:
                        # The durable analysis now owns progress; the planning turn must not wait or redispatch.
                        return True
                    source_warnings = (external_knowledge_warnings(outcome.data)
                                       if tool.name == "android_internals_search" else [])
                    step_status = "done" if outcome.success and not source_warnings else "warning"
                    step_data = None
                    if tool.name == "redmine_issue_analysis_status":
                        step_data = {"kind": "redmine_status_query", "queried_run_id": str(params.get("run_id") or "")}
                    elif outcome.success and tool.name in {"redmine_workload_stats", "security_audit_logs"}:
                        step_data = {"kind": "timestamped_summary"}
                    _append_step(session, tool.display_name, step_status,
                                 (outcome.formatted_text or outcome.error or "操作完成")[:1000],
                                 data=step_data, started_at=started_at)
                    if (not outcome.success and isinstance(outcome.data, dict)
                            and outcome.data.get("status_code") == 403 and outcome.data.get("elevation_required") is True):
                        state.completed.pop(key, None)  # Guard refused before execution.
                        failure = True
                        recovery.pause_for_elevation(session, state, tool.name, tool.display_name, params)
                        return True
                    continue
                if kind == "question":
                    fields = _question_fields(decision.get("fields"))
                    entry = _append_message(session, "assistant", str(decision.get("text") or "请选择所需资源"),
                                                kind="question", data={"question": {"fields": fields}})
                    session["agent_question"] = {"id": entry["id"], "fields": fields}
                    # 参数补问不销毁待确认的工作流计划（审核不变量）。
                    discard_stale_pending_plan(session)
                    if not has_unsubmitted_workflow_plan(session):
                        session["status"] = "idle"
                    return True
                if kind == "workflow":
                    try:
                        _make_workflow(session, decision.get("entities"), message, request)
                    except ValueError as exc:
                        observations.append({"error": str(exc)})
                        continue
                    return True
                if kind == "answer":
                    if state.rounds < MAX_ROUNDS and evidence_followup_required(observations):
                        _append_step(session, "证据复核", "warning", "发现尚未解决的检索缺口，执行有界只读补证。")
                        observations.append({"evidence_followup": True,
                                             "instruction": "复核当前证据缺口；若影响结论，使用已有只读工具补证，"
                                                            "缩小查询范围、读取原文或翻页。若无可用工具，明确不确定性。"
                                                            "不要重复相同查询，不要执行写操作。"})
                        continue
                    response_data = {"quick_actions": state.report_actions} if state.report_actions else {}
                    evidence_context = evidence_plan_context(observations)
                    if evidence_context["retrievals"]:
                        response_data["evidence_plan"] = evidence_context
                    queried = {item["tool"] for item in observations if item.get("tool") and "result" in item}
                    if read_only_knowledge or (queried and queried <= KNOWLEDGE_TOOLS):
                        evidence, rows = planner_evidence(observations)
                        body, metadata = await verified_planner_answer(
                            session, request, decision, evidence, rows, execute=executor.execute)
                        if session.get("status") == "cancelled":
                            return True
                        if not body and evidence and state.rounds < MAX_ROUNDS and not any(item.get("grounding_retry") for item in observations):
                            observations.append({"grounding_retry": True, "evidence_followup": True,
                                                 "instruction": "当前结论没有可核对的证据。只读补查或改用带精确引文的 claims，不能猜测。"})
                            continue
                        _append_message(session, "assistant", body or "暂未找到足以确认答案的原文。可补充技术术语、Android 版本或文档名称。",
                                        data={**response_data, **metadata} or None)
                        return True
                    _append_message(session, "assistant", str(decision.get("text") or "请补充你的目标"),
                                    data=response_data or None)
                    return True
                if kind == "navigate":
                    from features.assistant.response import WEBAPP_PAGES

                    page = str(decision.get("page") or "")
                    if page not in WEBAPP_PAGES:
                        observations.append({"error": "页面不存在，请使用 pages 中的页面ID"})
                        continue
                    _append_message(session, "assistant", str(decision.get("text") or f"已打开{WEBAPP_PAGES[page][0]}"),
                                        data={"page": page, "auto_open": True})
                    return True
                raise ValueError("unknown decision type")
        failure = True
        recovery.finish_progress(session, state, "warning", "本轮工具查询已达上限")
        _append_message(session, "assistant", "本轮工具查询已达上限，请缩小范围或补充目标。")
        return True
    except (ValueError, TypeError, asyncio.TimeoutError) as exc:
        failure = True
        timed_out = isinstance(exc, asyncio.TimeoutError)
        recovery.fail(session, state, "本轮规划等待超时" if timed_out else "模型返回的规划格式无效",
                      "timeout" if timed_out else "invalid_response")
        return True
    except asyncio.CancelledError:
        failure = True
        if state.progress_id:
            recovery.finish_progress(session, state, "warning", "已取消本轮规划")
        raise
    except Exception:
        failure = True
        if state.progress_id:
            recovery.finish_progress(session, state, "error", "本轮规划异常中断")
        raise
    finally:
        if not failure:
            recovery.finish_progress(session, state,
                                     "warning" if session.get("status") == "cancelled" else "done",
                                     "已取消本轮规划" if session.get("status") == "cancelled" else "本轮规划已结束")
        session["agent_thinking"] = False


class _TurnDeadline:
    """Python 3.10 deadline; only convert cancellation caused by this timer."""
    def __init__(self, seconds):
        self.seconds = seconds

    async def __aenter__(self):
        self.task = asyncio.current_task()
        self.expired = False
        self.timer = asyncio.get_running_loop().call_later(self.seconds, self.expire)
        return self

    def expire(self):
        self.expired = True
        self.task.cancel()

    async def __aexit__(self, exc_type, exc, traceback):
        self.timer.cancel()
        if self.expired and exc_type is asyncio.CancelledError:
            raise asyncio.TimeoutError from exc
        return False
