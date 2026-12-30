from __future__ import annotations

import ipaddress
from collections.abc import Callable

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from foundation.auth.constants import ROLE_PERMISSIONS, CurrentUser
from foundation.config import config_manager
from foundation.net.networking import get_client_ip
from foundation.security import secrets_equal
from foundation.ssh_runtime.client import SSHD_INSTALL_GUIDE
from foundation.storage.cache import TTLCache
from foundation.web.error_model import ApiError
from foundation.web.responses import error_response, success_response

from .access import (
    get_authenticated_user,
    is_elevated,
    require_account_admin,
    require_role,
)
from .agent_api import router as agent_api_router
from .request_security import (
    authentication_required,
    bootstrap_token_matches,
    bootstrap_token_required,
    secure_cookies_enabled,
)
from .service import (
    AUTH_COOKIE_NAME,
    auth_service,
    is_client_form_username,
)


router = APIRouter(prefix="/api/auth")
_client_ssh_authenticator: Callable[[str, str, str], tuple[bool, str, str | None]] | None = None
_client_ssh_probe_cache = TTLCache[str, bool](ttl_seconds=30, max_entries=256)

# 客户端 SSH 不可达（服务未安装/未启动/网络不通）的特征，区别于密码错误；
# 命中时登录层附带 SSHD 安装指南，提示先在客户端开启 SSH。
_SSH_UNAVAILABLE_MARKERS = (
    'connection refused',
    'no route to host',
    'network is unreachable',
    'timed out',
    'timeout',
    '连接被拒绝',
    '连接超时',
    '网络不可达',
    '无法访问',
)


def _client_ssh_unavailable(error: str | None) -> bool:
    text = str(error or '').lower()
    return any(marker in text for marker in _SSH_UNAVAILABLE_MARKERS)


# 客户端 SSH 主机密钥与信任记录不一致（客户端重装过系统/更换 SSH 服务端）。
# 这不是密码错误，也不同于「服务不可达」——不能用 SSHD 安装指南解决，需要
# 管理员核对指纹后更新 Controller 的 known_hosts。单独归类，避免被通用
# 「用户名或密码错误」掩盖。
_SSH_HOST_KEY_MARKERS = (
    '主机密钥',
    'known_hosts',
    'host key',
)


def _client_ssh_host_key_changed(error: str | None) -> bool:
    text = str(error or '').lower()
    return any(marker in text for marker in _SSH_HOST_KEY_MARKERS)


def configure_client_ssh_authenticator(
    authenticator: Callable[[str, str, str], tuple[bool, str, str | None]],
) -> None:
    """Inject host SSH verification without coupling auth to the users feature."""
    global _client_ssh_authenticator
    _client_ssh_authenticator = authenticator


def _set_session_cookie(response: JSONResponse, token: str) -> None:
    response.set_cookie(
        AUTH_COOKIE_NAME,
        token,
        # Keep this as a browser-session cookie. The server still enforces
        # the absolute/idle session limits in SQLite, while closing the
        # browser discards the cookie and requires authentication again.
        httponly=True,
        samesite="lax",
        secure=secure_cookies_enabled(),
        path="/",
    )


def _request_source_ip(request: Request) -> str:
    return get_client_ip(request)


def _configured_client_login(source_ip: str) -> str:
    """Return the only client login identity allowed by the switch UI."""
    try:
        # Client identity is persisted in the runtime preference store by
        # /api/users/set-username, not necessarily in the merged app config.
        client_hosts = config_manager.get_runtime_config().get("client_hosts") or {}
        username = str(client_hosts.get(source_ip) or "").strip()
    except Exception:
        return ""
    return f"{username}@{source_ip}" if username and source_ip else ""


def _default_admin_username() -> str:
    """Return the sole enabled admin for the account-switcher, if unambiguous."""
    admins = [
        str(item.get("username") or "")
        for item in auth_service.list_users()
        if item.get("role") == "admin" and not item.get("disabled")
    ]
    return admins[0] if len(admins) == 1 else ""


def _rate_limit_response(retry_after: int) -> JSONResponse:
    response = ApiError.rate_limited('登录尝试过于频繁，请稍后重试').to_response()
    response.headers["Retry-After"] = str(max(1, retry_after))
    return response


