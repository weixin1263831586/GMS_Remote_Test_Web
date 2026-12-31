"""Bounded model retries and private, session-bound planning checkpoints."""

from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from features.assistant import kkagent_bridge, native_runtime
from features.assistant.runtime_store import (
    default_runtime_db_path,
    get_runtime_store,
)
from features.assistant.session_log import _append_message, _append_step, update_step
from features.assistant.session_registry import _now_iso
from foundation.config.runtime_env import env_get


MODEL_TIMEOUT_SECONDS = 120
logger = logging.getLogger(__name__)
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
    last_sent_observation_count: int = 0


def resolve_assistant_backend() -> tuple[str, str, Any]:
    """Return ``(backend_mode, unavailable_detail, infer_fn)`` consistently across entrypoints."""
    backend_pref = env_get("GMS_ASSISTANT_BACKEND", "").strip().lower()
    kkagent_enabled = env_get("GMS_ASSISTANT_KKAGENT_ENABLED", "1").lower() not in {"0", "false", "off"}
    valid_backends = {"", "auto", "kkagent", "native", "rules"}
    if backend_pref not in valid_backends:
        return "rules", f"未知的 GMS_ASSISTANT_BACKEND 配置：{backend_pref}", None
    prefer_native = env_get("GMS_ASSISTANT_PREFER_NATIVE", "1").strip().lower() in {"1", "true", "yes", "on"}
    if backend_pref == "rules" or (not backend_pref and not kkagent_enabled and not prefer_native):
        return "rules", "模型驱动已禁用，使用规则路由", None
    native_ready = (
        backend_pref in {"", "auto", "native"}
        and native_runtime.native_available()
    )
    if prefer_native and backend_pref in {"", "auto"} and native_ready:
        return "native_ai", "", native_runtime.run_native_turn
    kkagent_ready = (
        backend_pref in {"", "auto", "kkagent"}
        and kkagent_enabled
        and bool(kkagent_bridge.availability()["available"])
    )
    if kkagent_ready:
        return "kkagent", "", kkagent_bridge.run_turn
    if native_ready:
        return "native_ai", "", native_runtime.run_native_turn
    if backend_pref == "native":
        detail = "本地模型不可用"
    elif backend_pref in {"", "auto"} and not kkagent_enabled:
        detail = "本地模型不可用（kkagent 已禁用）"
    elif backend_pref == "kkagent" and not kkagent_enabled:
        detail = "kkagent 已禁用"
    else:
        detail = "kkagent 未安装"
    return "rules", detail, None


def resolve_fallback_backend(primary_mode: str) -> tuple[str, Any] | None:
    """Return an alternate model backend when ``GMS_ASSISTANT_BACKEND`` allows auto fallback."""
    backend_pref = env_get("GMS_ASSISTANT_BACKEND", "").strip().lower()
    if backend_pref not in {"", "auto"}:
        return None
    kkagent_enabled = env_get("GMS_ASSISTANT_KKAGENT_ENABLED", "1").lower() not in {"0", "false", "off"}
    prefer_native = env_get("GMS_ASSISTANT_PREFER_NATIVE", "1").strip().lower() in {"1", "true", "yes", "on"}
    if primary_mode == "native_ai":
        if kkagent_enabled and bool(kkagent_bridge.availability()["available"]):
            return "kkagent", kkagent_bridge.run_turn
        return None
    if primary_mode == "kkagent":
        # Respect explicit native opt-out (GMS_ASSISTANT_PREFER_NATIVE=0) unless
        # the caller explicitly requested automatic cross-engine failover.
        if (backend_pref == "auto" or prefer_native) and native_runtime.native_available():
            return "native_ai", native_runtime.run_native_turn
        return None
    return None


# Keep operational state out of the JSON session/history payload, while also
# persisting checkpoints to SQLite so retries/elevations survive process restarts.
_checkpoints: dict[str, tuple[str, float, str, dict, PlanningState]] = {}


def _checkpoint_db_path() -> Path:
    return default_runtime_db_path()


def _serialize_state(state: PlanningState) -> str:
    payload = asdict(state)
    payload["successful_retrievals"] = sorted(state.successful_retrievals)
    return json.dumps(payload, ensure_ascii=False)


def _deserialize_state(raw: str) -> PlanningState:
    payload = json.loads(raw)
    return PlanningState(
        message=str(payload.get("message") or ""),
        observations=list(payload.get("observations") or []),
        completed=dict(payload.get("completed") or {}),
        rounds=int(payload.get("rounds") or 0),
        progress_id=str(payload.get("progress_id") or ""),
        automatic_retry_used=bool(payload.get("automatic_retry_used", False)),
        pending_call=payload.get("pending_call"),
        report_actions=list(payload.get("report_actions") or []),
        successful_retrievals=set(payload.get("successful_retrievals") or []),
        last_sent_observation_count=int(payload.get("last_sent_observation_count") or 0),
    )


