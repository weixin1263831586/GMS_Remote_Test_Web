"""Provider readiness, lightweight /v1/models probes, and TTLCache circuit breaker."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

from foundation.net.outbound import create_http_session
from foundation.security.redaction import redact_sensitive_text
from foundation.storage.cache import TTLCache

from .schema import (
    auth_headers,
    is_local_provider,
    is_strict_local_url,
    models_endpoint_url,
    provider_api_key,
    resolve_auth_required,
    resolve_direct_mode,
)


class ProviderCircuitBreaker:
    """Lightweight provider circuit breaker backed by ``foundation.storage.cache.TTLCache``."""

    def __init__(self, *, failure_threshold: int = 3, open_ttl: float = 30.0) -> None:
        self._failure_threshold = max(1, int(failure_threshold))
        self._open_ttl = float(open_ttl)
        self._lock = threading.Lock()
        self._failures: dict[str, int] = {}
        self._open_cache: TTLCache[str, str] = TTLCache(
            ttl_seconds=self._open_ttl, max_entries=64
        )

    def is_open(self, provider_name: str) -> bool:
        return self._open_cache.get(provider_name) is not None

    def state(self, provider_name: str) -> str:
        if self.is_open(provider_name):
            return "open"
        with self._lock:
            return "degraded" if self._failures.get(provider_name, 0) > 0 else "closed"

    def record_success(self, provider_name: str) -> None:
        with self._lock:
            self._failures.pop(provider_name, None)
        self._open_cache.invalidate(provider_name)

    def record_failure(self, provider_name: str, reason: str = "") -> bool:
        """Record one transport/5xx failure; return True if circuit transitioned to open."""
        with self._lock:
            count = self._failures.get(provider_name, 0) + 1
            self._failures[provider_name] = count
            if count >= self._failure_threshold:
                self._failures[provider_name] = 0
                self._open_cache.set(provider_name, reason[:160] or "failure_threshold")
                return True
        return False

    def reset(self, provider_name: str | None = None) -> None:
        with self._lock:
            if provider_name is None:
                self._failures.clear()
            else:
                self._failures.pop(provider_name, None)
        if provider_name is None:
            self._open_cache.clear()
        else:
            self._open_cache.invalidate(provider_name)


_DEFAULT_CIRCUIT_BREAKER = ProviderCircuitBreaker()


def get_circuit_breaker() -> ProviderCircuitBreaker:
    return _DEFAULT_CIRCUIT_BREAKER


def provider_statuses(
    config: dict[str, Any],
    *,
    circuit_breaker: ProviderCircuitBreaker | None = None,
) -> list[dict[str, Any]]:
    """Return sanitized readiness without claiming an unprobed provider is online."""
    breaker = circuit_breaker or _DEFAULT_CIRCUIT_BREAKER
    statuses: list[dict[str, Any]] = []
    for provider_name, provider in (config or {}).get("providers", {}).items():
        if not isinstance(provider, dict):
            continue
        local = is_local_provider(provider_name, provider)
        strict_local = is_strict_local_url(provider.get("base_url"))
        api_key = provider_api_key(provider_name, provider)
        auth_required = resolve_auth_required(provider_name, provider)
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
        statuses.append(
            {
                "provider": provider_name,
                "name": str(provider.get("display_name") or provider.get("name") or provider_name),
                "model": str(provider.get("model") or ""),
                "enabled": enabled,
                "local": local,
                "strict_local": strict_local,
                "configured": configured,
                "credential_configured": credential_configured,
                "circuit_state": breaker.state(provider_name),
                "state": state,
                "available": None,
                "checked": False,
            }
        )
    return statuses


def probe_models_endpoint(
    config: dict[str, Any],
    provider_name: str,
    *,
    timeout: int = 5,
    session_factory: Callable[..., Any] = create_http_session,
) -> dict[str, Any]:
    """Lightweight ``GET /v1/models`` probe that avoids burning GPU inference slots."""
    statuses = {item["provider"]: item for item in provider_statuses(config)}
    status = dict(
        statuses.get(provider_name)
        or {
            "provider": provider_name,
            "state": "missing",
            "available": False,
            "checked": True,
        }
    )
    provider = (config or {}).get("providers", {}).get(provider_name)
    if not isinstance(provider, dict):
        status.update({"available": False, "checked": True, "error": "模型 provider 不存在"})
        return status
    if status.get("state") != "ready_to_probe":
        reasons = {
            "disabled": "模型 provider 未启用",
            "incomplete": "模型地址或模型名称未配置完整",
            "credential_missing": "API 密钥未配置",
        }
        status.update(
            {
                "available": False,
                "checked": True,
                "error": reasons.get(status.get("state"), "模型配置不可用"),
            }
        )
        return status

    url = models_endpoint_url(str(provider.get("base_url") or ""))
    direct = resolve_direct_mode(provider)
    started = time.monotonic()
    session = session_factory(trust_env=not direct)
    try:
        headers = auth_headers(provider_name, provider)
        response = session.get(
            url,
            headers=headers,
            timeout=max(1, int(timeout)),
            allow_redirects=not direct,
        )
        latency_ms = round((time.monotonic() - started) * 1000)
        if getattr(response, "status_code", 0) == 200:
            _DEFAULT_CIRCUIT_BREAKER.record_success(provider_name)
            models_found: list[str] = []
            try:
                body = response.json()
                if isinstance(body, dict) and isinstance(body.get("data"), list):
                    models_found = [
                        str(item.get("id") or "")
                        for item in body["data"]
                        if isinstance(item, dict) and item.get("id")
                    ][:20]
            except Exception:
                pass
            status.update(
                {
                    "available": True,
                    "checked": True,
                    "state": "available",
                    "probe_mode": "models",
                    "latency_ms": latency_ms,
                    "discovered_models": models_found,
                }
            )
            return status
        raw_error = f"HTTP {getattr(response, 'status_code', 0)}"
    except Exception as exc:
        latency_ms = round((time.monotonic() - started) * 1000)
        raw_error = redact_sensitive_text(exc)
    finally:
        try:
            session.close()
        except Exception:
            pass

    base_url = str(provider.get("base_url") or "")
    if base_url:
        raw_error = raw_error.replace(base_url, "模型服务")
    status.update(
        {
            "available": False,
            "checked": True,
            "state": "unavailable",
            "probe_mode": "models",
            "latency_ms": latency_ms,
            "error": redact_sensitive_text(raw_error)[:240],
        }
    )
    return status


def probe_provider(
    config: dict[str, Any],
    provider_name: str,
    generate: Callable[[str, dict, str, str, int], dict],
) -> dict[str, Any]:
    """Perform a tiny inference against one provider without failover."""
    statuses = {item["provider"]: item for item in provider_statuses(config)}
    status = dict(
        statuses.get(provider_name)
        or {
            "provider": provider_name,
            "state": "missing",
            "available": False,
            "checked": True,
        }
    )
    provider = (config or {}).get("providers", {}).get(provider_name)
    if not isinstance(provider, dict):
        status.update({"available": False, "checked": True, "error": "模型 provider 不存在"})
        return status
    if status.get("state") != "ready_to_probe":
        reasons = {
            "disabled": "模型 provider 未启用",
            "incomplete": "模型地址或模型名称未配置完整",
            "credential_missing": "API 密钥未配置",
        }
        status.update(
            {
                "available": False,
                "checked": True,
                "error": reasons.get(status.get("state"), "模型配置不可用"),
            }
        )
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
        _DEFAULT_CIRCUIT_BREAKER.record_success(provider_name)
        status.update(
            {
                "available": True,
                "checked": True,
                "state": "available",
                "probe_mode": "inference",
                "latency_ms": latency_ms,
            }
        )
        return status

    raw_error = str(result.get("error") or "模型调用失败")
    base_url = str(provider.get("base_url") or "")
    if base_url:
        raw_error = raw_error.replace(base_url, "模型服务")
    raw_error = redact_sensitive_text(raw_error)
    status.update(
        {
            "available": False,
            "checked": True,
            "state": "unavailable",
            "probe_mode": "inference",
            "latency_ms": latency_ms,
            "error": raw_error[:240],
        }
    )
    return status


__all__ = [
    "ProviderCircuitBreaker",
    "get_circuit_breaker",
    "probe_models_endpoint",
    "probe_provider",
    "provider_statuses",
]