def _authenticate_client_ssh_user(
    username: str,
    password: str,
    expected_client_ip: str,
) -> tuple[CurrentUser | None, str | None]:
    """Authenticate a client with a host-scoped SSH password.

    Client accounts are separate from platform administrators and must use the
    explicit ``SSH_USER@CLIENT_IP`` form. The supplied password is verified by
    an actual SSH ``whoami`` call when no encrypted credential is stored yet.

    ``client_host`` must equal the HTTP request's source IP. Without this the
    public login endpoint could drive the Controller into SSH-probing arbitrary
    internal addresses (unauthenticated network reconnaissance surface).

    Returns the authenticated user plus the authenticator error message (when
    the SSH attempt itself failed), so callers can tell "host unreachable"
    apart from "wrong password".
    """
    login_name = str(username or "").strip()
    if "@" not in login_name:
        return None, None
    client_user, client_host = login_name.rsplit("@", 1)
    if not client_user or not client_host:
        return None, None
    if not str(password or ""):
        # 客户端形态的密码是宿主机 SSH 凭据，绝不能为空。真实接线的
        # detect_username 在空密码时会落入「已存 IP->用户名映射」回退，
        # 该回退不做任何凭据校验（仅供 /api/users/detect 探测使用），
        # 决不能让它替代 SSH 验证成为登录凭据。
        return None, None
    try:
        client_ip = ipaddress.ip_address(client_host)
    except ValueError:
        return None, None
    try:
        source_ip = ipaddress.ip_address(str(expected_client_ip or "").strip())
    except ValueError:
        return None, None
    if client_ip != source_ip:
        return None, "客户端IP与请求来源不一致，用户名需使用本机IP"

    canonical_username = f"{client_user}@{client_host}"
    expected = config_manager.find_device_host_password(canonical_username)
    if not expected:
        # The first login may be the moment the host password is supplied. Use
        # it for a real SSH whoami check; never accept an unverified password.
        if _client_ssh_authenticator is None:
            return None, None
        success, detected_user, ssh_error = _client_ssh_authenticator(
            client_host,
            client_user,
            str(password or ""),
        )
        if not success or not detected_user:
            return None, ssh_error
        canonical_username = f"{detected_user}@{client_host}"
    elif not secrets_equal(str(expected), str(password or "")):
        return None, None

    username = canonical_username
    existing = auth_service.get_enabled_user(username)
    if existing and existing.role != "user":
        return None, None
    if not existing and auth_service.user_exists(username):
        # A disabled client account must be re-enabled by an administrator;
        # a valid SSH password must not bypass that control.
        return None, None
    return existing or auth_service.create_client_user(username), None


@router.get("/status")
def auth_status(request: Request):
    user = get_authenticated_user(request)
    elevated = is_elevated(request)
    grant = getattr(request.state, "elevation_grant", None) if elevated else None
    elevated_until = grant["elevated_until"] if grant else None
    # principal_type / credential_mode：让
    # gms_rt_auth_status 一次就能看出「现在是 agent token 还是人工会话」，
    # token 文件轮换后不必再对比 CLI/MCP 两端输出猜不一致。
    # auth_required 保持「部署是否全局强制认证」语义（Web UI 依赖），
    # 与 authenticated 并非互斥。
    if getattr(request.state, "auth_method", None) == "agent_token":
        principal_type = "agent_service"
        credential_mode = "agent_token"
    elif user is not None:
        principal_type = "user"
        credential_mode = "session_cookie"
    else:
        principal_type = ""
        credential_mode = "none"
    return JSONResponse(
        headers={"Cache-Control": "private, no-store"},
        content={
            "authenticated": user is not None,
            "auth_required": authentication_required(),
            # needs_authentication：无歧义的派生
            # 语义——「这次请求还要不要再出示凭据」。auth_required 只描述
            # 部署策略（Web UI 依赖），与 authenticated 并非互斥，agent
            # 一律读 needs_authentication。
            "needs_authentication": bool(authentication_required()) and user is None,
            "setup_required": auth_service.setup_required(),
            "bootstrap_token_required": bootstrap_token_required(),
            "principal_type": principal_type,
            "credential_mode": credential_mode,
            "user": user.as_dict() if user else None,
            "elevated": elevated,
            "elevated_until": elevated_until,
            "default_admin_username": (
                _default_admin_username()
                if user is not None and principal_type == "user" else ""
            ),
        }
    )


