"""Canonical AI model schema, local-endpoint policy, and credential helpers.

Single source of truth for provider definitions, strict local-network checks,
endpoint normalization, and task routing profiles. Zero ``features.*`` imports.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse, urlsplit

from foundation.config.runtime_env import env_get
from foundation.security import parse_optional_int as _as_int
from foundation.security import positive_int as _positive_int


API_FORMAT_ANTHROPIC = "anthropic"  # /v1/messages
API_FORMAT_OPENAI = "openai"  # /v1/chat/completions

THINKING_POLICY_AUTO = "auto"
THINKING_POLICY_DISABLE = "disable"
THINKING_POLICY_ALLOW = "allow"
THINKING_POLICY_NATIVE_ONLY = "native_only"

_VERSION_TAIL_RE = re.compile(r"/v\d+$")
_OUTPUT_DEFAULT = 2000

_PRIVATE_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("fc00::/7"),
)


@dataclass(frozen=True)
class ModelSpec:
    """Canonical model descriptor materialized from ``ai_models.providers``."""

    provider: str
    alias: str
    display_name: str
    base_url: str
    model: str
    api_format: str
    api_key: str = field(default="", repr=False)
    local: bool = False
    strict_local: bool = False
    enabled: bool = True
    max_tokens: int | None = None
    capabilities: list[str] = field(default_factory=list)
    max_context_size: int | None = None
    default_effort: str | None = None
    thinking_policy: str = THINKING_POLICY_AUTO
    auth_required: bool | str = True
    direct: bool | str = "auto"


@dataclass(frozen=True)
class TaskProfile:
    """Declarative business-to-model capability & routing contract."""

    name: str
    local_only: bool = False
    required_capability: str = ""
    thinking_policy: str = THINKING_POLICY_AUTO
    timeout: int = 60
    max_tokens: int | None = None
    temperature: float | None = None
    max_retries: int = 1
    allow_failover: bool = True


BUILTIN_TASK_PROFILES: dict[str, TaskProfile] = {
    "default_text": TaskProfile(
        name="default_text",
        local_only=False,
        thinking_policy=THINKING_POLICY_AUTO,
        timeout=60,
        max_retries=1,
        allow_failover=True,
    ),
    "local_rag": TaskProfile(
        name="local_rag",
        local_only=True,
        thinking_policy=THINKING_POLICY_DISABLE,
        timeout=45,
        max_tokens=1600,
        max_retries=1,
        allow_failover=False,
    ),
    "private_vision": TaskProfile(
        name="private_vision",
        local_only=True,
        required_capability="image_in",
        thinking_policy=THINKING_POLICY_DISABLE,
        timeout=60,
        max_tokens=4096,
        max_retries=1,
        allow_failover=False,
    ),
    "structured_json": TaskProfile(
        name="structured_json",
        local_only=False,
        thinking_policy=THINKING_POLICY_DISABLE,
        timeout=60,
        temperature=0.0,
        max_retries=1,
        allow_failover=True,
    ),
    "deep_reasoning": TaskProfile(
        name="deep_reasoning",
        local_only=False,
        thinking_policy=THINKING_POLICY_ALLOW,
        timeout=120,
        max_retries=2,
        allow_failover=True,
    ),
}


@dataclass(frozen=True)
class CompletionRequest:
    """Normalized request passed by business modules into ``ModelGateway``."""

    user_prompt: str = ""
    system_prompt: str = ""
    messages: list[dict[str, Any]] | None = None
    tools: tuple[dict[str, Any], ...] | list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None
    profile: str = "default_text"
    preferred_provider: str | None = None
    local_only: bool | None = None
    required_capability: str = ""
    max_tokens: int | None = None
    temperature: float | None = None
    timeout: int | None = None
    max_retries: int | None = None
    thinking_policy: str | None = None
    required_keys: tuple[str, ...] = ()
    allow_failover: bool | None = None
    stop: Any = None


@dataclass(frozen=True)
class GatewayResponse:
    """Normalized response returned by ``ModelGateway``."""

    success: bool
    text: str = ""
    tool_calls: tuple[dict[str, Any], ...] = ()
    data: dict[str, Any] | None = None
    provider: str = ""
    model: str = ""
    profile: str = "default_text"
    status: str = "failed"
    error: str = ""
    status_code: int = 0
    truncated: bool = False
    stopped: bool = False
    exit_confirmed: bool = True
    fallback_used: bool = False
    preferred_provider: str = ""
    attempted_providers: tuple[str, ...] = ()
    provider_errors: tuple[str, ...] = ()
    latency_ms: int = 0

    def to_legacy_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "success": self.success,
            "content": self.text,
            "text": self.text,
            "provider": self.provider,
            "model": self.model,
            "status": self.status,
            "truncated": self.truncated,
            "fallback_used": self.fallback_used,
            "preferred_provider": self.preferred_provider,
            "attempted_providers": list(self.attempted_providers),
            "provider_errors": list(self.provider_errors),
            "latency_ms": self.latency_ms,
        }
        if self.error:
            payload["error"] = self.error
        if self.stopped:
            payload["stopped"] = True
            payload["exit_confirmed"] = self.exit_confirmed
            if not self.exit_confirmed:
                payload["unconfirmed_exit"] = True
        if self.data is not None:
            payload["data"] = self.data
        return payload


def is_strict_local_url(base_url: object) -> bool:
    """Return True iff *base_url* targets loopback/RFC1918/ULA with a clean URL."""
    raw = str(base_url or "").strip()
    if not raw:
        return False
    try:
        parsed = urlsplit(raw)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            return False
        host = parsed.hostname.lower()
        address = (
            ipaddress.ip_address("127.0.0.1")
            if host == "localhost"
            else ipaddress.ip_address(host)
        )
        return address.is_loopback or any(address in net for net in _PRIVATE_NETWORKS)
    except (ValueError, TypeError):
        return False


def is_local_provider(provider_name: str, config: dict[str, Any]) -> bool:
    """Return True when a provider targets localhost, RFC1918 LAN, or a local name."""
    base_url = str((config or {}).get("base_url") or "")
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
    cfg = config or {}
    api_key = _credential(cfg.get("api_key"))
    if not api_key and cfg.get("api_key_env"):
        api_key = _credential(env_get(str(cfg["api_key_env"]), ""))
    if not api_key and is_local_provider(provider_name, cfg):
        api_key = _credential(env_get("GMS_LOCAL_AI_API_KEY", ""))
    return api_key


def resolve_auth_required(provider_name: str, config: dict[str, Any]) -> bool:
    """Determine whether *provider_name* requires an API key.

    Preserves fail-closed default ``True`` unless explicitly disabled
    (``auth_required: false`` on a local provider) or opted into
    ``auth_required: "auto"`` on a strict local IP endpoint.
    """
    cfg = config or {}
    setting = cfg.get("auth_required", True)
    if setting is False and is_local_provider(provider_name, cfg):
        return False
    if isinstance(setting, str) and setting.strip().lower() == "auto":
        return not is_strict_local_url(cfg.get("base_url"))
    return True


def resolve_direct_mode(
    config: dict[str, Any],
    explicit_direct: bool | None = None,
) -> bool:
    """Bypass HTTP_PROXY automatically for strict local/LAN LLM endpoints."""
    if explicit_direct is not None:
        return bool(explicit_direct)
    setting = (config or {}).get("direct", "auto")
    if isinstance(setting, bool):
        return setting
    return is_strict_local_url((config or {}).get("base_url"))


def auth_headers(
    provider_name: str,
    config: dict[str, Any],
    header_name: str = "Authorization",
) -> dict[str, str]:
    """Build provider authentication headers or raise a redacted ValueError."""
    api_key = provider_api_key(provider_name, config)
    if not api_key and not resolve_auth_required(provider_name, config):
        return {}
    if not api_key:
        raise ValueError(
            f"{provider_name} API密钥未配置（请在 ai_models.providers.{provider_name}"
            f".api_key 或环境变量 GMS_LOCAL_AI_API_KEY 中设置）"
        )
    if header_name == "x-api-key":
        return {"x-api-key": api_key}
    return {"Authorization": f"Bearer {api_key}"}


def api_format_for(provider_name: str, config: dict[str, Any]) -> str:
    """Return provider API dialect ('anthropic' or 'openai')."""
    cfg = config or {}
    api_format = cfg.get("api_format")
    if api_format:
        return str(api_format)
    base_url = str(cfg.get("base_url") or "")
    if "anthropic" in base_url.lower() or base_url.endswith("/messages"):
        return API_FORMAT_ANTHROPIC
    return API_FORMAT_OPENAI


def endpoint_url(base_url: str, api_format: str) -> str:
    """Normalize chat/messages endpoint URL without duplicating version tails."""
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


def models_endpoint_url(base_url: str) -> str:
    """Return lightweight OpenAI-compatible ``/v1/models`` probe URL."""
    base = (base_url or "").rstrip("/")
    for suffix in ("/chat/completions", "/completions", "/messages"):
        if base.endswith(suffix):
            base = base[: -len(suffix)].rstrip("/")
            break
    if base.endswith("/models"):
        return base
    if _VERSION_TAIL_RE.search(base):
        return f"{base}/models"
    return f"{base}/v1/models"


def output_budget(
    provider: dict[str, Any] | None,
    requested: int | None = None,
    *,
    ceiling: int | None = None,
) -> int:
    """Compute bounded output-token budget across provider, caller, and ceiling."""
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


def spec_from_provider(provider_name: str, provider: dict[str, Any]) -> ModelSpec | None:
    """Build a ``ModelSpec`` from one raw ``ai_models.providers`` entry."""
    if not isinstance(provider, dict):
        return None
    model = str(provider.get("model") or "").strip()
    if not model:
        return None
    base_url = str(provider.get("base_url") or "").strip()
    return ModelSpec(
        provider=provider_name,
        alias=model,
        display_name=str(provider.get("display_name") or provider.get("name") or model),
        base_url=base_url,
        model=model,
        api_format=api_format_for(provider_name, provider),
        api_key=provider_api_key(provider_name, provider),
        local=is_local_provider(provider_name, provider),
        strict_local=is_strict_local_url(base_url),
        enabled=bool(provider.get("enabled", False)),
        max_tokens=_as_int(provider.get("max_tokens")),
        capabilities=[str(item) for item in provider.get("capabilities") or []],
        max_context_size=_as_int(provider.get("max_context_size")),
        default_effort=str(provider["default_effort"]) if provider.get("default_effort") else None,
        thinking_policy=str(provider.get("thinking_policy") or THINKING_POLICY_AUTO).strip().lower(),
        auth_required=provider.get("auth_required", True),
        direct=provider.get("direct", "auto"),
    )


def provider_has_capability(provider: dict[str, Any], capability: str) -> bool:
    """Return True if *provider* declares *capability* (supports image_in/vision alias)."""
    if not capability:
        return True
    caps = provider.get("capabilities")
    if not isinstance(caps, list):
        return False
    normalized = {str(item).strip().lower() for item in caps if str(item).strip()}
    wanted = capability.strip().lower()
    if wanted in {"image_in", "vision"}:
        return bool({"image_in", "vision"} & normalized)
    return wanted in normalized


__all__ = [
    "API_FORMAT_ANTHROPIC",
    "API_FORMAT_OPENAI",
    "BUILTIN_TASK_PROFILES",
    "THINKING_POLICY_ALLOW",
    "THINKING_POLICY_AUTO",
    "THINKING_POLICY_DISABLE",
    "THINKING_POLICY_NATIVE_ONLY",
    "CompletionRequest",
    "GatewayResponse",
    "ModelSpec",
    "TaskProfile",
    "api_format_for",
    "auth_headers",
    "endpoint_url",
    "is_local_provider",
    "is_strict_local_url",
    "models_endpoint_url",
    "output_budget",
    "provider_api_key",
    "provider_has_capability",
    "resolve_auth_required",
    "resolve_direct_mode",
    "spec_from_provider",
]
