"""Canonical model catalog, provider ordering, and route resolution.

Single source of truth replacing the three divergent ``_provider_catalog`` /
``model_specs`` implementations across ``features/kkagent/config.py``,
``foundation/pdf_llm_repair.py``, and ``features/assistant/native_runtime.py``.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from foundation.config import config_manager as _config_manager

from .schema import (
    BUILTIN_TASK_PROFILES,
    ModelSpec,
    TaskProfile,
    api_format_for,
    is_local_provider,
    is_strict_local_url,
    provider_api_key,
    provider_has_capability,
    resolve_auth_required,
    spec_from_provider,
)


def load_ai_config(ai_config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return the active ``ai_models`` dict (relying on ``config_manager`` stamp cache)."""
    if ai_config is not None:
        return ai_config if isinstance(ai_config, dict) else {}
    try:
        loaded = _config_manager.get_ai_config()
    except Exception:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _ordered_provider_names(
    ai_config: dict[str, Any],
    *,
    preferred: str | None = None,
) -> list[str]:
    providers = ai_config.get("providers")
    if not isinstance(providers, dict):
        return []
    order: list[str] = []
    if preferred and isinstance(preferred, str):
        pref = preferred.strip()
        if pref and pref in providers:
            order.append(pref)
    primary = str(ai_config.get("primary_provider") or "").strip()
    if primary and primary in providers and primary not in order:
        order.append(primary)
    for item in ai_config.get("fallback_providers") or []:
        name = str(item or "").strip()
        if name and name in providers and name not in order:
            order.append(name)
    for name in providers:
        if isinstance(name, str) and name not in order:
            order.append(name)
    return order


def provider_catalog(
    ai_config: dict[str, Any] | None = None,
    *,
    preferred: str | None = None,
    local_only: bool = False,
    required_capability: str = "",
    require_endpoint: bool = True,
) -> tuple[list[str], dict[str, dict[str, Any]]]:
    """Resolve ordered eligible providers from ``ai_models``.

    Order: ``preferred`` → ``primary_provider`` → ``fallback_providers`` → remaining enabled.
    When ``local_only=True``, only strict local-IP endpoints with clean URLs are eligible.
    """
    cfg = load_ai_config(ai_config)
    if not isinstance(cfg, dict) or not cfg.get("enabled", False):
        return [], {}
    providers = cfg.get("providers")
    if not isinstance(providers, dict) or not providers:
        return [], {}

    names = _ordered_provider_names(cfg, preferred=preferred)
    eligible: list[str] = []
    for name in names:
        provider = providers.get(name)
        if not isinstance(provider, dict) or provider.get("enabled", False) is not True:
            continue
        if require_endpoint and (not provider.get("base_url") or not provider.get("model")):
            continue
        if local_only:
            if not is_strict_local_url(provider.get("base_url")):
                continue
            if resolve_auth_required(name, provider) and not provider_api_key(name, provider):
                continue
        if required_capability and not provider_has_capability(provider, required_capability):
            continue
        eligible.append(name)
    return eligible, providers


def model_specs(ai_config: dict[str, Any] | None = None) -> list[ModelSpec]:
    """Return ``ModelSpec`` for every enabled provider, primary & fallbacks first."""
    cfg = load_ai_config(ai_config)
    if not isinstance(cfg, dict) or not cfg.get("enabled", False):
        return []
    providers = cfg.get("providers")
    if not isinstance(providers, dict):
        return []
    specs: list[ModelSpec] = []
    for name in _ordered_provider_names(cfg):
        provider = providers.get(name)
        if not isinstance(provider, dict) or not provider.get("enabled", False):
            continue
        spec = spec_from_provider(name, provider)
        if spec and spec.enabled:
            specs.append(spec)
    return specs


def resolve_model_spec(
    ai_config: dict[str, Any] | None,
    alias: str,
) -> ModelSpec | None:
    """Resolve one enabled model by alias (``provider.model``)."""
    wanted = str(alias or "").strip()
    if not wanted:
        return None
    for spec in model_specs(ai_config):
        if spec.alias == wanted:
            return spec
    return None


def default_model_alias(ai_config: dict[str, Any] | None = None) -> str:
    """Return primary enabled model alias, or empty string if unconfigured."""
    specs = model_specs(ai_config)
    return specs[0].alias if specs else ""