@router.post("/elevation/reset")
async def auth_elevation_reset(request: Request):
    """Clear an active elevation / Sudo Mode grant from the current browser session."""
    user = get_authenticated_user(request)
    if not user:
        return error_response("请先登录", status_code=401)
    if getattr(request.state, "auth_method", None) != "session":
        return error_response("仅人类登录会话可重置提权", status_code=403)
    token = request.cookies.get(AUTH_COOKIE_NAME)
    auth_service.clear_elevation(token)
    request.state.is_elevated = False
    request.state.elevation_grant = None
    return success_response(message=None, elevated=is_elevated(request), elevated_until=None)


@router.post("/elevate")
async def auth_elevate(request: Request, req: dict):
    """Grant temporary administrator authority or refresh admin Sudo Mode with token rotation."""

    current_user = get_authenticated_user(request)
    if getattr(request.state, "auth_method", None) != "session":
        return error_response("仅人类登录会话可申请提权", status_code=403)
    anonymous_step_up = (
        current_user is None and not authentication_required()
        and not getattr(request.state, "credentials_rejected", False)
    )
    if current_user is None and not anonymous_step_up:
        return error_response("请先登录", status_code=401)
    username = str(req.get("username", "")).strip()

    source_ip = _request_source_ip(request)
    retry_after = auth_service.auth_retry_after("elevate", username, source_ip)
    if retry_after:
        return _rate_limit_response(retry_after)

    admin = auth_service.authenticate(
        username,
        str(req.get("password", "")),
    )
    if not admin or admin.role != "admin":
        retry_after = auth_service.record_auth_failure(
            "elevate",
            username,
            source_ip,
        )
        if retry_after:
            return _rate_limit_response(retry_after)
        return error_response("管理员凭证无效", status_code=403)
    auth_service.clear_auth_failures("elevate", username, source_ip)

    token = request.cookies.get(AUTH_COOKIE_NAME)
    if anonymous_step_up:
        token = auth_service.create_session(admin.id, initial_elevation_admin_id=admin.id)
    else:
        if not token:
            return error_response("当前会话无效，请重新登录", status_code=401)
        rotated = auth_service.elevate_and_rotate_session(token, admin)
        if not rotated:
            return error_response("无法提权当前会话", status_code=400)
        token = rotated

    elevated_until = auth_service.get_elevated_until(token)
    response = JSONResponse(
        content={
            "success": True,
            "elevated": True,
            "elevated_until": elevated_until,
            "admin_verified": True,
            "user": current_user.as_dict() if current_user else admin.as_dict(),
            "client_id": current_user.id if current_user else admin.id,
        }
    )
    _set_session_cookie(response, token)
    return response


@router.post("/setup")
async def auth_setup(request: Request, req: dict):
    # 初始化窗口抢占防护：设置了 GMS_BOOTSTRAP_TOKEN 的部署（生产强制）
    # 必须携带匹配的 X-GMS-Bootstrap-Token 才能创建首个管理员。
    if not bootstrap_token_matches(request):
        return error_response(
            "初始化令牌无效，请携带正确的 X-GMS-Bootstrap-Token",
            status_code=403,
        )
    try:
        user = auth_service.create_initial_admin(
            str(req.get("username", "")),
            str(req.get("password", "")),
            str(req.get("display_name", "")),
        )
        token = auth_service.create_session(
            user.id,
            initial_elevation_admin_id=user.id if user.role == "admin" else None,
        )
    except ValueError as exc:
        return error_response(str(exc), status_code=400)

    elevated_until = auth_service.get_elevated_until(token) if user.role == "admin" else None
    response = JSONResponse(
        content={
            "success": True,
            "authenticated": True,
            "setup_required": False,
            "user": user.as_dict(),
            "client_id": user.id,
            "elevated": user.role == "admin",
            "elevated_until": elevated_until,
        }
    )
    _set_session_cookie(response, token)
    return response