def _persist_checkpoint(
    session_id: str,
    retry_id: str,
    expires_at_wall: float,
    owner_id: str,
    workspace_context: dict,
    state: PlanningState,
) -> None:
    try:
        get_runtime_store(_checkpoint_db_path()).save_checkpoint(
            session_id,
            retry_id,
            expires_at_wall,
            owner_id,
            json.dumps(workspace_context, ensure_ascii=False, sort_keys=True),
            _serialize_state(state),
        )
    except Exception:
        logger.warning(
            "[AssistantRecovery] failed to persist planning checkpoint for session %s",
            session_id,
            exc_info=True,
        )


def _load_persisted_checkpoint(session_id: str) -> tuple[str, float, str, dict, PlanningState] | None:
    path = _checkpoint_db_path()
    if not path.exists():
        return None
    try:
        loaded = get_runtime_store(path).load_checkpoint(session_id)
        if not loaded:
            return None
        retry_id, expires_at_wall, owner_id, workspace_raw, state_raw = loaded
        remaining = expires_at_wall - time.time()
        return (
            retry_id,
            time.monotonic() + remaining,
            owner_id,
            json.loads(workspace_raw),
            _deserialize_state(state_raw),
        )
    except Exception:
        logger.warning(
            "[AssistantRecovery] failed to load persisted planning checkpoint for session %s",
            session_id,
            exc_info=True,
        )
        return None


def _delete_persisted_checkpoint(session_id: str) -> None:
    path = _checkpoint_db_path()
    if not path.exists():
        return
    try:
        get_runtime_store(path).delete_checkpoint(session_id)
    except Exception:
        logger.warning(
            "[AssistantRecovery] failed to delete persisted planning checkpoint for session %s",
            session_id,
            exc_info=True,
        )


def discard(session_id: str) -> None:
    _checkpoints.pop(session_id, None)
    _delete_persisted_checkpoint(session_id)


def restore(session: dict, retry_id: str) -> PlanningState:
    saved = _checkpoints.get(session["session_id"])
    if saved is None:
        saved = _load_persisted_checkpoint(session["session_id"])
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
    data = {"kind": "agent_model_wait" if waiting else "agent_planning", "started_at": _now_iso()}
    if not state.progress_id:
        _append_step(session, "Agent 规划", status, detail, data)
        state.progress_id = session["steps"][-1]["id"]
        return
    # Appending messages/steps may replace records with redacted copies.
    step = next((item for item in session["steps"] if item["id"] == state.progress_id), None)
    if step is not None:
        update_step(session, step, status, detail, data)


def finish_progress(session: dict, state: PlanningState, status: str, detail: str) -> None:
    """One terminal transition, retaining the original start and stable step ID."""
    progress(session, state, status, detail)


def release_session_bridge(session: dict[str, Any] | None) -> None:
    """Release transient kkagent/native bridge session state when a Web session ends."""
    if not isinstance(session, dict):
        return
    bridge = session.pop("kkagent_bridge", None)
    if isinstance(bridge, dict):
        native_sid = str(bridge.get("native_session_id") or "")
        if native_sid:
            native_runtime.clear_native_session(native_sid)


