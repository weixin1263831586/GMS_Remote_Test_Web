"""Unified, framework-independent AI invocation and diagnosis runtime kernel.

Consolidates provider credential resolution, OpenAI/Anthropic HTTP transport,
thinking-control downgrade retry, stop-aware cancellation, transient retry,
failover chain execution, and structured JSON extraction into ``foundation``
so ``features/kkagent``, ``features/reports``, ``features/redmine``, and
``features/assistant`` share one execution kernel without circular feature
imports.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import requests

from foundation.outbound import create_http_session
from foundation.redaction import redact_sensitive_text
from foundation.runtime_env import env_get
from foundation.security import positive_int as _positive_int


logger = logging.getLogger(__name__)

API_FORMAT_ANTHROPIC = "anthropic"  # /v1/messages 端点
API_FORMAT_OPENAI = "openai"  # /v1/chat/completions 端点

_THINKING_CONTROL_KEYS = ("disable_thinking", "skip_reasoning", "enable_thinking")
_ALWAYS_THINKING_MARKERS = (
    "不支持关闭思考",
    "始终思考",
    "disable_thinking",
    "enable_thinking",
    "thinking mode",
    "reasoning",
    "thinking",
)
# 仅当 base_url 以版本段结尾时（/v1、GLM 的 /v4 等）才不再补默认 /v1，
# 否则 https://api.anthropic.com/v1 会拼出 /v1/v1/messages。
_VERSION_TAIL_RE = re.compile(r"/v\d+$")

# 常开思考模型的拒绝通常表现为 400/404/422 校验错误；限定这些状态码，
# 避免错误文案偶然包含关键词时把 401/5xx 的准确错误替换成重试结果。
_THINKING_RETRY_STATUSES = frozenset({400, 404, 422})

_OUTPUT_DEFAULT = 2000
_TRUNCATED_REASONS = frozenset({"length", "max_tokens"})
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S | re.I)


def is_local_provider(provider_name: str, config: dict[str, Any]) -> bool:
    """Return True when a provider targets localhost, RFC1918 LAN, or a local name."""
    base_url = str(config.get("base_url") or "")
    host = (urlparse(base_url).hostname or "").lower()
    try:
        address = ipaddress.ip_address(host)
        local_address = address.is_private or address.is_loopback
    except ValueError:
        local_address = False
    return (
        "local" in str(provider_name or "").lower()
        or host in {"localhost", "0.0.0.0"}
        or local_address
    )


def _credential(value: object) -> str:
    text = str(value or "").strip()
    return "" if "${" in text else text


def provider_api_key(provider_name: str, config: dict[str, Any]) -> str:
    """Resolve inline/env credentials consistently for HTTP and headless calls."""
    api_key = _credential(config.get("api_key"))
    if not api_key and config.get("api_key_env"):
        api_key = _credential(env_get(str(config["api_key_env"]), ""))
    if not api_key and is_local_provider(provider_name, config):
        api_key = _credential(env_get("GMS_LOCAL_AI_API_KEY", ""))
    return api_key


def auth_headers(
    provider_name: str,
    config: dict[str, Any],
    header_name: str = "Authorization",
) -> dict[str, str]:
    """Build provider authentication headers or raise a redacted ValueError."""
    api_key = provider_api_key(provider_name, config)
    local = is_local_provider(provider_name, config)
    if not api_key and local and config.get("auth_required") is False:
        return {}
    if not api_key:
        raise ValueError(
            f"{provider_name} API密钥未配置（请在 ai_models.providers.{provider_name}"
            f".api_key 或环境变量 GMS_LOCAL_AI_API_KEY 中设置）"
        )
    if header_name == "x-api-key":
        return {"x-api-key": api_key}
    return {"Authorization": f"Bearer {api_key}"}


def _error_message(response) -> str:
    """提取提供商错误文案；JSON 结构不符时回退到响应体片段。"""
    try:
        payload = response.json()
    except Exception:
        return (response.text or "")[:300]
    if not isinstance(payload, dict):
        return (response.text or "")[:300]
    error = payload.get("error")
    if isinstance(error, dict):
        return str(error.get("message") or "")
    if isinstance(error, str):
        return error
    return (response.text or "")[:300]


def rejects_disabling_thinking(error_text: str) -> bool:
    text = (error_text or "").lower()
    return any(marker in text for marker in _ALWAYS_THINKING_MARKERS)


def api_format_for(provider_name: str, config: dict[str, Any]) -> str:
    """返回提供商使用的 Anthropic 或 OpenAI API 格式。"""
    api_format = config.get("api_format")
    if api_format:
        return str(api_format)

    base_url = str(config.get("base_url") or "")
    if "anthropic" in base_url.lower() or base_url.endswith("/messages"):
        return API_FORMAT_ANTHROPIC

    return API_FORMAT_OPENAI


def endpoint_url(base_url: str, api_format: str) -> str:
    """按 API 格式补全端点；已带端点后缀的 base_url 原样使用。"""
    base = (base_url or "").rstrip("/")
    if api_format == API_FORMAT_ANTHROPIC:
        if base.endswith("/messages"):
            return base
        if _VERSION_TAIL_RE.search(base):
            return f"{base}/messages"
        return f"{base}/v1/messages"
    if base.endswith(("/chat/completions", "/completions")):
        return base
    if _VERSION_TAIL_RE.search(base):
        return f"{base}/chat/completions"
    return f"{base}/v1/chat/completions"


def build_chat_request(
    provider_name: str,
    provider_config: dict[str, Any],
    *,
    messages: list[dict[str, Any]],
    max_tokens: int,
    system_prompt: str = "",
) -> tuple[str, dict[str, str], dict[str, Any], str]:
    """构造一次补全请求的 ``(url, headers, data, api_format)``。"""
    api_format = api_format_for(provider_name, provider_config)
    base_url = provider_config["base_url"]
    model = provider_config["model"]

    if api_format == API_FORMAT_ANTHROPIC:
        url = endpoint_url(base_url, api_format)
        headers = {
            **auth_headers(provider_name, provider_config, "x-api-key"),
            "Content-Type": "application/json",
            "anthropic-version": "2023-06-01",
        }
        chat_messages = [
            message for message in messages if str(message.get("role") or "") != "system"
        ]
        data: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "messages": chat_messages,
            "disable_thinking": True,
            "skip_reasoning": True,
        }
        if system_prompt:
            data["system"] = system_prompt
        data = {key: value for key, value in data.items() if value is not None}
    else:
        url = endpoint_url(base_url, api_format)
        headers = {
            **auth_headers(provider_name, provider_config),
            "Content-Type": "application/json",
        }
        data = {
            "model": model,
            "messages": messages,
            "temperature": provider_config.get("temperature", 0.3),
            "max_tokens": max_tokens,
            "disable_thinking": True,
            "skip_reasoning": True,
            "enable_thinking": False,
        }
    return url, headers, data, api_format


class ModelCallStoppedError(Exception):
    """The caller cancelled while the provider connection was still open."""

    def __init__(self, exited: bool = True):
        super().__init__("model call stopped")
        self.exited = exited


def _post_once(session, url, headers, data, api_format, timeout, options):
    response = session.post(
        url,
        headers={"Connection": "keep-alive", **headers},
        json=data,
        timeout=timeout,
        **options,
    )
    if response.status_code in _THINKING_RETRY_STATUSES and rejects_disabling_thinking(
        _error_message(response)
    ):
        retry_data = {k: v for k, v in data.items() if k not in _THINKING_CONTROL_KEYS}
        if api_format != API_FORMAT_ANTHROPIC:
            retry_data["reasoning_effort"] = "low"
        response = session.post(
            url,
            headers={"Connection": "keep-alive", **headers},
            json=retry_data,
            timeout=timeout,
            **options,
        )
    return response


def post_chat(
    url: str,
    headers: dict[str, str],
    data: dict[str, Any],
    api_format: str,
    timeout: int = 60,
    *,
    allow_redirects: bool = True,
    direct: bool = False,
    stop: Callable[[], bool] | None = None,
    stop_poll_seconds: float = 0.2,
    session_factory: Callable[..., Any] = create_http_session,
):
    """POST one completion through the shared HTTP session factory."""
    options = {} if allow_redirects else {"allow_redirects": False}
    session = session_factory(trust_env=not direct)
    if stop is None:
        try:
            return _post_once(session, url, headers, data, api_format, timeout, options)
        finally:
            session.close()

    done = threading.Event()
    box: dict[str, Any] = {}

    def run():
        try:
            box["response"] = _post_once(
                session, url, headers, data, api_format, timeout, options
            )
        except Exception as exc:
            box["error"] = exc
        finally:
            done.set()

    thread = threading.Thread(target=run, name="model-gateway-post", daemon=True)
    thread.start()
    try:
        while not done.wait(stop_poll_seconds):
            if stop():
                session.close()
                raise ModelCallStoppedError(exited=done.wait(5))
        if stop():
            raise ModelCallStoppedError()
        if "error" in box:
            raise box["error"]
        return box["response"]
    finally:
        session.close()


def output_budget(
    provider: dict[str, Any] | None,
    requested: int | None = None,
    *,
    ceiling: int | None = None,
) -> int:
    """One output-token budget for every completion."""
    configured = _positive_int((provider or {}).get("max_tokens"))
    asked = _positive_int(requested)
    limit = asked or configured or _OUTPUT_DEFAULT
    if configured:
        limit = min(limit, configured)
    if ceiling is not None:
        capped = _positive_int(ceiling)
        if capped:
            limit = min(limit, capped)
    return max(1, limit)


@dataclass(frozen=True)
class CompletionResult:
    """One completion outcome. ``state`` is completed, truncated, stopped, or failed."""

    success: bool
    text: str = ""
    error: str = ""
    status_code: int = 0
    finish_reason: str = ""
    truncated: bool = False
    stopped: bool = False
    exit_confirmed: bool = True

    @property
    def state(self) -> str:
        if self.stopped:
            return "stopped" if self.exit_confirmed else "stop_unconfirmed"
        if not self.success:
            return "failed"
        if self.truncated:
            return "truncated"
        return "completed"


def stopped_completion(*, exited: bool = True) -> CompletionResult:
    return CompletionResult(
        success=False,
        stopped=True,
        exit_confirmed=exited,
        error="stopped" if exited else "stop_unconfirmed",
    )


def stopped_gateway_result(*, exited: bool = True) -> dict[str, Any]:
    """One stopped completion payload, shared by text, RAG, vision and diagnosis."""
    completion = stopped_completion(exited=exited)
    payload: dict[str, Any] = {
        "success": False,
        "stopped": True,
        "exit_confirmed": exited,
        "status": completion.state,
        "error": "已停止" if exited else "已请求停止，但底层请求线程尚未确认退出",
    }
    if not exited:
        payload["unconfirmed_exit"] = True
    return payload


def _finish_reason(payload: dict[str, Any], api_format: str) -> str:
    if api_format == API_FORMAT_ANTHROPIC:
        return str(payload.get("stop_reason") or "")
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return ""
    return str(choices[0].get("finish_reason") or "")


def _extract_completion_text(payload: dict[str, Any], api_format: str) -> str | None:
    """Distinguish invalid provider envelopes from valid, possibly empty text."""
    if api_format == API_FORMAT_ANTHROPIC:
        items = payload.get("content")
        if not isinstance(items, list):
            return None
        if any(not isinstance(part, dict) for part in items):
            return None
        if any("text" in part and not isinstance(part["text"], str) for part in items):
            return None
        if len(items) <= 1:
            return items[0].get("text", "") if items else ""
        return "\n".join(
            part["text"]
            for part in items
            if part.get("type") == "text" and part.get("text")
        )

    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None
    choice = choices[0]
    message = choice.get("message") or {}
    if not isinstance(message, dict):
        return None
    fields = (
        message.get("content"),
        message.get("reasoning"),
        message.get("reasoning_content"),
        choice.get("text"),
    )
    if any(value is not None and not isinstance(value, str) for value in fields):
        return None
    if (
        not any(key in message for key in ("content", "reasoning", "reasoning_content"))
        and "text" not in choice
    ):
        return None
    return next((value for value in fields if value), "")


def interpret_chat_response(response, api_format: str) -> CompletionResult:
    """Read one provider response into the shared completion result."""
    status_code = _positive_int(getattr(response, "status_code", 0))
    if status_code != 200:
        return CompletionResult(
            success=False, status_code=status_code, error=_error_message(response)
        )
    try:
        payload = response.json()
    except Exception:
        return CompletionResult(
            success=False, status_code=status_code, error="response is not JSON"
        )
    if not isinstance(payload, dict):
        return CompletionResult(
            success=False, status_code=status_code, error="response is not an object"
        )
    text = _extract_completion_text(payload, api_format)
    if text is None:
        return CompletionResult(
            success=False,
            status_code=status_code,
            error="invalid completion response",
        )
    reason = _finish_reason(payload, api_format)
    return CompletionResult(
        success=True,
        text=text if isinstance(text, str) else "",
        status_code=status_code,
        finish_reason=reason,
        truncated=reason in _TRUNCATED_REASONS,
    )


def parse_response_text(payload: dict[str, Any], api_format: str) -> str:
    """Extract shared provider text without promoting malformed JSON to an answer."""
    return _extract_completion_text(payload, api_format) or ""


def extract_json_object(
    text: str,
    *,
    required_keys: tuple[str, ...] = (),
) -> dict[str, Any] | None:
    """Extract the best JSON object from model output (handles fences & thinking preambles)."""
    raw = str(text or "").strip()
    if not raw:
        return None

    candidates: list[str] = []
    # If reasoning preamble exists, prefer the JSON block appearing after it.
    lower = raw.lower()
    thinking_pos = lower.find("thinking process")
    if thinking_pos >= 0:
        tail = raw[thinking_pos + len("thinking process") :]
        start = tail.find("{")
        end = tail.rfind("}")
        if 0 <= start < end:
            candidates.append(tail[start : end + 1])

    for match in _FENCED_JSON_RE.finditer(raw):
        candidates.append(match.group(1))

    candidates.append(raw)
    first_brace = raw.find("{")
    last_brace = raw.rfind("}")
    if 0 <= first_brace < last_brace:
        candidates.append(raw[first_brace : last_brace + 1])

    for snippet in candidates:
        try:
            parsed = json.loads(snippet)
            if isinstance(parsed, str):
                parsed = json.loads(parsed)
        except Exception:
            continue
        if not isinstance(parsed, dict):
            continue
        if required_keys and not all(key in parsed for key in required_keys):
            continue
        return parsed
    return None


def invoke_chat_completion(
    provider_name: str,
    provider_config: dict[str, Any],
    *,
    messages: list[dict[str, Any]],
    max_tokens: int | None = None,
    system_prompt: str = "",
    timeout: int = 60,
    max_retries: int = 1,
    retry_delay: float = 1.0,
    allow_redirects: bool = True,
    direct: bool = False,
    stop: Callable[[], bool] | None = None,
    post_fn: Callable[..., Any] | None = None,
) -> CompletionResult:
    """Execute one provider completion with unified stop, retry, and response handling."""
    if stop is not None and stop():
        return stopped_completion(exited=True)

    base_url = provider_config.get("base_url")
    model = provider_config.get("model")
    if not base_url:
        return CompletionResult(success=False, error=f"{provider_name} base_url 未配置")
    if not model:
        return CompletionResult(success=False, error=f"{provider_name} 模型未配置")

    try:
        url, headers, data, api_format = build_chat_request(
            provider_name,
            provider_config,
            messages=messages,
            max_tokens=output_budget(provider_config, max_tokens),
            system_prompt=system_prompt,
        )
    except ValueError as exc:
        return CompletionResult(success=False, error=redact_sensitive_text(exc))

    attempts = max(1, int(max_retries))
    delay = float(retry_delay)
    response = None

    for attempt in range(attempts):
        if stop is not None and stop():
            return stopped_completion(exited=True)
        try:
            if post_fn is not None:
                response = post_fn(
                    url,
                    headers,
                    data,
                    api_format,
                    allow_redirects=allow_redirects,
                    direct=direct,
                    stop=stop,
                )
            else:
                response = post_chat(
                    url,
                    headers,
                    data,
                    api_format,
                    timeout=timeout,
                    allow_redirects=allow_redirects,
                    direct=direct,
                    stop=stop,
                )
            break
        except ModelCallStoppedError as exc:
            if not exc.exited:
                logger.warning(
                    "[%s] model call stop unconfirmed (transport still open)",
                    provider_name,
                )
            return stopped_completion(exited=bool(exc.exited))
        except requests.ConnectionError as exc:
            if attempt < attempts - 1:
                logger.warning(
                    "[%s] 连接失败，%ss 后重试 (%d/%d): %s",
                    provider_name,
                    delay,
                    attempt + 1,
                    attempts,
                    redact_sensitive_text(exc)[:100],
                )
                time.sleep(delay)
                delay *= 2
            else:
                return CompletionResult(
                    success=False, error=f"连接失败: {redact_sensitive_text(exc)}"
                )
        except requests.Timeout as exc:
            if attempt < attempts - 1:
                logger.warning(
                    "[%s] 请求超时，%ss 后重试 (%d/%d)",
                    provider_name,
                    delay,
                    attempt + 1,
                    attempts,
                )
                time.sleep(delay)
                delay *= 2
            else:
                return CompletionResult(
                    success=False, error=f"请求超时: {redact_sensitive_text(exc)}"
                )
        except requests.RequestException as exc:
            return CompletionResult(
                success=False, error=f"{provider_name}调用失败: {redact_sensitive_text(exc)}"
            )

    if stop is not None and stop():
        return stopped_completion(exited=True)
    return interpret_chat_response(response, api_format)


def call_provider_chain(
    provider_order: list[str],
    providers: dict[str, dict[str, Any]],
    invoke: Callable[[str, dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """Invoke providers in priority order with failover and stop short-circuiting."""
    errors: list[str] = []
    attempted: list[str] = []
    for index, provider_name in enumerate(provider_order):
        attempted.append(provider_name)
        provider_result = invoke(provider_name, providers.get(provider_name, {}))
        stopped = provider_result.get("stopped") or provider_result.get("status") in {
            "stopped",
            "stop_unconfirmed",
        }
        if stopped or provider_result.get("success"):
            return {
                **provider_result,
                "provider": provider_name,
                "fallback_used": index > 0,
                "provider_errors": errors,
                "attempted_providers": attempted,
            }
        errors.append(f'{provider_name}: {provider_result.get("error", "分析失败")}')
    return {
        "success": False,
        "error": "; ".join(errors) or "分析失败",
        "provider_errors": errors,
        "attempted_providers": attempted,
    }


__all__ = [
    "API_FORMAT_ANTHROPIC",
    "API_FORMAT_OPENAI",
    "CompletionResult",
    "ModelCallStoppedError",
    "api_format_for",
    "auth_headers",
    "build_chat_request",
    "call_provider_chain",
    "endpoint_url",
    "extract_json_object",
    "interpret_chat_response",
    "invoke_chat_completion",
    "is_local_provider",
    "output_budget",
    "parse_response_text",
    "post_chat",
    "provider_api_key",
    "rejects_disabling_thinking",
    "stopped_completion",
    "stopped_gateway_result",
]
