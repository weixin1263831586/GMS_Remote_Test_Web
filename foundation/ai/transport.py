"""Unified HTTP transport, connection pooling, thinking negotiation, and JSON extraction.

Provides low-level AI HTTP transport capabilities:
- Origin-scoped pooled ``requests.Session`` instances for genuine TCP keep-alive;
- Bounded ``ThreadPoolExecutor`` for stop-aware cancellation;
- ``TTLCache``-backed thinking-parameter negotiation to eliminate 2x round-trips
  against strict OpenAI-compatible local servers (vLLM, Ollama, llama.cpp);
- Unified OpenAI/Anthropic multimodal message construction and error normalization.
"""

from __future__ import annotations

import atexit
import json
import logging
import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter

from foundation.net.outbound import create_http_session
from foundation.security import positive_int as _positive_int
from foundation.security.redaction import redact_sensitive_text
from foundation.storage.cache import TTLCache

from .schema import (
    API_FORMAT_ANTHROPIC,
    THINKING_POLICY_ALLOW,
    THINKING_POLICY_AUTO,
    THINKING_POLICY_DISABLE,
    THINKING_POLICY_NATIVE_ONLY,
    api_format_for,
    auth_headers,
    endpoint_url,
    output_budget,
    resolve_direct_mode,
)


logger = logging.getLogger(__name__)

_THINKING_CONTROL_KEYS = ("disable_thinking", "skip_reasoning", "enable_thinking")
_ALWAYS_THINKING_MARKERS = (
    "不支持关闭思考",
    "始终思考",
    "disable_thinking",
    "enable_thinking",
    "skip_reasoning",
    "thinking mode",
    "reasoning",
    "thinking",
    "extra_forbidden",
    "unexpected",
)
_THINKING_RETRY_STATUSES = frozenset({400, 404, 422})
_TRUNCATED_REASONS = frozenset({"length", "max_tokens"})
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S | re.I)
_RESET_TIME_RE = re.compile(r"限额将在\s*([0-9-]+\s+[0-9:]+)\s*重置")
_PROVIDER_PREFIX_RE = re.compile(
    r"^([A-Za-z0-9_-]*(?:local|glm|zhipu|openai|qwen|ollama|vllm|anthropic)[A-Za-z0-9_-]*)\b",
    re.IGNORECASE,
)

# Remember (origin, model) pairs that reject non-standard thinking control fields
# so strict local engines (llama.cpp / vLLM / Ollama) avoid 2x round-trips.
_THINKING_REJECT_CACHE: TTLCache[str, bool] = TTLCache(
    ttl_seconds=1800.0, max_entries=128
)

_POOL_LOCK = threading.Lock()
_SESSION_POOL: dict[tuple[str, bool], requests.Session] = {}
_STOP_EXECUTOR = ThreadPoolExecutor(max_workers=16, thread_name_prefix="ai-gateway-io")


def _close_pooled_sessions() -> None:
    with _POOL_LOCK:
        sessions = list(_SESSION_POOL.values())
        _SESSION_POOL.clear()
    for session in sessions:
        try:
            session.close()
        except Exception:
            pass


atexit.register(_close_pooled_sessions)


def _origin_key(url: str) -> str:
    try:
        parsed = urlsplit(str(url or ""))
        return f"{parsed.scheme}://{parsed.netloc}".lower()
    except ValueError:
        return ""


def _thinking_cache_key(url: str, model: str) -> str:
    return f"{_origin_key(url)}|{str(model or '').strip()}"


def _get_pooled_session(url: str, *, direct: bool) -> requests.Session:
    key = (_origin_key(url), bool(direct))
    with _POOL_LOCK:
        session = _SESSION_POOL.get(key)
        if session is not None:
            return session
        session = create_http_session(trust_env=not direct)
        if isinstance(session, requests.Session):
            adapter = HTTPAdapter(pool_connections=8, pool_maxsize=16)
            session.mount("http://", adapter)
            session.mount("https://", adapter)
            _SESSION_POOL[key] = session
        return session


