"""Bounded model retries and private, session-bound planning checkpoints."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from copy import deepcopy
from dataclasses import dataclass, field, replace

from features.assistant import kkagent_bridge
from features.assistant.session_log import _append_message, _append_step, _settle_step
from features.assistant.session_registry import _now_iso


MODEL_TIMEOUT_SECONDS = 120
TURN_TIMEOUT_SECONDS = 300
CHECKPOINT_TTL_SECONDS = 900
MAX_CHECKPOINTS = 128
_FRESH_SESSION_ERRORS = frozenset({
    "invalid_response", "empty_response", "context_limit_exceeded", "max_turns", "process_error",
})
_AUTOMATIC_RETRY_DETAILS = {
    "timeout": "模型响应超时，正在自动重试（1/1）",
    "llm_timeout": "模型流式响应超时，正在自动重试（1/1）",
    "provider_overloaded": "模型服务繁忙，正在自动重试（1/1）",
    "context_limit_exceeded": "模型上下文超限，正在使用新会话重试（1/1）",
    "max_turns": "kkagent 达到步数上限，正在使用新会话重试（1/1）",
    "empty_response": "模型未返回规划，正在使用新会话重试（1/1）",
    "invalid_response": "模型规划格式无效，正在使用新会话重试（1/1）",
}


@dataclass
class PlanningState:
    message: str
    observations: list = field(default_factory=list)
    completed: dict = field(default_factory=dict)
    rounds: int = 0
    progress_id: str = ""
    automatic_retry_used: bool = False
    pending_call: dict | None = None
    report_actions: list[dict] = field(default_factory=list)
    successful_retrievals: set[str] = field(default_factory=set)


# Keep operational state out of the JSON session/history payload.
_checkpoints: dict[str, tuple[str, float, str, dict, PlanningState]] = {}


def discard(session_id: str) -> None:
    _checkpoints.pop(session_id, None)


def restore(session: dict, retry_id: str) -> PlanningState:
    saved = _checkpoints.get(session["session_id"])
    if (not saved or saved[0] != retry_id or saved[1] <= time.monotonic()
            or saved[2] != str(session.get("owner_id") or "")
            or saved[3] != (session.get("workspace_context") or {})):
        raise ValueError("本轮重试已过期或工作范围已改变，请重新描述目标。")
    discard(session["session_id"])
    session.pop("agent_retry", None)
    state = saved[4]
    state.progress_id = ""
    state.automatic_retry_used = False
    return state


def progress(session: dict, state: PlanningState, status: str, detail: str, *, waiting=False) -> None:
    if not state.progress_id:
        _append_step(session, "Agent 规划", status, detail)
        state.progress_id = session["steps"][-1]["id"]
    # display_record replaces records when appending; find the current copy.
    step = next((item for item in session["steps"] if item["id"] == state.progress_id), None)
    if step:
        step.update(status=status, detail=detail, data={
            "kind": "agent_model_wait" if waiting else "agent_planning",
            "started_at": _now_iso(),
        })
        session["updated_at"] = _now_iso()


def finish_progress(session: dict, state: PlanningState, status: str, detail: str) -> None:
    """规划步骤收敛：复用 progress 的就地更新并补记耗时。"""
    progress(session, state, status, detail)
    step = next((item for item in session["steps"] if item["id"] == state.progress_id), None)
    if step is None:
        return
    # started_at 固定为首次追加时刻（progress 每轮会刷新 data.started_at，
    # 那是"本轮模型等待"起点；整体耗时必须从步骤创建算起）。
    step.setdefault("started_at", step.get("created_at"))
    _settle_step(step)
    session["updated_at"] = _now_iso()


async def infer(session: dict, state: PlanningState, context: str, parse_decision):
    bridge = session.setdefault("kkagent_bridge", {})
    retry_code = ""
    while True:
        detail = _AUTOMATIC_RETRY_DETAILS.get(retry_code) or f"正在规划第 {state.rounds + 1} 步，等待模型响应"
        progress(session, state, "running", detail, waiting=True)
        session["agent_backend"] = {"mode": "kkagent", "state": "retrying" if retry_code else "thinking"}
        instruction = ("\n\n上一条响应无法解析。请只输出一个符合协议的 JSON 对象，省略 Markdown 围栏和前后文字。"
                       if retry_code == "invalid_response" else "")
        result = await kkagent_bridge.run_turn(
            state.message + instruction, session_id=str(bridge.get("kkagent_session_id") or ""),
            context=context, timeout_seconds=MODEL_TIMEOUT_SECONDS,
        )
        if result.session_id:
            bridge["kkagent_session_id"] = result.session_id
        if session.get("status") == "cancelled":
            return result, None
        if result.ok:
            try:
                decision = parse_decision(result.text)
            except ValueError:
                result = replace(result, ok=False, text="", error="模型返回的规划格式无效",
                                 error_code="invalid_response")
            else:
                progress(session, state, "running", "模型已响应，正在处理规划结果")
                return result, decision
        if result.error_code in _FRESH_SESSION_ERRORS:
            bridge.pop("kkagent_session_id", None)
        if result.error_code not in _AUTOMATIC_RETRY_DETAILS or state.automatic_retry_used:
            return result, None
        # Retry inference only. Controller tool dispatch remains outside this loop.
        state.automatic_retry_used = True
        retry_code = result.error_code


def _checkpoint(session: dict, state: PlanningState) -> str:
    now = time.monotonic()
    for sid, saved in list(_checkpoints.items()):
        if saved[1] <= now:
            discard(sid)
    if len(_checkpoints) >= MAX_CHECKPOINTS:
        discard(next(iter(_checkpoints)))
    retry_id = uuid.uuid4().hex
    _checkpoints[session["session_id"]] = (
        retry_id, now + CHECKPOINT_TTL_SECONDS, str(session.get("owner_id") or ""),
        deepcopy(session.get("workspace_context") or {}), state,
    )
    session["agent_retry"] = {"id": retry_id}
    return retry_id


def pause_for_elevation(session: dict, state: PlanningState, tool_name: str, tool_label: str, params: dict) -> None:
    state.pending_call = {"type": "call", "tool": tool_name, "params": deepcopy(params)}
    retry_id = _checkpoint(session, state)
    session["status"] = "awaiting_authorization"
    session["agent_retry"]["elevation_required"] = True
    session["agent_backend"] = {"mode": "kkagent", "state": "awaiting_authorization", "detail": "等待管理员临时授权"}
    progress(session, state, "warning", f"「{tool_label}」需要管理员临时授权，授权后继续本轮规划")
    _append_message(
        session, "assistant", f"「{tool_label}」需要管理员临时授权。点击下方按钮完成认证后，将继续查询并生成资源选择。",
        data={"quick_actions": [{"label": "管理员授权后继续", "action": "agent_elevate_retry", "params": {"retry_id": retry_id}}]},
    )


def fail(session: dict, state: PlanningState, detail: str, error_code: str = "failed", *, fallback_answer: str = "") -> None:
    session["agent_backend"] = {"mode": "kkagent", "state": "timeout" if error_code in {"timeout", "llm_timeout"} else "failed", "detail": detail}
    if fallback_answer:
        finish_progress(session, state, "warning", detail)
        _append_message(session, "assistant", fallback_answer)
        return
    retry_id = _checkpoint(session, state)
    progress(session, state, "warning", detail + "；已保留本轮进度，可重试")
    _append_message(
        session, "assistant", detail + "。本轮规划尚未完成，已保留查询结果和操作回执，点击下方按钮继续。",
        data={"quick_actions": [{"label": "重试本轮规划", "action": "agent_retry", "params": {"retry_id": retry_id}}]},
    )


def operation_key(tool_name: str, params: dict) -> str:
    encoded = json.dumps([tool_name, params], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
