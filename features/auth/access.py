"""FastAPI principal and authorization dependencies."""

from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass

from fastapi import HTTPException, Request
from starlette.requests import HTTPConnection

from foundation.auth.constants import AGENT_ROLE, CurrentUser
from foundation.config.runtime_env import env_get
from foundation.security import bearer_token

from .authority import is_machine_principal
from .request_security import authentication_required
from .service import AUTH_COOKIE_NAME, ELEVATION_MINUTES, auth_service


def admin_sudo_mode_enabled() -> bool:
    """Return True when admin accounts also require a live Sudo elevation window."""
    raw = str(env_get("GMS_ADMIN_SUDO_MODE", "1") or "1").strip().lower()
    return raw not in {"0", "false", "off", "no"}


def build_elevation_required_detail(
    message: str = "Elevation required",
    *,
    action_label: str | None = None,
    extra: dict[str, object] | None = None,
) -> dict[str, object]:
    """Build the single canonical elevation-challenge payload across HTTP, WS, and workflow layers."""
    detail: dict[str, object] = {
        "code": "elevation_required",
        "message": message,
        "elevation_required": True,
        "elevation_ttl_minutes": ELEVATION_MINUTES,
    }
    if action_label:
        detail["action_label"] = action_label
    if extra:
        detail.update(extra)
    return detail


def _raise_elevation_or_denied(
    request: Request,
    user: CurrentUser,
    *,
    message: str = "Elevation required",
    action_label: str | None = None,
) -> None:
    """Emit a structured step-up challenge only for human browser sessions."""
    if _identity_auth_method(request, user) == "session":
        detail = build_elevation_required_detail(message, action_label=action_label)
        raise HTTPException(status_code=403, detail=detail)
    raise HTTPException(status_code=403, detail="Permission denied")


def _has_bearer_scheme(authorization: str | None) -> bool:
    return (authorization or "").lower().split(maxsplit=1)[:1] == ["bearer"]


def get_authenticated_user(request: HTTPConnection) -> CurrentUser | None:
    user = getattr(request.state, "current_user", None)
    if isinstance(user, CurrentUser):
        return user
    # Bearer credentials from the Authorization header, in priority order:
    # (1) a short-TTL machine capability token (ADR 0012) minted in-process
    # by the automation worker, (2) an Agent Service Token (ADR 0006).
    # An invalid/unknown Bearer token fails closed — it must not silently
    # fall back to cookie auth or dev-mode anonymity
    # (request.state.credentials_rejected marks the difference).
    auth_header = request.headers.get("Authorization")
    if _has_bearer_scheme(auth_header):
        credential = bearer_token(auth_header)
        if not credential:
            request.state.auth_method = "invalid_agent_token"
            request.state.credentials_rejected = True
            return None
        if credential.startswith("gmscap_v1_"):
            from .authority import verify_capability_token

            principal = verify_capability_token(credential)
            if principal is None:
                request.state.auth_method = "invalid_capability_token"
                request.state.credentials_rejected = True
                return None
            request.state.current_user = principal
            request.state.auth_method = "machine_authority"
            return principal
        principal, record = auth_service.get_agent_token_principal(credential)
        request.state.agent_token_record = record
        if principal is None:
            request.state.auth_method = "invalid_agent_token"
            request.state.credentials_rejected = True
            return None
        request.state.current_user = principal
        request.state.auth_method = "agent_token"
        return principal
    request.state.auth_method = "session"
    token = request.cookies.get(AUTH_COOKIE_NAME)
    user = auth_service.get_user_for_token(token)
    if user:
        request.state.current_user = user
    elif token:
        request.state.credentials_rejected = True
    return user


def require_authenticated_user(request: Request) -> CurrentUser:
    user = get_authenticated_user(request)
    if not user:
        method = getattr(request.state, "auth_method", None)
        if method in {"invalid_agent_token", "invalid_capability_token"}:
            raise HTTPException(
                status_code=401, detail="Invalid agent credentials"
            )
        raise HTTPException(status_code=401, detail="Authentication required")
    return user


def require_authenticated_user_when_auth_required(
    request: Request,
) -> CurrentUser | None:
    """Use an authenticated user when required, while preserving dev mode."""

    user = get_authenticated_user(request)
    if user:
        return user
    if not authentication_required() and not getattr(request.state, "credentials_rejected", False):
        return None
    raise HTTPException(status_code=401, detail="Authentication required")


