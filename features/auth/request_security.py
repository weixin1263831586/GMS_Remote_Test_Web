from __future__ import annotations

import logging
import threading
from urllib.parse import urlsplit

from starlette.requests import HTTPConnection

from foundation import runtime_env
from foundation.runtime_settings import allowed_origins, runtime_environment
from foundation.security import secrets_equal

from .constants import CurrentUser
from .service import AUTH_COOKIE_NAME, auth_service


logger = logging.getLogger(__name__)

SAFE_METHODS = {"GET", "HEAD", "OPTIONS", "TRACE"}
REVERSE_PROXY_REQUIRED_HEADERS = (
    "Host",
    "Origin",
    "Referer",
    "Sec-Fetch-Site",
    "X-Forwarded-Proto",
)

_csrf_rejection_lock = threading.Lock()
_csrf_rejection_counts: dict[str, int] = {}


def csrf_rejection_stats() -> dict[str, int]:
    """Return a snapshot of CSRF / origin rejection counts keyed by reason code."""
    with _csrf_rejection_lock:
        return dict(_csrf_rejection_counts)


def reset_csrf_rejection_stats() -> None:
    """Clear in-memory CSRF rejection counters (intended for tests)."""
    with _csrf_rejection_lock:
        _csrf_rejection_counts.clear()


def _record_csrf_rejection(
    connection: HTTPConnection,
    *,
    code: str,
    reason: str,
    fetch_site: str,
    has_origin: bool,
    has_referer: bool,
) -> str:
    """Increment structured CSRF rejection metrics and emit a sanitized warning."""
    with _csrf_rejection_lock:
        _csrf_rejection_counts[code] = _csrf_rejection_counts.get(code, 0) + 1
        total_for_code = _csrf_rejection_counts[code]

    method = str(connection.scope.get("method") or "WS").upper()
    path = str(connection.scope.get("path") or "/")[:200]
    host = str(connection.headers.get("host") or "").strip()[:120]
    scheme = str(connection.url.scheme or "").lower()
    proxy_hint = (
        f" If behind a reverse proxy, ensure headers {', '.join(REVERSE_PROXY_REQUIRED_HEADERS)} are forwarded."
        if code in {"missing_origin_and_referer", "origin_not_allowed", "referer_not_allowed", "websocket_origin_blocked"}
        else ""
    )
    logger.warning(
        "CSRF/origin check rejected request: code=%s count=%d method=%s path=%s scheme=%s host=%s "
        "sec_fetch_site=%s origin_present=%s referer_present=%s.%s",
        code,
        total_for_code,
        method,
        path,
        scheme or "-",
        host or "-",
        fetch_site or "-",
        has_origin,
        has_referer,
        proxy_hint,
    )
    return reason


def _configured_flag(name: str, default: bool) -> bool:
    """Missing uses ``default``. A set value is true only for 1/true/yes/on.

    A blank value is present, so it is false. ``env_flag`` treats a blank
    value as missing and would fall back to the production default instead.
    """
    raw = runtime_env.env_get(name)
    if raw is None:
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def authentication_required() -> bool:
    """返回是否全局强制浏览器和 API 认证。"""

    return _configured_flag("GMS_AUTH_REQUIRED", runtime_environment() == "production")


def secure_cookies_enabled() -> bool:
    return _configured_flag("GMS_SECURE_COOKIES", runtime_environment() == "production")


def bootstrap_token() -> str:
    """一次性初始化令牌；设置后 /api/auth/setup 必须携带它。"""
    return runtime_env.bootstrap_token()


def bootstrap_token_required() -> bool:
    """Return whether first-run setup must supply the bootstrap token."""
    return bool(bootstrap_token())


def bootstrap_token_matches(connection: HTTPConnection) -> bool:
    """Constant-time comparison of the X-GMS-Bootstrap-Token header."""
    expected = bootstrap_token()
    if not expected:
        return True
    supplied = str(connection.headers.get("x-gms-bootstrap-token") or "")
    return secrets_equal(expected, supplied)


