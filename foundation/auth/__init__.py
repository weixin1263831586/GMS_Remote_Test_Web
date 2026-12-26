"""Unified authentication primitives: principal/constants, rate limit, approval tokens, request security."""
from __future__ import annotations

from . import approval_tokens, constants, rate_limit, request_security, timestamps
from .approval_tokens import ApprovalTokenServiceMixin
from .constants import (
    AGENT_ROLE,
    AGENT_SCOPES,
    APPROVAL_TOKEN_TTL_SECONDS,
    DEFAULT_AGENT_TOKEN_DAYS,
    ROLE_PERMISSIONS,
    CurrentUser,
)
from .rate_limit import (
    AUTH_BLOCK_MINUTES,
    AUTH_FAILURE_WINDOW_MINUTES,
    AUTH_MAX_ACCOUNT_IP_FAILURES,
    AUTH_MAX_IP_FAILURES,
    AuthRateLimitMixin,
    initialize_auth_attempt_schema,
)
from .request_security import (
    REVERSE_PROXY_REQUIRED_HEADERS,
    SAFE_METHODS,
    authentication_required,
    bootstrap_token,
    bootstrap_token_matches,
    bootstrap_token_required,
    csrf_rejection_reason,
    csrf_rejection_stats,
    reset_csrf_rejection_stats,
    same_origin,
    secure_cookies_enabled,
    validate_websocket_request_with_service,
    websocket_origin_allowed,
)
from .timestamps import RECENT_ACTIVITY_WINDOW, seen_recently


__all__ = [
    "AGENT_ROLE",
    "AGENT_SCOPES",
    "APPROVAL_TOKEN_TTL_SECONDS",
    "AUTH_BLOCK_MINUTES",
    "AUTH_FAILURE_WINDOW_MINUTES",
    "AUTH_MAX_ACCOUNT_IP_FAILURES",
    "AUTH_MAX_IP_FAILURES",
    "DEFAULT_AGENT_TOKEN_DAYS",
    "RECENT_ACTIVITY_WINDOW",
    "REVERSE_PROXY_REQUIRED_HEADERS",
    "ROLE_PERMISSIONS",
    "SAFE_METHODS",
    "ApprovalTokenServiceMixin",
    "AuthRateLimitMixin",
    "CurrentUser",
    "approval_tokens",
    "authentication_required",
    "bootstrap_token",
    "bootstrap_token_matches",
    "bootstrap_token_required",
    "constants",
    "csrf_rejection_reason",
    "csrf_rejection_stats",
    "initialize_auth_attempt_schema",
    "rate_limit",
    "request_security",
    "reset_csrf_rejection_stats",
    "same_origin",
    "secure_cookies_enabled",
    "seen_recently",
    "timestamps",
    "validate_websocket_request_with_service",
    "websocket_origin_allowed",
]