def _identity_auth_method(request: HTTPConnection, user: CurrentUser) -> str:
    """Classify cached principals even when a route adapter supplies no auth metadata."""
    if user.role == AGENT_ROLE:
        return "agent_token"
    if is_machine_principal(user):
        return "machine_authority"
    return getattr(request.state, "auth_method", None) or "session"


def _require_human(request: Request, user: CurrentUser) -> CurrentUser:
    if _identity_auth_method(request, user) != "session":
        raise HTTPException(status_code=403, detail={
            "message": "Agent tokens cannot call this endpoint", "agent_forbidden": True,
        })
    return user


def require_human_principal(request: Request) -> CurrentUser:
    """Refuse agent/machine principals on always-authenticated endpoints.

    Mutation surfaces (e.g. ATS run create/cancel/retry) already require an
    authenticated principal; this adds the human-only rule of ADR 0012 on
    top, so neither agent tokens nor machine capabilities pass.
    """

    return _require_human(request, require_authenticated_user(request))


def require_human_principal_when_auth_required(
    request: Request,
) -> CurrentUser | None:
    """Authenticate like today, but refuse non-human principals.

    The MCP tool allowlist is not a security boundary — an agent
    token can call REST endpoints directly with its Bearer credential. VPN,
    SSH helpers and suite management are human-operator surfaces: without a
    matching agent scope they must fail closed here, server-side.
    Machine capability principals (ADR 0012) are likewise refused: the
    automation worker must not create chained runs through its own stage
    authority.
    """

    user = require_authenticated_user_when_auth_required(request)
    return _require_human(request, user) if user is not None else None


@dataclass(frozen=True)
class IdentityContext:
    """Immutable request identity; authority and host routing are separate.

    A human session has a login user; a service/machine principal acts on
    behalf of an explicit account and has no browser login user.
    host_id is only populated by the host adapter when needed.
    """

    user_id: str | None
    actor_id: str
    owner_id: str
    auth_method: str
    principal: CurrentUser | None
    host_id: str | None = None


def get_identity_context(request: HTTPConnection) -> IdentityContext | None:
    """Resolve one authenticated identity from the common principal pipeline."""
    user = get_authenticated_user(request)
    if user is None:
        return None
    method = _identity_auth_method(request, user)
    machine = method in {"agent_token", "machine_authority"}
    if machine and (not user.resource_owner_id or user.resource_owner_id == user.actor_id):
        raise HTTPException(status_code=401, detail="Machine principal has no account owner")
    return IdentityContext(
        user_id=None if machine else user.actor_id,
        actor_id=user.actor_id,
        owner_id=user.resource_owner_id,
        auth_method=method,
        principal=user,
    )


def require_identity_context(
    request: HTTPConnection,
    *,
    development_resolver: Callable[[HTTPConnection], str] | None = None,
) -> IdentityContext:
    """Require an authenticated identity; only explicit dev mode may resolve an anonymous client."""
    identity = get_identity_context(request)
    if identity is not None:
        return identity
    if authentication_required() or getattr(request.state, "credentials_rejected", False):
        raise HTTPException(status_code=401, detail="Authentication required")
    if development_resolver is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    actor = development_resolver(request)
    if not actor:
        raise HTTPException(status_code=401, detail="Anonymous client identity unavailable")
    return IdentityContext(None, actor, actor, "development", None)


def principal_owner_id(request: Request) -> str:
    """Return the account id that should OWN newly-created resources.

    Actor vs resource owner (ADR 0010): an agent service token creates
    resources on behalf of its enrolling account, so the resource owner is
    the token's ``owner_user_id`` — not the synthetic ``agent:<token_id>``.
    Revoking/rotating the token then keeps those resources visible to the
    account instead of orphaning them. Audit trails that need the acting
    principal record ``user.id`` / ``user.actor_id`` alongside.
    """

    return require_identity_context(request).owner_id


def is_cross_owner_admin(request: HTTPConnection | None, user: CurrentUser | None) -> bool:
    """Return True when ``user`` is a permanent platform admin allowed to cross owner boundaries.

    Temporary step-up elevation (``is_elevated``) unlocks privileged system
    operations for a browser session without changing the account's role or
    granting blanket cross-account data reads.
    """
    _ = request
    return bool(user is not None and user.role == "admin")


def request_owner_scope(
    request: Request,
    *,
    anonymous_owner_resolver: Callable[[Request], str],
) -> tuple[str, bool]:
    """Return ``(owner_id, is_admin)`` using the account resource owner (ADR 0010)."""
    user = get_authenticated_user(request)
    if user is None:
        user = require_authenticated_user_when_auth_required(request)
    if user is None:
        return anonymous_owner_resolver(request), False
    if is_cross_owner_admin(request, user):
        return "", True
    return user.resource_owner_id, False


