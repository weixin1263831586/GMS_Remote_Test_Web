"""Native AI runtime fallback for Personal Assistant when kkagent is unavailable.

Uses ``foundation.ai_runtime`` directly (OpenAI/Anthropic provider chain from
``ai_models`` config) so the Personal Assistant can continue multi-step JSON
planning even without the external ``kkagent`` CLI binary. Opt-in via
``GMS_ASSISTANT_NATIVE_FALLBACK=1`` so deployments expecting deterministic
rules-only fallback when ``kkagent`` is absent preserve existing behavior.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable
from typing import Any

from features.assistant.kkagent_bridge import BridgeTurnResult
from foundation.ai_runtime import call_provider_chain, invoke_chat_completion
from foundation.config import config_manager
from foundation.runtime_env import env_get


_NATIVE_SYSTEM_PROMPT = (
    "你是 GMS 远程测试平台的私人助理规划引擎。请严格遵循上下文中的 protocol "
    "协议，只输出一个合法 JSON 对象（不要使用 Markdown 围栏或多余解释文字）。"
    "所有工具调用都由平台 Controller 执行并授权；回答使用简洁中文。"
)


def _provider_catalog() -> tuple[list[str], dict[str, dict[str, Any]]]:
    config = config_manager.load_config() or {}
    ai_cfg = config.get("ai_models") if isinstance(config, dict) else None
    if not isinstance(ai_cfg, dict) or not ai_cfg.get("enabled"):
        return [], {}
    providers = ai_cfg.get("providers")
    if not isinstance(providers, dict) or not providers:
        return [], {}
    order: list[str] = []
    primary = str(ai_cfg.get("primary_provider") or "").strip()
    if primary and primary in providers:
        order.append(primary)
    for item in ai_cfg.get("fallback_providers") or []:
        name = str(item or "").strip()
        if name and name in providers and name not in order:
            order.append(name)
    for name in providers:
        if name not in order:
            order.append(name)
    valid_order = [
        name
        for name in order
        if isinstance(providers.get(name), dict)
        and providers[name].get("base_url")
        and providers[name].get("model")
    ]
    return valid_order, providers


def native_available() -> bool:
    """Return True when native AI fallback is enabled and a valid provider is configured."""
    if env_get("GMS_ASSISTANT_NATIVE_FALLBACK", "0").strip().lower() not in {"1", "true", "on"}:
        return False
    order, _ = _provider_catalog()
    return bool(order)


async def run_native_turn(
    prompt: str,
    *,
    session_id: str = "",
    context: str = "",
    timeout_seconds: int = 120,
    stop: Callable[[], bool] | None = None,
) -> BridgeTurnResult:
    """Execute one Personal Assistant planning turn via foundation.ai_runtime."""
    started = time.monotonic()
    order, providers = _provider_catalog()
    if not order:
        return BridgeTurnResult(
            ok=False,
            session_id=session_id,
            error="未配置可用的 AI Provider（ai_models.enabled/providers）",
            error_code="provider_unconfigured",
            elapsed_ms=int((time.monotonic() - started) * 1000),
        )

    user_content = f"上下文 JSON:\n{context}\n\n用户目标:\n{prompt}" if context else prompt
    messages = [{"role": "user", "content": user_content}]

    def _invoke(provider_name: str, provider_cfg: dict[str, Any]) -> dict[str, Any]:
        completion = invoke_chat_completion(
            provider_name,
            provider_cfg,
            messages=messages,
            system_prompt=_NATIVE_SYSTEM_PROMPT,
            timeout=max(10, min(int(timeout_seconds), 180)),
            max_retries=1,
            stop=stop,
        )
        return {
            "success": completion.success,
            "text": completion.text,
            "error": completion.error,
            "stopped": completion.stopped,
            "exit_confirmed": completion.exit_confirmed,
        }

    chain_result = await asyncio.to_thread(call_provider_chain, order, providers, _invoke)
    elapsed_ms = int((time.monotonic() - started) * 1000)
    resolved_sid = session_id or f"native-{uuid.uuid4().hex[:12]}"

    if chain_result.get("stopped"):
        return BridgeTurnResult(
            ok=False,
            session_id=resolved_sid,
            error="已取消本轮推理",
            error_code="cancelled",
            exit_confirmed=bool(chain_result.get("exit_confirmed", True)),
            elapsed_ms=elapsed_ms,
        )
    if chain_result.get("success") and str(chain_result.get("text") or "").strip():
        return BridgeTurnResult(
            ok=True,
            text=str(chain_result["text"]),
            session_id=resolved_sid,
            elapsed_ms=elapsed_ms,
        )
    error_text = str(chain_result.get("error") or "原生 AI 推理返回空响应")
    error_code = "empty_response" if chain_result.get("success") else (
        "timeout" if "超时" in error_text or "timeout" in error_text.lower() else "provider_error"
    )
    return BridgeTurnResult(
        ok=False,
        session_id=resolved_sid,
        error=error_text,
        error_code=error_code,
        elapsed_ms=elapsed_ms,
    )