async def infer(session: dict, state: PlanningState, context: Any, parse_decision):
    bridge = session.setdefault("kkagent_bridge", {})
    backend_mode, detail_err, runner = resolve_assistant_backend()
    if runner is None:
        from foundation.agent_runtime.turn_contract import AgentTurnResult

        return AgentTurnResult(ok=False, error=detail_err or "模型不可用", error_code="unavailable"), None
    retry_code = ""
    fallback_used = False
    fallback_from = ""
    while True:
        if fallback_from:
            detail = f"主引擎 {fallback_from} 异常，已自动切换至 {backend_mode} 继续规划第 {state.rounds + 1} 步"
        else:
            detail = _AUTOMATIC_RETRY_DETAILS.get(retry_code) or f"正在规划第 {state.rounds + 1} 步，等待模型响应"
        progress(session, state, "running", detail, waiting=True)
        backend_meta: dict[str, Any] = {
            "mode": backend_mode,
            "state": "fallback" if fallback_from else ("retrying" if retry_code else "thinking"),
        }
        if fallback_from:
            backend_meta["fallback_from"] = fallback_from
        session["agent_backend"] = backend_meta
        instruction = ("\n\n上一条响应无法解析。请只输出一个符合协议的 JSON 对象，省略 Markdown 围栏和前后文字。"
                       if retry_code == "invalid_response" else "")
        sid_key = "native_session_id" if backend_mode == "native_ai" else "kkagent_session_id"
        sid = str(bridge.get(sid_key) or "")
        resumed = bool(sid and state.rounds > 0 and not retry_code and not fallback_from)
        resolved_context = context(resumed) if callable(context) else str(context)
        call_kwargs: dict[str, Any] = {
            "session_id": sid,
            "context": resolved_context,
            "timeout_seconds": MODEL_TIMEOUT_SECONDS,
            "stop": lambda: session.get("status") == "cancelled",
        }
        if backend_mode == "native_ai":
            call_kwargs["resumed"] = resumed
        result = await runner(state.message + instruction, **call_kwargs)
        if result.session_id:
            bridge[sid_key] = result.session_id
        if session.get("status") == "cancelled":
            return result, None
        if result.ok:
            try:
                decision = parse_decision(result.text)
            except ValueError:
                result = replace(result, ok=False, text="", error="模型返回的规划格式无效",
                                 error_code="invalid_response")
            else:
                state.last_sent_observation_count = len(state.observations)
                progress(session, state, "running", "模型已响应，正在处理规划结果")
                return result, decision
        if result.error_code in _FRESH_SESSION_ERRORS:
            old_sid = str(bridge.pop(sid_key, "") or "")
            if backend_mode == "native_ai" and old_sid:
                native_runtime.clear_native_session(old_sid)
        if result.error_code in _AUTOMATIC_RETRY_DETAILS and not state.automatic_retry_used:
            # Retry inference only. Controller tool dispatch remains outside this loop.
            state.automatic_retry_used = True
            retry_code = result.error_code
            continue
        if not fallback_used and result.error_code != "cancelled":
            alternate = resolve_fallback_backend(backend_mode)
            if alternate is not None:
                fallback_from = backend_mode
                backend_mode, runner = alternate
                fallback_used = True
                retry_code = ""
                continue
        return result, None


def _checkpoint(session: dict, state: PlanningState) -> str:
    now = time.monotonic()
    for sid, saved in list(_checkpoints.items()):
        if saved[1] <= now:
            discard(sid)
    if len(_checkpoints) >= MAX_CHECKPOINTS:
        discard(next(iter(_checkpoints)))
    retry_id = uuid.uuid4().hex
    owner_id = str(session.get("owner_id") or "")
    workspace_context = deepcopy(session.get("workspace_context") or {})
    _checkpoints[session["session_id"]] = (
        retry_id, now + CHECKPOINT_TTL_SECONDS, owner_id,
        workspace_context, state,
    )
    _persist_checkpoint(
        session["session_id"],
        retry_id,
        time.time() + CHECKPOINT_TTL_SECONDS,
        owner_id,
        workspace_context,
        state,
    )
    session["agent_retry"] = {"id": retry_id}
    return retry_id


def _active_backend_mode(session: dict[str, Any]) -> str:
    mode = str(((session.get("agent_backend") or {}).get("mode")) or "").strip()
    if mode:
        return mode
    resolved_mode, _, _ = resolve_assistant_backend()
    return resolved_mode


def pause_for_elevation(session: dict, state: PlanningState, tool_name: str, tool_label: str, params: dict) -> None:
    state.pending_call = {"type": "call", "tool": tool_name, "params": deepcopy(params)}
    retry_id = _checkpoint(session, state)
    session["status"] = "awaiting_authorization"
    session["agent_retry"]["elevation_required"] = True
    session["agent_backend"] = {
        "mode": _active_backend_mode(session),
        "state": "awaiting_authorization",
        "detail": "等待管理员临时授权",
    }
    finish_progress(session, state, "warning", f"「{tool_label}」需要管理员临时授权，授权后继续本轮规划")
    _append_message(
        session, "assistant", f"「{tool_label}」需要管理员临时授权。点击下方按钮完成认证后，将继续查询并生成资源选择。",
        data={"quick_actions": [{"label": "管理员授权后继续", "action": "agent_elevate_retry", "params": {"retry_id": retry_id}}]},
    )


def fail(session: dict, state: PlanningState, detail: str, error_code: str = "failed", *, fallback_answer: str = "") -> None:
    session["agent_backend"] = {
        "mode": _active_backend_mode(session),
        "state": "timeout" if error_code in {"timeout", "llm_timeout"} else "failed",
        "detail": detail,
    }
    if fallback_answer:
        finish_progress(session, state, "warning", detail)
        _append_message(session, "assistant", fallback_answer)
        return
    retry_id = _checkpoint(session, state)
    finish_progress(session, state, "warning", detail + "；已保留本轮进度，可重试")
    _append_message(
        session, "assistant", detail + "。本轮规划尚未完成，已保留查询结果和操作回执，点击下方按钮继续。",
        data={"quick_actions": [{"label": "重试本轮规划", "action": "agent_retry", "params": {"retry_id": retry_id}}]},
    )


def operation_key(tool_name: str, params: dict) -> str:
    encoded = json.dumps([tool_name, params], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