def principal_owner_id_when_auth_required(request: Request) -> str | None:
    """Resource-owner id when authenticated, anonymous passthrough in dev mode.

    Mirrors ``principal_owner_id`` for endpoints that stay usable without a
    global login (dev deployments): anonymous callers keep their explicit
    ``owner_id_from_request`` value, authenticated callers always own
    through the account id (ADR 0010) — never the synthetic actor id.
    """

    identity = get_identity_context(request)
    if identity is not None:
        return identity.owner_id
    if not authentication_required() and not getattr(request.state, "credentials_rejected", False):
        return None
    raise HTTPException(status_code=401, detail="Authentication required")


def transfer_owner_id(
    request: Request,
    *,
    anonymous_owner_resolver: Callable[[Request], str] | None = None,
) -> str:
    """Return the canonical ``/api/transfers`` principal key for ``request``.

    Authenticated principals (human session, Agent Service Token, or machine
    capability token) always map to ``owner:<resource_owner_id>`` (ADR 0010),
    preventing cross-account collisions when two accounts create Agent Tokens
    with the same display name while letting an account's own human session and
    Agent Tokens share transfer sessions. In dev-mode anonymous requests, falls
    back to ``client:<client_id>`` when ``anonymous_owner_resolver`` is given.
    """

    user = get_authenticated_user(request)
    if user is None:
        user = require_authenticated_user_when_auth_required(request)
    if user is not None:
        return f"owner:{user.resource_owner_id}"
    if anonymous_owner_resolver is not None:
        client_id = str(anonymous_owner_resolver(request) or "").strip()
        if client_id:
            return f"client:{client_id}"
    return ""


def principal_actor_id(request: Request) -> str:
    """Return the ACTING principal id for audit attribution."""

    return require_identity_context(request).actor_id


def principal_display_name(request: Request) -> str:
    """Return the human-readable username for device claim records."""

    return require_authenticated_user(request).username


def require_resource_owner(
    request: Request,
    owner_id: object,
    *,
    not_found_detail: str = "resource not found",
) -> CurrentUser:
    """Enforce an owner boundary without revealing cross-user identifiers.

    Ownership is compared against the RESOURCE owner account (ADR 0010):
    an agent token may access resources owned by its enrolling account.
    """

    user = require_authenticated_user(request)
    if not is_cross_owner_admin(request, user) and str(owner_id or "") != user.resource_owner_id:
        raise HTTPException(status_code=404, detail=not_found_detail)
    return user


def require_resource_owner_when_auth_required(
    request: Request,
    owner_id: object,
    *,
    not_found_detail: str = "resource not found",
) -> CurrentUser | None:
    """Enforce an owner boundary in authenticated mode, allow anonymous in dev mode.

    Mirrors require_authenticated_user_when_auth_required: when authentication is
    not globally enforced (internal/dev deployments), anonymous callers may access
    shared resources such as cancelling a running test.
    """

    user = get_authenticated_user(request)
    if user:
        if not is_cross_owner_admin(request, user) and str(owner_id or "") != user.resource_owner_id:
            raise HTTPException(status_code=404, detail=not_found_detail)
        return user
    if not authentication_required() and not getattr(request.state, "credentials_rejected", False):
        return None
    raise HTTPException(status_code=401, detail="Authentication required")


def has_role(request: HTTPConnection, user: CurrentUser, roles: Collection[str]) -> bool:
    """Apply the role and temporary administrator rules to a resolved principal."""
    return user.role in roles or ("admin" in roles and is_elevated(request))


def require_role(*roles: str):
    allowed = set(roles)

    def dependency(request: Request) -> CurrentUser:
        user = require_authenticated_user(request)
        if has_role(request, user, allowed):
            return user
        # Temporary administrator verification intentionally does not mutate
        # the client's account role. Legacy admin-only dependencies must honor
        # that elevated session, otherwise the UI receives a plain
        # "Permission denied" after successful administrator verification.
        if "admin" in allowed:
            _raise_elevation_or_denied(request, user)
        raise HTTPException(status_code=403, detail="Permission denied")

    return dependency


def require_role_when_auth_required(*roles: str):
    """Require a role in authenticated deployments, but keep dev anonymous mode usable."""

    role_dependency = require_role(*roles)

    def dependency(request: Request) -> CurrentUser | None:
        if require_authenticated_user_when_auth_required(request) is None:
            return None
        return role_dependency(request)

    return dependency