@router.post("/login")
async def auth_login(request: Request, req: dict):
    username = str(req.get("username", "")).strip()
    source_ip = _request_source_ip(request)
    switch_target = str(req.get("account_switch_target") or "").strip()
    if switch_target not in ("", "admin", "client"):
        return error_response("无效的账号切换目标", status_code=400)
    retry_after = auth_service.auth_retry_after("login", username, source_ip)
    if retry_after:
        return _rate_limit_response(retry_after)

    password = str(req.get("password", ""))
    # 凭据语义边界：client 形态账号（SSH用户@客户端IP）的密码是宿主机
    # SSH 凭据，只能经 SSH credential verifier 校验——本地 PBKDF2 表
    # 绝不能替它做认证（否则库里任何可本地校验的密码都会绕过 SSH 验证）。
    # service.authenticate 入口同样拒绝 client 形态，两层互为防漂移。
    client_ssh_error = None
    if switch_target == "client" or is_client_form_username(username):
        if switch_target == "client":
            # 账号选择器的 client 选项只服务当前这台客户端机的身份。
            expected_client_login = _configured_client_login(source_ip)
            is_source_bound_login = (
                "@" in username and username.rsplit("@", 1)[1] == source_ip
            )
            if (expected_client_login and not secrets_equal(
                username, expected_client_login,
            )) or (not expected_client_login and not is_source_bound_login):
                retry_after = auth_service.record_auth_failure(
                    "login", username, source_ip,
                )
                if retry_after:
                    return _rate_limit_response(retry_after)
                return error_response("当前客户端账号不匹配", status_code=403)
        from fastapi.concurrency import run_in_threadpool

        user, client_ssh_error = await run_in_threadpool(
            _authenticate_client_ssh_user,
            username,
            password,
            source_ip,
        )
    else:
        user = auth_service.authenticate(username, password)
        if switch_target == "admin":
            # The account-picker's admin option must not become a back door to
            # another ordinary account, even if its credentials are known.
            if user is None or user.role != "admin":
                retry_after = auth_service.record_auth_failure(
                    "login", username, source_ip,
                )
                if retry_after:
                    return _rate_limit_response(retry_after)
                return error_response("用户名或密码错误", status_code=401)
    if not user:
        if not is_client_form_username(username):
            try:
                ipaddress.ip_address(username)
            except ValueError:
                pass
            else:
                retry_after = auth_service.record_auth_failure(
                    "login",
                    username,
                    source_ip,
                )
                if retry_after:
                    return _rate_limit_response(retry_after)
                return error_response(
                    "客户端账号格式错误，请使用 SSH用户名@客户端IP，例如 gms@192.0.2.10",
                    status_code=401,
                )
    if not user:
        retry_after = auth_service.record_auth_failure(
            "login",
            username,
            source_ip,
        )
        if retry_after:
            return _rate_limit_response(retry_after)
        if client_ssh_error and _client_ssh_host_key_changed(client_ssh_error):
            # 主机密钥不匹配必须原样透出：它不是密码错误，重试密码没有意义，
            # 通用文案会让用户和管理员都误判方向。
            return error_response(
                client_ssh_error,
                status_code=401,
                error_code="client_host_key_changed",
            )
        if client_ssh_error and _client_ssh_unavailable(client_ssh_error):
            # 客户端 SSH 服务不可达（多为未安装 SSHD）：给出原因和安装指南，
            # 否则用户会被全屏登录层困住且只看到误导性的“用户名或密码错误”。
            return error_response(
                client_ssh_error,
                status_code=401,
                error_code="client_ssh_unavailable",
                install_guide=SSHD_INSTALL_GUIDE,
            )
        return error_response("用户名或密码错误", status_code=401)
    auth_service.clear_auth_failures("login", username, source_ip)

    token = auth_service.create_session(
        user.id,
        replace_token=request.cookies.get(AUTH_COOKIE_NAME),
        initial_elevation_admin_id=user.id if user.role == "admin" else None,
    )
    elevated_until = auth_service.get_elevated_until(token) if user.role == "admin" else None
    response = JSONResponse(
        content={
            "success": True,
            "authenticated": True,
            "setup_required": False,
            "user": user.as_dict(),
            "client_id": user.id,
            "elevated": user.role == "admin",
            "elevated_until": elevated_until,
        }
    )
    _set_session_cookie(response, token)
    return response