def _normalized_origin(value: str) -> str:
    try:
        parsed = urlsplit(str(value or "").strip())
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return ""
        # .port raises ValueError for malformed/out-of-range ports; treat the
        # whole header as unparseable instead of failing the request.
        default_port = 443 if parsed.scheme == "https" else 80
        port = parsed.port or default_port
    except ValueError:
        return ""
    host = parsed.hostname.lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    suffix = "" if port == default_port else f":{port}"
    return f"{parsed.scheme}://{host}{suffix}"


def _allowed_origins(connection: HTTPConnection) -> set[str]:
    host = str(connection.headers.get("host") or "").strip()
    scheme = str(connection.url.scheme or "http").lower()
    if scheme == "ws":
        scheme = "http"
    elif scheme == "wss":
        scheme = "https"
    expected = _normalized_origin(f"{scheme}://{host}")
    configured = {
        _normalized_origin(item)
        for item in allowed_origins()
    }
    configured.discard("")
    if expected:
        configured.add(expected)
    return configured


def same_origin(connection: HTTPConnection, candidate: str) -> bool:
    normalized = _normalized_origin(candidate)
    return bool(normalized and normalized in _allowed_origins(connection))


def csrf_rejection_reason(connection: HTTPConnection) -> str:
    """Return an error string when an unsafe browser request is cross-site.

    Modern browsers always send ``Origin`` or Fetch Metadata for unsafe requests.
    Non-browser API clients may omit both and are not CSRF-capable, so they remain
    usable. Applying the origin check before login also protects first-run setup
    from being claimed by a malicious site in the administrator's browser.
    """

    if connection.scope.get("method", "GET").upper() in SAFE_METHODS:
        return ""

    fetch_site = str(connection.headers.get("sec-fetch-site") or "").strip().lower()
    origin = str(connection.headers.get("origin") or "").strip()
    referer = str(connection.headers.get("referer") or "").strip()
    has_origin = bool(origin)
    has_referer = bool(referer)

    if fetch_site == "cross-site":
        return _record_csrf_rejection(
            connection,
            code="cross_site_fetch_metadata",
            reason="Cross-site request blocked",
            fetch_site=fetch_site,
            has_origin=has_origin,
            has_referer=has_referer,
        )

    if origin:
        if same_origin(connection, origin):
            return ""
        return _record_csrf_rejection(
            connection,
            code="origin_not_allowed",
            reason="Request origin is not allowed",
            fetch_site=fetch_site,
            has_origin=has_origin,
            has_referer=has_referer,
        )

    if referer:
        if same_origin(connection, referer):
            return ""
        return _record_csrf_rejection(
            connection,
            code="referer_not_allowed",
            reason="Request referer is not allowed",
            fetch_site=fetch_site,
            has_origin=has_origin,
            has_referer=has_referer,
        )

    if fetch_site:
        return _record_csrf_rejection(
            connection,
            code="missing_origin_and_referer",
            reason="Browser request is missing Origin and Referer",
            fetch_site=fetch_site,
            has_origin=has_origin,
            has_referer=has_referer,
        )
    return ""


def websocket_origin_allowed(connection: HTTPConnection) -> bool:
    """Validate browser WebSocket origins while preserving non-browser clients."""

    origin = str(connection.headers.get("origin") or "").strip()
    fetch_site = str(connection.headers.get("sec-fetch-site") or "").strip().lower()
    if not origin:
        if not fetch_site:
            return True
        _record_csrf_rejection(
            connection,
            code="websocket_origin_blocked",
            reason="WebSocket request is missing Origin",
            fetch_site=fetch_site,
            has_origin=False,
            has_referer=bool(str(connection.headers.get("referer") or "").strip()),
        )
        return False
    if same_origin(connection, origin):
        return True
    _record_csrf_rejection(
        connection,
        code="websocket_origin_blocked",
        reason="WebSocket origin is not allowed",
        fetch_site=fetch_site,
        has_origin=True,
        has_referer=bool(str(connection.headers.get("referer") or "").strip()),
    )
    return False


def validate_websocket_request(
    connection: HTTPConnection,
) -> tuple[CurrentUser | None, int | None]:
    """Authenticate a WebSocket handshake and return an optional close code."""

    if not websocket_origin_allowed(connection):
        return None, 4403
    token = connection.cookies.get(AUTH_COOKIE_NAME)
    user = auth_service.get_user_for_token(token)
    if (authentication_required() or token) and not user:
        return None, 4401
    return user, None