def has_permission(
    request: HTTPConnection,
    user: CurrentUser,
    permission: str,
    *,
    revalidate_session: bool = False,
) -> bool:
    """Resolve permanent permission or live temporary human administrator authority."""
    if user.has_permission(permission):
        return True
    if _identity_auth_method(request, user) != "session":
        return False
    if revalidate_session:
        return is_elevated(request, revalidate_session=True)
    return is_elevated(request)


def require_permission(permission: str):
    def dependency(request: Request) -> CurrentUser:
        user = require_authenticated_user(request)
        if has_permission(request, user, permission):
            return user
        # Only browser sessions can acquire temporary administrator authority.
        # Machine/agent scope denials must remain terminal, not step-up requests.
        _raise_elevation_or_denied(request, user)

    return dependency


def require_permission_when_auth_required(permission: str):
    """Require a permission in authenticated deployments, but keep dev anonymous mode."""

    permission_dependency = require_permission(permission)

    def dependency(request: Request) -> CurrentUser | None:
        if require_authenticated_user_when_auth_required(request) is None:
            return None
        return permission_dependency(request)

    return dependency


def is_elevated(request: HTTPConnection, *, revalidate_session: bool = False) -> bool:
    """Check administrator authority, revalidating long-lived connections when requested."""
    # Bearer and machine credentials never inherit human cookie authority.
    if getattr(request.state, "auth_method", None) not in {None, "session"}:
        return False
    if revalidate_session:
        if _has_bearer_scheme(request.headers.get("Authorization")):
            return False
        user = auth_service.get_user_for_token(request.cookies.get(AUTH_COOKIE_NAME), refresh=False)
    else:
        user = get_authenticated_user(request)
        if getattr(request.state, "auth_method", None) != "session":
            return False
    if user is None or _identity_auth_method(request, user) != "session":
        return False
    if user.role == "admin" and not admin_sudo_mode_enabled():
        return True
    cached = getattr(request.state, "is_elevated", None)
    if not revalidate_session and cached is not None:
        return bool(cached)
    grant = auth_service.get_elevation_grant(request.cookies.get(AUTH_COOKIE_NAME))
    elevated = bool(grant)
    if not revalidate_session:
        request.state.is_elevated = elevated
        request.state.elevation_grant = grant
    return elevated


def require_elevated_admin(request: Request) -> CurrentUser:
    """Require a live elevated human session (admin Sudo window or temporary grant)."""
    user = require_authenticated_user(request)
    if not is_elevated(request):
        _raise_elevation_or_denied(request, user)
    return user


def require_account_admin(request: Request) -> CurrentUser:
    """Require an account whose own role is admin; temporary grants do not qualify.

    Guards durable account and role management changes (users).
    Checks account role BEFORE elevation freshness so non-admin users never
    enter a futile elevation prompt loop.
    """
    user = require_authenticated_user(request)
    if user.role != "admin":
        raise HTTPException(
            status_code=403,
            detail={"message": "Account administrator required"},
        )
    return require_elevated_admin(request)


def require_elevated_admin_when_auth_required(request: Request) -> CurrentUser | None:
    """Require admin verification in production while preserving dev mode."""

    if require_authenticated_user_when_auth_required(request) is None:
        return None
    return require_elevated_admin(request)


def require_agent_scope(scope: str):
    """Require an agent principal carrying ``scope`` (human roles also pass)."""

    def dependency(request: Request) -> CurrentUser:
        user = require_authenticated_user(request)
        if user.has_permission(scope):
            return user
        raise HTTPException(
            status_code=403,
            detail={
                "message": f"Agent token scope '{scope}' required",
                "scope_required": scope,
            },
        )

    return dependency


def ensure_agent_worker_allowed(request: Request, worker_id: str) -> None:
    """Enforce the token's allowed_workers ACL (no-op for human sessions)."""

    if getattr(request.state, "auth_method", None) != "agent_token":
        return
    record = getattr(request.state, "agent_token_record", None)
    if not auth_service.agent_acl_allows(record, "workers", str(worker_id or "")):
        raise HTTPException(
            status_code=403,
            detail=f"Agent token is not allowed to target worker '{worker_id}'",
        )


def ensure_agent_device_allowed(request: Request, serial: str) -> None:
    """Enforce the token's allowed_devices ACL (no-op for human sessions)."""

    if getattr(request.state, "auth_method", None) != "agent_token":
        return
    record = getattr(request.state, "agent_token_record", None)
    if not auth_service.agent_acl_allows(record, "devices", str(serial or "")):
        raise HTTPException(
            status_code=403,
            detail=f"Agent token is not allowed to target device '{serial}'",
        )
