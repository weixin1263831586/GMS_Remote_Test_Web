"""High-speed native multi-turn + tool-calling AI runtime via ``foundation.ai``.

Uses ``foundation.ai.ModelGateway`` directly (OpenAI/Anthropic provider chain
from ``ai_models`` config) with protocol-level ``tools`` / ``tool_calls``
support and TTL-bounded multi-turn ``messages`` memory per session, eliminating
per-round CLI subprocess overhead while preserving the exact Controller-side
JSON decision contract and authorization boundary.

Set ``GMS_ASSISTANT_BACKEND=native`` (or ``GMS_ASSISTANT_PREFER_NATIVE=1`` with
``auto``) to route directly through this native engine.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Callable
from typing import Any

from foundation.agent_runtime.turn_contract import AgentTurnResult
from foundation.ai import CompletionRequest, get_model_gateway, provider_catalog
from foundation.config.runtime_env import env_get
from foundation.storage.cache import TTLCache

from .runtime_store import default_runtime_db_path, get_runtime_store


logger = logging.getLogger(__name__)


_NATIVE_SYSTEM_PROMPT = (
    "你是 GMS 远程测试平台的私人助理规划引擎。你可以优先通过函数工具调用"
    "（或当模型不支持 tools 时严格输出单个合法 JSON 对象，不用 Markdown 围栏）"
    "决定下一步动作。需要并发执行多条只读查询时优先使用 batch_tools 或在单轮发起"
    "多个 call_tool；检索大型测试日志或运行中集群任务日志时优先使用 test_logs_slice / cluster_job_logs_slice 按关键字或分页切片，"
    "不要尝试整份读取大日志；遇到超出 Web 沙箱边界的宿主/源码/单分区刷机排障时使用 assistant_kkagent_handoff 生成交接包；所有工具调用都由平台 Controller 执行并授权；回答使用简洁中文。"
)

_MAX_SESSION_MESSAGES = 18  # system + initial user goal + up to 8 (assistant, user) pairs
_NATIVE_SESSION_TTL_SECONDS = 1800
_native_sessions: TTLCache[str, list[dict[str, Any]]] = TTLCache(_NATIVE_SESSION_TTL_SECONDS, max_entries=256)

_ASSISTANT_NATIVE_TOOLS: tuple[dict[str, Any], ...] = (
    {
        "type": "function",
        "function": {
            "name": "call_tool",
            "description": "调用单个平台受控工具（支持参数发现与执行；需确认的写操作会转入待确认计划）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "tool": {"type": "string", "description": "工具目录中的精确工具名"},
                    "params": {"type": "object", "description": "工具参数字典"},
                },
                "required": ["tool"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "batch_tools",
            "description": "并发执行最多 6 条只读查询工具（如文档检索与 test_preflight_check 前置体检）。禁止包含写操作或需确认工具。",
            "parameters": {
                "type": "object",
                "properties": {
                    "calls": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "tool": {"type": "string"},
                                "params": {"type": "object"},
                            },
                            "required": ["tool"],
                        },
                    },
                },
                "required": ["calls"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "discover_tools",
            "description": "按关键词检索工具完整参数定义。",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "describe_tools",
            "description": "获取指定工具列表的完整参数 schema。",
            "parameters": {
                "type": "object",
                "properties": {"tools": {"type": "array", "items": {"type": "string"}}},
                "required": ["tools"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "generate_workflow",
            "description": "生成 ATS 多阶段（构建/烧写/AOA/测试）待确认工作流计划。",
            "parameters": {
                "type": "object",
                "properties": {
                    "entities": {
                        "type": "object",
                        "properties": {
                            "device_serials": {"type": "array", "items": {"type": "string"}},
                            "flash_skip": {"type": "boolean"},
                            "firmware_share_id": {"type": "string"},
                            "aoa_profile": {"type": "string"},
                            "flash_only": {"type": "boolean"},
                            "test_type": {"type": "string"},
                            "test_module": {"type": "string"},
                            "retry_count": {"type": "integer"},
                        },
                    },
                },
                "required": ["entities"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ask_user",
            "description": "缺少关键参数时向用户提问或提供可选资源下拉列表。",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "fields": {"type": "array", "items": {"type": "object"}},
                },
                "required": ["text", "fields"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "final_answer",
            "description": "基于已有工具证据给出最终中文回答。",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "claims": {"type": "array", "items": {"type": "object"}},
                    "unresolved": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "navigate_page",
            "description": "打开指定平台 Web 页面。",
            "parameters": {
                "type": "object",
                "properties": {
                    "page": {"type": "string"},
                    "text": {"type": "string"},
                },
                "required": ["page"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "policy_lookup",
            "description": "查询 Google Partner / GMS / MADA / EDLA / VSR 授权政策原文。",
            "parameters": {
                "type": "object",
                "properties": {"keywords": {"type": "string"}},
                "required": ["keywords"],
            },
        },
    },
)

_NATIVE_TOOL_TYPE_MAP = {
    "call_tool": "call",
    "batch_tools": "batch",
    "discover_tools": "discover",
    "describe_tools": "describe",
    "generate_workflow": "workflow",
    "ask_user": "question",
    "final_answer": "answer",
    "navigate_page": "navigate",
    "policy_lookup": "policy_lookup",
}


def clear_native_session(session_id: str) -> None:
    """Drop cached and persisted multi-turn messages for one native assistant session."""
    if not session_id:
        return
    _native_sessions.invalidate(session_id)
    db_path = default_runtime_db_path()
    if not db_path.exists():
        return
    try:
        get_runtime_store(db_path).delete_native_messages(session_id)
    except Exception:
        logger.warning("[NativeRuntime] failed to delete persisted session %s", session_id, exc_info=True)


def native_available() -> bool:
    """Return True when native AI runtime is not explicitly disabled and a provider is configured."""
    if env_get("GMS_ASSISTANT_NATIVE_FALLBACK", "1").strip().lower() in {"0", "false", "off", "no"}:
        return False
    order, _ = provider_catalog()
    return bool(order)


def _trim_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if len(messages) <= _MAX_SESSION_MESSAGES:
        return messages
    head = messages[:2]
    tail_budget = max(2, _MAX_SESSION_MESSAGES - len(head))
    return head + messages[-tail_budget:]


def _decision_text_from_tool_calls(tool_calls: tuple[dict[str, Any], ...]) -> str:
    """Convert native wire ``tool_calls`` into the normalized Controller decision JSON."""
    if not tool_calls:
        return ""
    if len(tool_calls) > 1 and all(item.get("name") == "call_tool" for item in tool_calls):
        calls = [
            {
                "tool": str((item.get("arguments") or {}).get("tool") or ""),
                "params": (item.get("arguments") or {}).get("params") or {},
            }
            for item in tool_calls
        ]
        return json.dumps({"type": "batch", "calls": calls}, ensure_ascii=False, separators=(",", ":"))
    first = tool_calls[0]
    name = str(first.get("name") or "")
    args = dict(first.get("arguments") or {})
    mapped = _NATIVE_TOOL_TYPE_MAP.get(name)
    if mapped:
        payload: dict[str, Any] = {"type": mapped, **args}
        if mapped == "call" and "params" not in payload:
            payload["params"] = {}
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return json.dumps({"type": "call", "tool": name, "params": args}, ensure_ascii=False, separators=(",", ":"))


def _load_persisted_native_messages(db_path: Any, session_id: str) -> list[dict[str, Any]] | None:
    if not db_path.exists():
        return None
    return get_runtime_store(db_path).load_native_messages(session_id)


def _save_persisted_native_messages(
    db_path: Any,
    session_id: str,
    messages: list[dict[str, Any]],
    ttl_seconds: float,
) -> None:
    get_runtime_store(db_path).save_native_messages(
        session_id, messages, ttl_seconds=ttl_seconds,
    )


async def run_native_turn(
    prompt: str,
    *,
    session_id: str = "",
    context: str = "",
    resumed: bool = False,
    timeout_seconds: int = 120,
    stop: Callable[[], bool] | None = None,
) -> AgentTurnResult:
    """Execute one Personal Assistant planning turn via ``foundation.ai.ModelGateway``."""
    started = time.monotonic()
    resolved_sid = session_id or f"native-{uuid.uuid4().hex[:12]}"
    existing: list[dict[str, Any]] | None = None
    if session_id and resumed:
        existing = _native_sessions.get(resolved_sid)
        if existing is None:
            db_path = default_runtime_db_path()
            try:
                existing = await asyncio.to_thread(
                    _load_persisted_native_messages, db_path, resolved_sid,
                )
                if existing is not None:
                    _native_sessions.set(resolved_sid, existing)
            except Exception:
                logger.warning("[NativeRuntime] failed to restore persisted session %s", resolved_sid, exc_info=True)

    if existing and len(existing) >= 2:
        delta_content = (
            f"增量观测 JSON:\n{context}\n\n请根据最新观测决定下一步动作。"
            if context else prompt
        )
        messages = _trim_messages([*existing, {"role": "user", "content": delta_content}])
    else:
        user_content = f"上下文 JSON:\n{context}\n\n用户目标:\n{prompt}" if context else prompt
        messages = [
            {"role": "system", "content": _NATIVE_SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ]

    use_tools = env_get("GMS_ASSISTANT_NATIVE_TOOLS", "1").strip().lower() not in {"0", "false", "off"}
    gateway = get_model_gateway()
    req = CompletionRequest(
        messages=messages,
        system_prompt=_NATIVE_SYSTEM_PROMPT,
        tools=_ASSISTANT_NATIVE_TOOLS if use_tools else None,
        tool_choice="auto" if use_tools else None,
        profile="structured_json",
        timeout=max(10, min(int(timeout_seconds), 180)),
        max_retries=1,
        stop=stop,
    )
    response = await asyncio.to_thread(gateway.complete, req)

    # Seamless fallback if upstream OpenAI-compatible proxy rejects ``tools`` schema with HTTP 400/422.
    if not response.success and use_tools and getattr(response, "status_code", 0) in {400, 422}:
        fallback_req = CompletionRequest(
            messages=messages,
            system_prompt=_NATIVE_SYSTEM_PROMPT,
            profile="structured_json",
            timeout=max(10, min(int(timeout_seconds), 180)),
            max_retries=1,
            stop=stop,
        )
        response = await asyncio.to_thread(gateway.complete, fallback_req)

    elapsed_ms = int((time.monotonic() - started) * 1000)

    if response.status == "unconfigured":
        return AgentTurnResult(
            ok=False,
            session_id=session_id,
            error="未配置可用的 AI Provider（ai_models.enabled/providers）",
            error_code="provider_unconfigured",
            elapsed_ms=elapsed_ms,
        )
    if response.stopped:
        return AgentTurnResult(
            ok=False,
            session_id=resolved_sid,
            error="已取消本轮推理",
            error_code="cancelled",
            exit_confirmed=bool(response.exit_confirmed),
            elapsed_ms=elapsed_ms,
        )

    decision_text = _decision_text_from_tool_calls(getattr(response, "tool_calls", ()) or ())
    if not decision_text:
        decision_text = str(response.text or "").strip()

    if response.success and decision_text:
        updated = _trim_messages([*messages, {"role": "assistant", "content": decision_text}])
        _native_sessions.set(resolved_sid, updated)
        try:
            await asyncio.to_thread(
                _save_persisted_native_messages,
                default_runtime_db_path(),
                resolved_sid,
                updated,
                _NATIVE_SESSION_TTL_SECONDS,
            )
        except Exception:
            logger.warning("[NativeRuntime] failed to persist session %s", resolved_sid, exc_info=True)
        return AgentTurnResult(
            ok=True,
            text=decision_text,
            session_id=resolved_sid,
            elapsed_ms=elapsed_ms,
        )
    error_text = str(response.error or "原生 AI 推理返回空响应")
    error_code = "empty_response" if response.success else (
        "timeout" if "超时" in error_text or "timeout" in error_text.lower() else "provider_error"
    )
    return AgentTurnResult(
        ok=False,
        session_id=resolved_sid,
        error=error_text,
        error_code=error_code,
        elapsed_ms=elapsed_ms,
    )