@router.get("/client-ssh-status")
async def auth_client_ssh_status(request: Request):
    """登录层主动探测客户端 SSH 端口。

    客户端账号登录依赖回连本机的 SSH 服务验证身份；端口不通时提前提示
    安装 SSHD，而不是等用户输入账号密码后才在失败信息里得知。
    仅探测请求来源 IP 自身（端口 22），不提供任意主机探测能力。
    """
    import socket

    from fastapi.concurrency import run_in_threadpool

    client_ip = _request_source_ip(request)

    cached = _client_ssh_probe_cache.get(client_ip)

    def probe() -> bool:
        try:
            with socket.create_connection((client_ip, 22), timeout=2.0):
                return True
        except OSError:
            return False

    if cached is None:
        reachable = await run_in_threadpool(probe)
        _client_ssh_probe_cache.set(client_ip, reachable)
    else:
        reachable = cached
    content = {
        "success": True,
        "client_ip": client_ip,
        "ssh_reachable": reachable,
    }
    if not reachable:
        content["hint"] = (
            f"未检测到本机（{client_ip}）的 SSH 服务（端口 22）。"
            "登录需要通过 SSH 验证本机身份，请先安装并启动 OpenSSH Server（SSHD）。"
        )
        content["install_guide"] = SSHD_INSTALL_GUIDE
    return JSONResponse(content=content)


@router.post("/logout")
async def auth_logout(request: Request):
    token = request.cookies.get(AUTH_COOKIE_NAME)
    if token:
        auth_service.revoke_session(token)
    response = success_response(message=None)
    response.delete_cookie(
        AUTH_COOKIE_NAME,
        path="/",
        httponly=True,
        secure=secure_cookies_enabled(),
        samesite="lax",
    )
    return response


@router.get("/roles")
async def auth_roles(
    _admin: CurrentUser = Depends(require_role("admin")),
):
    return {
        "success": True,
        "roles": {
            role: sorted(permissions)
            for role, permissions in ROLE_PERMISSIONS.items()
        },
    }


@router.get("/users")
async def auth_users(
    _admin: CurrentUser = Depends(require_role("admin")),
):
    users = auth_service.list_users()
    for user in users:
        user["permissions"] = sorted(
            ROLE_PERMISSIONS.get(str(user.get("role") or ""), frozenset())
        )
    return {"success": True, "users": users}


@router.post("/users")
async def auth_create_user(
    req: dict,
    _admin: CurrentUser = Depends(require_account_admin),
):
    try:
        user = auth_service.create_user(
            str(req.get("username") or ""),
            str(req.get("password") or ""),
            role=str(req.get("role") or "user"),
            display_name=str(req.get("display_name") or ""),
        )
    except ValueError as exc:
        return error_response(str(exc), status_code=400)
    return {"success": True, "user": user.as_dict()}


@router.patch("/users/{user_id}")
async def auth_update_user(
    user_id: str,
    req: dict,
    _admin: CurrentUser = Depends(require_account_admin),
):
    if "disabled" in req and not isinstance(req["disabled"], bool):
        return error_response("disabled 必须是布尔值", status_code=400)
    try:
        user = auth_service.update_user(
            user_id,
            role=(str(req["role"]) if "role" in req else None),
            display_name=(
                str(req["display_name"])
                if "display_name" in req
                else None
            ),
            disabled=req.get("disabled"),
        )
    except ValueError as exc:
        return error_response(str(exc), status_code=400)
    return {"success": True, "user": user.as_dict()}


@router.post("/users/{user_id}/reset-password")
async def auth_reset_user_password(
    user_id: str,
    req: dict,
    _admin: CurrentUser = Depends(require_account_admin),
):
    try:
        auth_service.set_user_password(user_id, str(req.get("password") or ""))
    except ValueError as exc:
        return error_response(str(exc), status_code=400)
    return {"success": True, "sessions_revoked": True}


@router.post("/users/{user_id}/revoke-sessions")
async def auth_revoke_user_sessions(
    user_id: str,
    _admin: CurrentUser = Depends(require_account_admin),
):
    revoked = auth_service.revoke_user_sessions(user_id)
    return {"success": True, "revoked_sessions": revoked}


router.include_router(agent_api_router)
