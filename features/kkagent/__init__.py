"""统一模型网关：模型配置、直连 HTTP 通道与 kkagent 集成（ADR 0034）。

单一职责面：所有"调用大模型"的入口都从这里走——
- ``config``：模型目录（configs/local/config.json ``ai_models`` 段是
  唯一来源，UI 列表 / kkagent 模型 alias 都从这里物化）；
- ``analyzer`` / ``http_client`` / ``health``：openai/anthropic 直连通道
  （provider 选择、failover、健康探针）；
- ``process`` / ``sandbox`` / ``config`` / ``trace`` / ``session`` /
  ``errors``：kkagent headless 子进程引擎（供 assistant 桥接与 redmine
  晨报分析复用）。

依赖方向：assistant → kkagent、redmine → kkagent、kkagent → foundation。
对外只暴露 ``__all__`` 声明的公共面；跨 feature 引用禁止触及内部模块。
"""

from __future__ import annotations

from foundation.agent_runtime.errors import (
    classify_failure,
    context_length_limit,
    interrupted_exit,
    llm_stream_timeout,
    provider_overloaded,
    signal_label,
    strip_ansi,
    summarize_stderr,
    turn_limit_reached,
)

# ---- kkagent headless 引擎（process / sandbox / config / trace / session）----
from foundation.agent_runtime.process import (
    CAPTURE_HEAD_BYTES,
    CAPTURE_TAIL_BYTES,
    MCP_IDENTITY_ENV_KEYS,
    STREAM_LINE_LIMIT_BYTES,
    CappedCapture,
    child_env,
    read_bounded,
    read_stream_capped,
    settle_reader_future,
    terminate_process_tree,
)
from foundation.agent_runtime.trace import (
    TOOL_INPUT_JSON_CHARS,
    TOOL_OUTPUT_PREVIEW_CHARS,
    KkAgentStreamTrace,
    ToolTrace,
    consume_event,
    consume_line,
)
from foundation.ai import auth_headers, is_local_provider, probe_provider, provider_statuses

from . import config_api
from .analyzer import (
    UniversalAIAnalyzer,
    call_provider_chain,
    first_local_provider,
    stopped_gateway_result,
)
from .config import (
    ContextBudgetError,
    ModelSpec,
    analysis_command,
    context_limited_config,
    default_model_alias,
    is_ai_enabled,
    list_agent_profiles,
    list_model_options,
    model_catalog_fingerprint,
    model_config,
    normalize_agent_profile_name,
    resolve_model_spec,
)
from .http_client import (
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
    post_chat,
    rejects_disabling_thinking,
    stopped_completion,
)
from .sandbox import restricted_runtime
from .session import (
    KKAGENT_BINARY,
    TURN_TIMEOUT_SECONDS,
    HeadlessTurnResult,
    extract_turn_events,
    run_headless_turn,
)


__all__ = [
    "API_FORMAT_ANTHROPIC",
    "API_FORMAT_OPENAI",
    "CAPTURE_HEAD_BYTES",
    "CAPTURE_TAIL_BYTES",
    "KKAGENT_BINARY",
    "MCP_IDENTITY_ENV_KEYS",
    "STREAM_LINE_LIMIT_BYTES",
    "TOOL_INPUT_JSON_CHARS",
    "TOOL_OUTPUT_PREVIEW_CHARS",
    "TURN_TIMEOUT_SECONDS",
    "CappedCapture",
    "CompletionResult",
    "ContextBudgetError",
    "HeadlessTurnResult",
    "KkAgentStreamTrace",
    "ModelCallStoppedError",
    "ModelSpec",
    "ToolTrace",
    "UniversalAIAnalyzer",
    "analysis_command",
    "api_format_for",
    "auth_headers",
    "build_chat_request",
    "call_provider_chain",
    "child_env",
    "classify_failure",
    "config_api",
    "consume_event",
    "consume_line",
    "context_length_limit",
    "context_limited_config",
    "default_model_alias",
    "endpoint_url",
    "extract_turn_events",
    "first_local_provider",
    "interpret_chat_response",
    "interrupted_exit",
    "is_ai_enabled",
    "is_local_provider",
    "list_agent_profiles",
    "list_model_options",
    "llm_stream_timeout",
    "model_catalog_fingerprint",
    "model_config",
    "normalize_agent_profile_name",
    "output_budget",
    "parse_response_text",
    "post_chat",
    "probe_provider",
    "provider_overloaded",
    "provider_statuses",
    "read_bounded",
    "read_stream_capped",
    "rejects_disabling_thinking",
    "resolve_model_spec",
    "restricted_runtime",
    "run_headless_turn",
    "settle_reader_future",
    "signal_label",
    "stopped_completion",
    "stopped_gateway_result",
    "strip_ansi",
    "summarize_stderr",
    "terminate_process_tree",
    "turn_limit_reached",
]