def clear_transport_caches() -> None:
    """Reset pooled sessions and thinking-negotiation cache (used in tests)."""
    _close_pooled_sessions()
    _THINKING_REJECT_CACHE.clear()


def _error_message(response) -> str:
    """Extract provider error message; fall back to bounded body text."""
    try:
        payload = response.json()
    except Exception:
        return (getattr(response, "text", "") or "")[:300]
    if not isinstance(payload, dict):
        return (getattr(response, "text", "") or "")[:300]
    error = payload.get("error")
    if isinstance(error, dict):
        return str(error.get("message") or "")
    if isinstance(error, str):
        return error
    return (getattr(response, "text", "") or "")[:300]


def rejects_disabling_thinking(error_text: str) -> bool:
    text = (error_text or "").lower()
    return any(marker in text for marker in _ALWAYS_THINKING_MARKERS)


def normalize_provider_error(raw_error: Any) -> str:
    """Return a concise, redacted operator-facing provider error message."""
    raw = redact_sensitive_text(raw_error or "模型调用失败").strip()
    provider_match = _PROVIDER_PREFIX_RE.match(raw)
    provider = (
        raw.split(":", 1)[0].strip()
        if ":" in raw
        else (provider_match.group(1) if provider_match else "AI")
    )
    is_local = "local" in provider.lower() or "本地" in raw
    reset_match = _RESET_TIME_RE.search(raw)
    lower = raw.lower()
    if "使用上限" in raw or "ratelimit" in lower or "quota exceeded" in lower:
        subject = "本地模型" if is_local else "模型"
        reset = f"，预计 {reset_match.group(1)} 恢复" if reset_match else ""
        return f"{provider}：{subject}额度已用尽{reset}。"
    if "authentication" in lower or "unauthorized" in lower or "401" in lower:
        return f"{provider}：鉴权失败，请检查 API key 配置。"
    if "timeout" in lower or "timed out" in lower or "请求超时" in raw:
        return f"{provider}：模型请求超时。"
    cleaned = re.sub(r"\*+\.", "", raw).strip(" ;")
    return cleaned[:240] or f"{provider}：模型调用失败。"


