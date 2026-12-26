"""Feature adapter binding ``auth_service`` to ``foundation.auth.request_security``."""
from __future__ import annotations

from starlette.requests import HTTPConnection

from foundation.auth.constants import CurrentUser
from foundation.auth.request_security import (
    REVERSE_PROXY_REQUIRED_HEADERS,
    SAFE_METHODS,
    _allowed_origins,
    _configured_flag,
    _csrf_rejection_counts,
    _csrf_rejection_lock,
    _normalized_origin,
    _record_csrf_rejection,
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

from .service import AUTH_COOKIE_NAME, auth_service


def validate_websocket_request(
    connection: HTTPConnection,
) -> tuple[CurrentUser | None, int | None]:
    """Authenticate a WebSocket handshake and return an optional close code."""
    return validate_websocket_request_with_service(
        connection,
        cookie_name=AUTH_COOKIE_NAME,
        get_user_for_token=auth_service.get_user_for_token,
    )


__all__ = [
    "AUTH_COOKIE_NAME",
    "REVERSE_PROXY_REQUIRED_HEADERS",
    "SAFE_METHODS",
    "_allowed_origins",
    "_configured_flag",
    "_csrf_rejection_counts",
    "_csrf_rejection_lock",
    "_normalized_origin",
    "_record_csrf_rejection",
    "auth_service",
    "authentication_required",
    "bootstrap_token",
    "bootstrap_token_matches",
    "bootstrap_token_required",
    "csrf_rejection_reason",
    "csrf_rejection_stats",
    "reset_csrf_rejection_stats",
    "same_origin",
    "secure_cookies_enabled",
    "validate_websocket_request",
    "validate_websocket_request_with_service",
    "websocket_origin_allowed",
]
