"""Native AI runtime for Personal Assistant via ``foundation.ai.ModelGateway``.

Uses ``foundation.ai`` directly (OpenAI/Anthropic provider chain from
``ai_models`` config) by default whenever a valid provider is configured, so
the Personal Assistant runs natively without requiring the external ``kkagent``
CLI binary. Set ``GMS_ASSISTANT_NATIVE_FALLBACK=0`` to explicitly disable the
native runtime and fall back to deterministic rules only.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable

from features.assistant.kkagent_bridge import BridgeTurnResult
from foundation.ai import CompletionRequest, get_model_gateway, provider_catalog
from foundation.config.runtime_env import env_get


_NATIVE_SYSTEM_PROMPT = (
    "你是 GMS 远程测试平台的私人助理规划引擎。请严格遵循上下文中的 protocol "
    "协议，只输出一个合法 JSON 对象（不要使用 Markdown 围栏或多余解释文字）。"
    "所有工具调用都由平台 Controller 执行并授权；回答使用简洁中文。"
)


def native_available() -> bool:
    """Return True when native AI runtime is not explicitly disabled and a provider is configured."""
    if env_get("GMS_ASSISTANT_NATIVE_FALLBACK", "1").strip().lower() in {"0", "false", "off", "no"}:
        return False
    order, _ = provider_catalog()
    return bool(order)


async def run_native_turn(
    prompt: str,
    *,
    session_id: str = "",
    context: str = "",
    timeout_seconds: int = 120,
    stop: Callable[[], bool] | None = None,
) -> BridgeTurnResult:
    """Execute one Personal Assistant planning turn via ``foundation.ai.ModelGateway``."""
    started = time.monotonic()
    user_content = f"上下文 JSON:\n{context}\n\n用户目标:\n{prompt}" if context else prompt
    req = CompletionRequest(
        user_prompt=user_content,
        system_prompt=_NATIVE_SYSTEM_PROMPT,
        profile="structured_json",
        timeout=max(10, min(int(timeout_seconds), 180)),
        max_retries=1,
        stop=stop,
    )
    response = await asyncio.to_thread(get_model_gateway().complete, req)
    elapsed_ms = int((time.monotonic() - started) * 1000)
    resolved_sid = session_id or f"native-{uuid.uuid4().hex[:12]}"

    if response.status == "unconfigured":
        return BridgeTurnResult(
            ok=False,
            session_id=session_id,
            error="未配置可用的 AI Provider（ai_models.enabled/providers）",
            error_code="provider_unconfigured",
            elapsed_ms=elapsed_ms,
        )
    if response.stopped:
        return BridgeTurnResult(
            ok=False,
            session_id=resolved_sid,
            error="已取消本轮推理",
            error_code="cancelled",
            exit_confirmed=bool(response.exit_confirmed),
            elapsed_ms=elapsed_ms,
        )
    if response.success and response.text.strip():
        return BridgeTurnResult(
            ok=True,
            text=response.text,
            session_id=resolved_sid,
            elapsed_ms=elapsed_ms,
        )
    error_text = str(response.error or "原生 AI 推理返回空响应")
    error_code = "empty_response" if response.success else (
        "timeout" if "超时" in error_text or "timeout" in error_text.lower() else "provider_error"
    )
    return BridgeTurnResult(
        ok=False,
        session_id=resolved_sid,
        error=error_text,
        error_code=error_code,
        elapsed_ms=elapsed_ms,
    )
