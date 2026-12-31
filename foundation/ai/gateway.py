"""Unified ``ModelGateway`` facade for all business modules.

Handles TaskProfile routing, strict local-only privacy enforcement, circuit
breaker filtering, failover chain execution, structured JSON extraction,
multimodal vision calls, and structured observability logs — with zero
business-specific prompts or ``features.*`` dependencies.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from typing import Any

from foundation.security.redaction import redact_sensitive_text

from .catalog import (
    first_local_provider,
    list_model_options,
    load_ai_config,
    resolve_task_route,
    select_strict_local_provider,
)
from .health import (
    ProviderCircuitBreaker,
    get_circuit_breaker,
    probe_models_endpoint,
    probe_provider,
    provider_statuses,
)
from .schema import (
    CompletionRequest,
    GatewayResponse,
    api_format_for,
    output_budget,
)
from .transport import (
    build_vision_messages,
    call_provider_chain,
    extract_json_object,
    invoke_chat_completion,
    stopped_gateway_result,
)


logger = logging.getLogger(__name__)


def _should_trip_circuit(status_code: int, error: str) -> bool:
    if status_code >= 500 or status_code == 429:
        return True
    lower = str(error or "").lower()
    return any(
        token in lower
        for token in ("连接失败", "请求超时", "timeout", "timed out", "connection", "502", "503", "504")
    )


class ModelGateway:
    """Unified, framework-independent AI model gateway."""

    def __init__(
        self,
        ai_config: dict[str, Any] | None = None,
        *,
        circuit_breaker: ProviderCircuitBreaker | None = None,
        post_fn: Callable[..., Any] | None = None,
    ) -> None:
        self._explicit_config = ai_config
        self._circuit = circuit_breaker or get_circuit_breaker()
        self._post_fn = post_fn

    def _config(self) -> dict[str, Any]:
        return load_ai_config(self._explicit_config)

    def get_primary_provider(self, preferred: str | None = None) -> str | None:
        _, order, _ = resolve_task_route(
            self._config(),
            "default_text",
            preferred_provider=preferred,
            require_endpoint=False,
        )
        return order[0] if order else None

    def get_local_provider(self) -> str | None:
        return first_local_provider(self._config())

    def get_strict_local_provider(
        self,
        preferred: str | None = None,
        *,
        required_capability: str = "",
    ) -> str | None:
        return select_strict_local_provider(
            self._config(),
            preferred=preferred,
            required_capability=required_capability,
        )

    def _filter_by_circuit(self, order: list[str]) -> list[str]:
        if len(order) <= 1:
            return order
        healthy = [name for name in order if not self._circuit.is_open(name)]
        # If every provider is open, still allow attempting in original order (half-open probe).
        return healthy if healthy else order

    def complete(self, request: CompletionRequest) -> GatewayResponse:
        """Execute one text/chat completion according to ``request.profile``."""
        started = time.monotonic()
        if request.stop is not None and request.stop():
            return GatewayResponse(
                success=False,
                profile=request.profile,
                status="stopped",
                stopped=True,
                exit_confirmed=True,
                error="已停止",
            )

        cfg = self._config()
        profile, order, providers = resolve_task_route(
            cfg,
            request.profile,
            preferred_provider=request.preferred_provider,
            local_only=request.local_only,
            required_capability=request.required_capability,
        )
        if not order:
            msg = (
                "未配置有效的本地模型"
                if profile.local_only
                else "未配置可用的 AI 提供商"
            )
            return GatewayResponse(
                success=False,
                profile=profile.name,
                status="unconfigured",
                error=msg,
                latency_ms=round((time.monotonic() - started) * 1000),
            )

        preferred = order[0]
        allow_failover = (
            profile.allow_failover
            if request.allow_failover is None
            else bool(request.allow_failover)
        )
        candidate_order = self._filter_by_circuit(order) if allow_failover else order[:1]

        messages = list(request.messages) if request.messages is not None else []
        if not messages:
            if request.system_prompt:
                messages.append({"role": "system", "content": request.system_prompt})
            messages.append({"role": "user", "content": request.user_prompt})

        eff_timeout = request.timeout if request.timeout is not None else profile.timeout
        eff_retries = request.max_retries if request.max_retries is not None else profile.max_retries
        eff_thinking = request.thinking_policy or profile.thinking_policy
        eff_temp = request.temperature if request.temperature is not None else profile.temperature
        eff_max_tokens = request.max_tokens if request.max_tokens is not None else profile.max_tokens

        def _invoke(provider_name: str, provider_cfg: dict[str, Any]) -> dict[str, Any]:
            completion = invoke_chat_completion(
                provider_name,
                provider_cfg,
                messages=messages,
                max_tokens=output_budget(provider_cfg, eff_max_tokens),
                system_prompt=request.system_prompt,
                tools=request.tools,
                tool_choice=request.tool_choice,
                timeout=eff_timeout,
                max_retries=eff_retries,
                thinking_policy=eff_thinking,
                temperature=eff_temp,
                direct=True if profile.local_only else None,
                allow_redirects=False if profile.local_only else None,
                stop=request.stop,
                post_fn=self._post_fn,
            )
            if completion.stopped:
                return stopped_gateway_result(exited=completion.exit_confirmed)
            if completion.success:
                self._circuit.record_success(provider_name)
                return {
                    "success": True,
                    "text": completion.text,
                    "tool_calls": getattr(completion, "tool_calls", ()) or (),
                    "status": completion.state,
                    "status_code": completion.status_code,
                    "truncated": completion.truncated,
                    "model": str(provider_cfg.get("model") or ""),
                }
            if _should_trip_circuit(completion.status_code, completion.error):
                self._circuit.record_failure(provider_name, completion.error)
            return {
                "success": False,
                "status": completion.state,
                "status_code": completion.status_code,
                "error": redact_sensitive_text(completion.error or "模型调用失败"),
                "model": str(provider_cfg.get("model") or ""),
            }

        chain = call_provider_chain(candidate_order, providers, _invoke)
        latency_ms = round((time.monotonic() - started) * 1000)

        response = GatewayResponse(
            success=bool(chain.get("success")),
            text=str(chain.get("text") or ""),
            tool_calls=tuple(chain.get("tool_calls") or ()),
            provider=str(chain.get("provider") or ""),
            model=str(chain.get("model") or ""),
            profile=profile.name,
            status=str(chain.get("status") or ("completed" if chain.get("success") else "failed")),
            error=str(chain.get("error") or ""),
            status_code=int(chain.get("status_code") or 0),
            truncated=bool(chain.get("truncated")),
            stopped=bool(chain.get("stopped")),
            exit_confirmed=bool(chain.get("exit_confirmed", True)),
            fallback_used=bool(chain.get("fallback_used")),
            preferred_provider=preferred,
            attempted_providers=tuple(chain.get("attempted_providers") or ()),
            provider_errors=tuple(chain.get("provider_errors") or ()),
            latency_ms=latency_ms,
        )
        logger.info(
            "[ai.gateway] profile=%s provider=%s model=%s status=%s fallback=%s latency_ms=%d",
            response.profile,
            response.provider or "-",
            response.model or "-",
            response.status,
            response.fallback_used,
            response.latency_ms,
        )
        return response

    def complete_json(self, request: CompletionRequest) -> GatewayResponse:
        """Execute completion and extract a validated JSON object from the model output."""
        resp = self.complete(request)
        if not resp.success:
            return resp
        parsed = extract_json_object(resp.text, required_keys=request.required_keys)
        if parsed is None:
            return GatewayResponse(
                success=False,
                text=resp.text,
                provider=resp.provider,
                model=resp.model,
                profile=resp.profile,
                status="invalid_json",
                error="invalid_json_payload",
                status_code=resp.status_code,
                truncated=resp.truncated,
                fallback_used=resp.fallback_used,
                preferred_provider=resp.preferred_provider,
                attempted_providers=resp.attempted_providers,
                provider_errors=resp.provider_errors,
                latency_ms=resp.latency_ms,
            )
        if isinstance(parsed.get("summary"), str) and parsed["summary"].lstrip().startswith("{"):
            try:
                nested = json.loads(parsed["summary"])
                if isinstance(nested, dict):
                    parsed = nested
            except ValueError:
                pass
        return GatewayResponse(
            success=True,
            text=resp.text,
            data=parsed,
            provider=resp.provider,
            model=resp.model,
            profile=resp.profile,
            status=resp.status,
            status_code=resp.status_code,
            truncated=resp.truncated,
            fallback_used=resp.fallback_used,
            preferred_provider=resp.preferred_provider,
            attempted_providers=resp.attempted_providers,
            provider_errors=resp.provider_errors,
            latency_ms=resp.latency_ms,
        )

    def complete_vision(
        self,
        user_prompt: str,
        images: list[str],
        *,
        system_prompt: str = "",
        extra_text_blocks: list[str] | None = None,
        profile: str = "private_vision",
        preferred_provider: str | None = None,
        max_tokens: int | None = None,
        stop: Callable[[], bool] | None = None,
    ) -> GatewayResponse:
        """Execute one read-only multimodal completion using a vision-capable provider."""
        if not images:
            return GatewayResponse(
                success=False,
                profile=profile,
                status="invalid_request",
                error="未提供待分析图片",
            )
        cfg = self._config()
        resolved_profile, order, providers = resolve_task_route(
            cfg,
            profile,
            preferred_provider=preferred_provider,
            required_capability="image_in",
        )
        if not order:
            return GatewayResponse(
                success=False,
                profile=resolved_profile.name,
                status="unconfigured",
                error="未配置支持视觉的本地模型",
            )
        provider_name = order[0]
        provider_cfg = providers[provider_name]
        api_format = api_format_for(provider_name, provider_cfg)
        messages = build_vision_messages(
            user_prompt,
            images,
            api_format=api_format,
            system_prompt=system_prompt,
            extra_text_blocks=extra_text_blocks,
        )
        return self.complete(
            CompletionRequest(
                messages=messages,
                system_prompt=system_prompt,
                profile=resolved_profile.name,
                preferred_provider=provider_name,
                local_only=resolved_profile.local_only,
                required_capability="image_in",
                max_tokens=max_tokens or output_budget(provider_cfg, ceiling=4096),
                allow_failover=False,
                stop=stop,
            )
        )

    def status_snapshot(
        self,
        *,
        retrieval_config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return sanitized provider readiness, active routes, and UI model options."""
        cfg = self._config()
        statuses = provider_statuses(cfg, circuit_breaker=self._circuit)
        local_provider = first_local_provider(cfg) or ""
        primary_provider = self.get_primary_provider() or ""
        _, rag_order, _ = resolve_task_route(
            cfg, "local_rag", retrieval_config=retrieval_config
        )
        _, vision_order, _ = resolve_task_route(cfg, "private_vision")
        return {
            "local_provider": local_provider,
            "primary_provider": primary_provider,
            "providers": statuses,
            "routes": {
                "default_text": primary_provider,
                "local_rag": rag_order[0] if rag_order else "",
                "private_vision": vision_order[0] if vision_order else "",
            },
            "model_options": list_model_options(cfg),
        }

    def probe(self, provider_name: str, *, mode: str = "inference") -> dict[str, Any]:
        """Probe one provider via lightweight ``/v1/models`` or tiny inference."""
        cfg = self._config()
        if str(mode or "").strip().lower() == "models":
            return probe_models_endpoint(cfg, provider_name)

        def _gen(name: str, provider_cfg: dict, user_prompt: str, system_prompt: str, max_tokens: int) -> dict:
            resp = self.complete(
                CompletionRequest(
                    user_prompt=user_prompt,
                    system_prompt=system_prompt,
                    profile="default_text",
                    preferred_provider=name,
                    max_tokens=max_tokens,
                    allow_failover=False,
                )
            )
            return resp.to_legacy_dict()

        return probe_provider(cfg, provider_name, _gen)


def get_model_gateway(
    ai_config: dict[str, Any] | None = None,
    *,
    post_fn: Callable[..., Any] | None = None,
) -> ModelGateway:
    """Return a ``ModelGateway`` bound to the live config or an explicit snapshot."""
    return ModelGateway(ai_config, post_fn=post_fn)


__all__ = [
    "ModelGateway",
    "get_model_gateway",
]
