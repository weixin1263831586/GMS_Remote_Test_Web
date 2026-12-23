"""AI provider configuration readiness and explicit health probes."""

from __future__ import annotations

import time
from collections.abc import Callable

from foundation.ai_runtime import (
    auth_headers as auth_headers,
)
from foundation.ai_runtime import (
    is_local_provider,
    provider_api_key,
)
from foundation.redaction import redact_sensitive_text


def provider_statuses(config: dict) -> list[dict]:
    """Return sanitized readiness without claiming a provider is online."""
    statuses = []
    for provider_name, provider in config.get("providers", {}).items():
        if not isinstance(provider, dict):
            continue
        local = is_local_provider(provider_name, provider)
        api_key = provider_api_key(provider_name, provider)
        auth_required = not (local and provider.get("auth_required") is False)
        configured = bool(provider.get("base_url") and provider.get("model"))
        credential_configured = bool(api_key) or not auth_required
        enabled = bool(provider.get("enabled", False))
        if not enabled:
            state = "disabled"
        elif not configured:
            state = "incomplete"
        elif not credential_configured:
            state = "credential_missing"
        else:
            state = "ready_to_probe"
        statuses.append({
            "provider": provider_name,
            "name": str(provider.get("name") or provider_name),
            "model": str(provider.get("model") or ""),
            "enabled": enabled,
            "local": local,
            "configured": configured,
            "credential_configured": credential_configured,
            "state": state,
            "available": None,
            "checked": False,
        })
    return statuses


def probe_provider(
    config: dict,
    provider_name: str,
    generate: Callable[[str, dict, str, str, int], dict],
) -> dict:
    """Perform a tiny inference against one provider without failover."""
    statuses = {item["provider"]: item for item in provider_statuses(config)}
    status = dict(statuses.get(provider_name) or {
        "provider": provider_name,
        "state": "missing",
        "available": False,
        "checked": True,
    })
    provider = config.get("providers", {}).get(provider_name)
    if not isinstance(provider, dict):
        status.update({"available": False, "checked": True, "error": "模型 provider 不存在"})
        return status
    if status.get("state") != "ready_to_probe":
        reasons = {
            "disabled": "模型 provider 未启用",
            "incomplete": "模型地址或模型名称未配置完整",
            "credential_missing": "API 密钥未配置",
        }
        status.update({
            "available": False,
            "checked": True,
            "error": reasons.get(status.get("state"), "模型配置不可用"),
        })
        return status

    started = time.monotonic()
    result = generate(
        provider_name,
        provider,
        "仅回复 OK",
        "这是连通性检测。不要输出解释。",
        8,
    )
    latency_ms = round((time.monotonic() - started) * 1000)
    if result.get("success"):
        status.update({
            "available": True,
            "checked": True,
            "state": "available",
            "latency_ms": latency_ms,
        })
        return status

    raw_error = str(result.get("error") or "模型调用失败")
    base_url = str(provider.get("base_url") or "")
    if base_url:
        raw_error = raw_error.replace(base_url, "模型服务")
    raw_error = redact_sensitive_text(raw_error)
    status.update({
        "available": False,
        "checked": True,
        "state": "unavailable",
        "latency_ms": latency_ms,
        "error": raw_error[:240],
    })
    return status
