"""Compatibility shim delegating AI HTTP transport to ``foundation.ai_runtime``.

Preserves existing ``features.kkagent.http_client`` imports and the module-level
``create_http_session`` hook patched by unit tests.
"""

from __future__ import annotations

from foundation.ai_runtime import (
    API_FORMAT_ANTHROPIC,
    API_FORMAT_OPENAI,
    CompletionResult,
    ModelCallStoppedError,
    api_format_for,
    build_chat_request,
    endpoint_url,
    interpret_chat_response,
    output_budget,
    parse_response_text,
    rejects_disabling_thinking,
    stopped_completion,
)
from foundation.ai_runtime import (
    post_chat as _post_chat,
)
from foundation.outbound import create_http_session


def post_chat(
    url: str,
    headers: dict,
    data: dict,
    api_format: str,
    timeout: int = 60,
    *,
    allow_redirects: bool = True,
    direct: bool = False,
    stop=None,
    stop_poll_seconds: float = 0.2,
):
    """POST one completion through ``foundation.ai_runtime.post_chat``."""
    return _post_chat(
        url,
        headers,
        data,
        api_format,
        timeout=timeout,
        allow_redirects=allow_redirects,
        direct=direct,
        stop=stop,
        stop_poll_seconds=stop_poll_seconds,
        session_factory=create_http_session,
    )


__all__ = [
    "API_FORMAT_ANTHROPIC",
    "API_FORMAT_OPENAI",
    "CompletionResult",
    "ModelCallStoppedError",
    "api_format_for",
    "build_chat_request",
    "create_http_session",
    "endpoint_url",
    "interpret_chat_response",
    "output_budget",
    "parse_response_text",
    "post_chat",
    "rejects_disabling_thinking",
    "stopped_completion",
]