def build_vision_messages(
    user_prompt: str,
    images: list[str],
    *,
    api_format: str,
    system_prompt: str = "",
    extra_text_blocks: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Build OpenAI or Anthropic multimodal message list from data-URI images."""
    content: list[dict[str, Any]] = [{"type": "text", "text": user_prompt}]
    for block in extra_text_blocks or []:
        if block:
            content.append({"type": "text", "text": block})
    for image in images:
        if api_format == API_FORMAT_ANTHROPIC:
            meta, data = image.split(",", 1)
            content.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": meta[5:].split(";", 1)[0],
                        "data": data,
                    },
                }
            )
        else:
            content.append({"type": "image_url", "image_url": {"url": image}})
    messages: list[dict[str, Any]] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": content})
    return messages


def _resolve_thinking_policy(
    provider_config: dict[str, Any],
    explicit_policy: str | None = None,
) -> str:
    raw = str(
        explicit_policy or (provider_config or {}).get("thinking_policy") or THINKING_POLICY_AUTO
    ).strip().lower()
    if raw in {
        THINKING_POLICY_AUTO,
        THINKING_POLICY_DISABLE,
        THINKING_POLICY_ALLOW,
        THINKING_POLICY_NATIVE_ONLY,
    }:
        return raw
    return THINKING_POLICY_AUTO


def _anthropic_tools_and_choice(
    tools: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None,
    tool_choice: str | dict[str, Any] | None,
) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    if not tools or tool_choice == "none":
        return None, None
    converted: list[dict[str, Any]] = []
    for item in tools:
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if item.get("type") == "function" else item
        if not isinstance(fn, dict) or not fn.get("name"):
            continue
        converted.append({
            "name": str(fn["name"]),
            "description": str(fn.get("description") or ""),
            "input_schema": dict(fn.get("parameters") or {"type": "object", "properties": {}}),
        })
    if not converted:
        return None, None
    mapped_choice: dict[str, Any] | None = None
    if tool_choice == "auto":
        mapped_choice = {"type": "auto"}
    elif tool_choice == "required":
        mapped_choice = {"type": "any"}
    elif isinstance(tool_choice, dict):
        fn = tool_choice.get("function") if isinstance(tool_choice.get("function"), dict) else tool_choice
        if fn and fn.get("name"):
            mapped_choice = {"type": "tool", "name": str(fn["name"])}
    return converted, mapped_choice


def build_chat_request(
    provider_name: str,
    provider_config: dict[str, Any],
    *,
    messages: list[dict[str, Any]],
    max_tokens: int,
    system_prompt: str = "",
    tools: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
    tool_choice: str | dict[str, Any] | None = None,
    thinking_policy: str | None = None,
    temperature: float | None = None,
    use_thinking_cache: bool = False,
) -> tuple[str, dict[str, str], dict[str, Any], str]:
    """Build ``(url, headers, data, api_format)`` with capability-aware thinking policy."""
    api_format = api_format_for(provider_name, provider_config)
    base_url = provider_config["base_url"]
    model = provider_config["model"]
    url = endpoint_url(base_url, api_format)
    policy = _resolve_thinking_policy(provider_config, thinking_policy)

    cached_rejects = bool(
        use_thinking_cache and _THINKING_REJECT_CACHE.get(_thinking_cache_key(url, model))
    )
    inject_disable = policy in {THINKING_POLICY_AUTO, THINKING_POLICY_DISABLE} and not cached_rejects

    if api_format == API_FORMAT_ANTHROPIC:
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
        }
        if inject_disable:
            data["disable_thinking"] = True
            data["skip_reasoning"] = True
        if system_prompt:
            data["system"] = system_prompt
        anth_tools, anth_choice = _anthropic_tools_and_choice(tools, tool_choice)
        if anth_tools:
            data["tools"] = anth_tools
            if anth_choice:
                data["tool_choice"] = anth_choice
        data = {key: value for key, value in data.items() if value is not None}
    else:
        headers = {
            **auth_headers(provider_name, provider_config),
            "Content-Type": "application/json",
        }
        resolved_temp = (
            temperature if temperature is not None else provider_config.get("temperature", 0.3)
        )
        data = {
            "model": model,
            "messages": messages,
            "temperature": resolved_temp,
            "max_tokens": max_tokens,
        }
        if tools:
            data["tools"] = list(tools)
            if tool_choice is not None:
                data["tool_choice"] = tool_choice
        if inject_disable:
            data["disable_thinking"] = True
            data["skip_reasoning"] = True
            data["enable_thinking"] = False
        elif cached_rejects and policy in {THINKING_POLICY_AUTO, THINKING_POLICY_DISABLE}:
            data["reasoning_effort"] = "low"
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
    has_thinking_keys = any(k in data for k in _THINKING_CONTROL_KEYS)
    if (
        has_thinking_keys
        and getattr(response, "status_code", 0) in _THINKING_RETRY_STATUSES
        and rejects_disabling_thinking(_error_message(response))
    ):
        model = str(data.get("model") or "")
        if model:
            _THINKING_REJECT_CACHE.set(_thinking_cache_key(url, model), True)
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
    """POST one completion using pooled sessions (or an injected ``session_factory``)."""
    options = {} if allow_redirects else {"allow_redirects": False}
    use_pool = session_factory is create_http_session and stop is None

    if use_pool:
        session = _get_pooled_session(url, direct=direct)
        return _post_once(session, url, headers, data, api_format, timeout, options)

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

    _STOP_EXECUTOR.submit(run)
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


@dataclass(frozen=True)
class CompletionResult:
    """One completion outcome. ``state`` is completed, truncated, stopped, or failed."""

    success: bool
    text: str = ""
    tool_calls: tuple[dict[str, Any], ...] = ()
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
    """One stopped completion payload, shared by text, RAG, vision, and diagnosis."""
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


def _extract_tool_calls(payload: dict[str, Any], api_format: str) -> tuple[dict[str, Any], ...]:
    calls: list[dict[str, Any]] = []
    if api_format == API_FORMAT_ANTHROPIC:
        for part in payload.get("content") or ():
            if isinstance(part, dict) and part.get("type") == "tool_use" and part.get("name"):
                args = part.get("input") if isinstance(part.get("input"), dict) else {}
                calls.append({
                    "id": str(part.get("id") or ""),
                    "name": str(part["name"]),
                    "arguments": args,
                })
        return tuple(calls)

    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return ()
    message = choices[0].get("message") or {}
    if not isinstance(message, dict):
        return ()
    for item in message.get("tool_calls") or ():
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if isinstance(item.get("function"), dict) else item
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        raw_args = fn.get("arguments")
        if isinstance(raw_args, dict):
            args = raw_args
        elif isinstance(raw_args, str) and raw_args.strip():
            try:
                parsed = json.loads(raw_args)
                if isinstance(parsed, dict):
                    args = parsed
                else:
                    logger.warning("Ignoring non-object tool_call arguments for %s", name)
                    args = {}
            except ValueError:
                logger.warning("Failed to parse JSON tool_call arguments for %s", name)
                args = {}
        else:
            args = {}
        calls.append({
            "id": str(item.get("id") or ""),
            "name": name,
            "arguments": args,
        })
    return tuple(calls)


def interpret_chat_response(response, api_format: str) -> CompletionResult:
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
    tool_calls = _extract_tool_calls(payload, api_format)
    if text is None and not tool_calls:
        return CompletionResult(
            success=False, status_code=status_code, error="invalid completion response"
        )
    reason = _finish_reason(payload, api_format)
    return CompletionResult(
        success=True,
        text=text if isinstance(text, str) else "",
        tool_calls=tool_calls,
        status_code=status_code,
        finish_reason=reason,
        truncated=reason in _TRUNCATED_REASONS,
    )


def parse_response_text(payload: dict[str, Any], api_format: str) -> str:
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
    tools: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
    tool_choice: str | dict[str, Any] | None = None,
    timeout: int = 60,
    max_retries: int = 1,
    retry_delay: float = 1.0,
    allow_redirects: bool | None = None,
    direct: bool | None = None,
    thinking_policy: str | None = None,
    temperature: float | None = None,
    stop: Callable[[], bool] | None = None,
    post_fn: Callable[..., Any] | None = None,
) -> CompletionResult:
    """Execute one provider completion with auto-direct for local LAN, retry, and stop."""
    if stop is not None and stop():
        return stopped_completion(exited=True)

    base_url = (provider_config or {}).get("base_url")
    model = (provider_config or {}).get("model")
    if not base_url:
        return CompletionResult(success=False, error=f"{provider_name} base_url 未配置")
    if not model:
        return CompletionResult(success=False, error=f"{provider_name} 模型未配置")

    resolved_direct = resolve_direct_mode(provider_config, explicit_direct=direct)
    resolved_redirects = (
        bool(allow_redirects) if allow_redirects is not None else (not resolved_direct)
    )

    try:
        url, headers, data, api_format = build_chat_request(
            provider_name,
            provider_config,
            messages=messages,
            max_tokens=output_budget(provider_config, max_tokens),
            system_prompt=system_prompt,
            tools=tools,
            tool_choice=tool_choice,
            thinking_policy=thinking_policy,
            temperature=temperature,
            use_thinking_cache=True,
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
                    allow_redirects=resolved_redirects,
                    direct=resolved_direct,
                    stop=stop,
                )
            else:
                response = post_chat(
                    url,
                    headers,
                    data,
                    api_format,
                    timeout=timeout,
                    allow_redirects=resolved_redirects,
                    direct=resolved_direct,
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
    "CompletionResult",
    "ModelCallStoppedError",
    "build_chat_request",
    "build_vision_messages",
    "call_provider_chain",
    "clear_transport_caches",
    "extract_json_object",
    "interpret_chat_response",
    "invoke_chat_completion",
    "normalize_provider_error",
    "parse_response_text",
    "post_chat",
    "rejects_disabling_thinking",
    "stopped_completion",
    "stopped_gateway_result",
]