def list_model_options(ai_config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return sanitized UI model options without exposing credentials or base URLs."""
    specs = model_specs(ai_config)
    models = []
    seen = set()
    for spec in specs:
        if spec.alias in seen:
            continue
        seen.add(spec.alias)
        models.append(
            {
                "model": spec.alias,
                "display_name": spec.display_name,
                "provider": spec.provider,
            }
        )
    return {"models": models, "default_model": default_model_alias(ai_config)}


def model_catalog_fingerprint(ai_config: dict[str, Any] | None = None) -> str:
    """Bind owner approval to the complete enabled model routing catalog."""
    config = load_ai_config(ai_config)
    if not isinstance(config, dict) or config.get("enabled") is not True:
        return ""
    providers = config.get("providers")
    if not isinstance(providers, dict):
        return ""
    routes = []
    for name, provider in providers.items():
        if not isinstance(name, str) or not isinstance(provider, dict):
            return ""
        enabled = provider.get("enabled", False)
        if not isinstance(enabled, bool):
            return ""
        if not enabled:
            continue
        model, base_url = provider.get("model"), provider.get("base_url")
        if (
            not isinstance(model, str)
            or not model.strip()
            or not isinstance(base_url, str)
            or not base_url.strip()
        ):
            return ""
        try:
            parsed = urlsplit(base_url)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or parsed.query
                or parsed.fragment
            ):
                return ""
        except ValueError:
            return ""
        api_format = api_format_for(name, provider)
        if api_format not in {"anthropic", "openai"}:
            return ""
        routes.append(
            {
                "name": name,
                "model": model,
                "base_url": base_url,
                "api_format": api_format,
                "auth_required": provider.get("auth_required", True),
            }
        )
    if not routes:
        return ""
    primary = config.get("primary_provider")
    if not isinstance(primary, str) and primary is not None:
        return ""
    names = [route["name"] for route in routes]
    primary = primary if primary in names else names[0]
    ordered = [route for route in routes if route["name"] == primary]
    ordered.extend(route for route in routes if route["name"] != primary)
    payload = {"version": 2, "routes": ordered}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def first_local_provider(
    ai_config: dict[str, Any],
    is_local: Callable[[str, dict[str, Any]], bool] = is_local_provider,
) -> str | None:
    """Return the first enabled provider classified as local."""
    if not isinstance(ai_config, dict) or not ai_config.get("enabled", False):
        return None
    providers = ai_config.get("providers") or {}
    if not isinstance(providers, dict):
        return None
    for name in _ordered_provider_names(ai_config):
        provider = providers.get(name)
        if isinstance(provider, dict) and provider.get("enabled", False) and is_local(name, provider):
            return name
    return None


def select_strict_local_provider(
    ai_config: dict[str, Any] | None = None,
    *,
    preferred: str | None = None,
    required_capability: str = "",
) -> str | None:
    """Select a pinned strict-local provider (loopback/RFC1918/ULA only)."""
    cfg = load_ai_config(ai_config)
    if not isinstance(cfg, dict) or cfg.get("enabled") is not True:
        return None
    providers = cfg.get("providers")
    if not isinstance(providers, dict):
        return None

    if preferred is not None:
        if not isinstance(preferred, str) or not preferred.strip():
            return None
        names = [preferred.strip()]
    else:
        names = _ordered_provider_names(cfg)

    for name in names:
        provider = providers.get(name)
        if not isinstance(provider, dict) or provider.get("enabled") is not True:
            continue
        if not provider.get("model"):
            continue
        if resolve_auth_required(name, provider) and not provider_api_key(name, provider):
            continue
        if not is_strict_local_url(provider.get("base_url")):
            continue
        if required_capability and not provider_has_capability(provider, required_capability):
            continue
        return name
    return None


def resolve_task_route(
    ai_config: dict[str, Any] | None,
    profile_name: str = "default_text",
    *,
    preferred_provider: str | None = None,
    local_only: bool | None = None,
    required_capability: str = "",
    retrieval_config: dict[str, Any] | None = None,
    require_endpoint: bool = True,
) -> tuple[TaskProfile, list[str], dict[str, dict[str, Any]]]:
    """Resolve ``(effective_profile, ordered_providers, providers_dict)`` for a task."""
    cfg = load_ai_config(ai_config)
    base_profile = BUILTIN_TASK_PROFILES.get(profile_name) or BUILTIN_TASK_PROFILES["default_text"]
    task_routes = cfg.get("task_routes") if isinstance(cfg.get("task_routes"), dict) else {}
    route_cfg = task_routes.get(profile_name) if isinstance(task_routes.get(profile_name), dict) else {}

    eff_local_only = (
        bool(local_only)
        if local_only is not None
        else bool(route_cfg.get("local_only", base_profile.local_only))
    )
    eff_capability = (
        required_capability
        or str(route_cfg.get("capability") or route_cfg.get("required_capability") or base_profile.required_capability)
    )
    eff_thinking = str(route_cfg.get("thinking") or route_cfg.get("thinking_policy") or base_profile.thinking_policy)
    eff_timeout = int(route_cfg.get("timeout") or base_profile.timeout)
    eff_max_tokens = route_cfg.get("max_tokens", base_profile.max_tokens)
    eff_temp = route_cfg.get("temperature", base_profile.temperature)
    eff_allow_failover = bool(route_cfg.get("allow_failover", base_profile.allow_failover))

    profile = TaskProfile(
        name=profile_name,
        local_only=eff_local_only,
        required_capability=eff_capability,
        thinking_policy=eff_thinking,
        timeout=eff_timeout,
        max_tokens=int(eff_max_tokens) if eff_max_tokens is not None else None,
        temperature=float(eff_temp) if eff_temp is not None else None,
        max_retries=base_profile.max_retries,
        allow_failover=eff_allow_failover,
    )

    route_preferred = preferred_provider or str(route_cfg.get("provider") or "").strip() or None
    if profile_name == "local_rag" and not route_preferred and isinstance(retrieval_config, dict):
        rag_pref = retrieval_config.get("llm_provider")
        if isinstance(rag_pref, str) and rag_pref.strip():
            route_preferred = rag_pref.strip()

    order, providers = provider_catalog(
        cfg,
        preferred=route_preferred,
        local_only=eff_local_only,
        required_capability=eff_capability,
        require_endpoint=require_endpoint,
    )
    if not eff_allow_failover and order:
        if route_preferred:
            order = [name for name in order if name == route_preferred][:1]
        else:
            order = order[:1]
    return profile, order, providers


__all__ = [
    "default_model_alias",
    "first_local_provider",
    "list_model_options",
    "load_ai_config",
    "model_catalog_fingerprint",
    "model_specs",
    "provider_catalog",
    "resolve_model_spec",
    "resolve_task_route",
    "select_strict_local_provider",
]
