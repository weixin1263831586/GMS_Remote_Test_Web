"""客户端识别辅助函数 - IP解析、来源判断、Tailscale、远程命令"""

import ipaddress
import logging
from dataclasses import replace
from typing import Any

from features.auth import (
    AUTH_COOKIE_NAME,
    IdentityContext,
    auth_service,
    authentication_required,
    get_authenticated_user,
    get_identity_context,
    require_identity_context,
)
from foundation.net.networking import get_client_ip, parse_host_address
from foundation.security.redaction import is_sensitive_field

from . import runtime


logger = logging.getLogger(__name__)


def request_identity_context(request, *, include_host: bool = False) -> IdentityContext:
    """Resolve account identity centrally, with optional independent SSH host metadata."""
    identity = require_identity_context(
        request, development_resolver=get_client_display_id_from_request,
    )
    if include_host:
        identity = replace(identity, host_id=get_client_display_id_from_request(request) or None)
    return identity


def get_client_id_from_request(request) -> str:
    """Runtime actor identity (not the account's private storage key)."""
    return request_identity_context(request).actor_id


def owner_id_from_request(request) -> str:
    """Private resource owner identity; service actors inherit their enrolled account."""
    return request_identity_context(request).owner_id


def audit_request_identity(request) -> dict[str, Any]:
    """Audit the actor, owner, source host and authorizer as independent fields."""
    ip = get_client_ip(request)
    identity = get_identity_context(request)
    if identity is None:
        # Never synthesize a logged-in account from a rejected credential/IP.
        actor = ""
        if not authentication_required() and not getattr(request.state, "credentials_rejected", False):
            actor = get_client_display_id_from_request(request)
        return {
            "client_id": actor, "actor_id": actor, "owner_id": actor,
            "user_id": None, "username": "unknown", "client_ip": ip,
            "host_id": None, "authority_type": "development" if actor else "anonymous",
            "elevated_by_user_id": None,
        }
    principal = identity.principal
    grant = None
    authority = identity.auth_method
    if identity.auth_method == "session":
        if principal and principal.role == "admin":
            authority = "administrator"
        else:
            grant = auth_service.get_elevation_grant(request.cookies.get(AUTH_COOKIE_NAME))
            authority = "temporary_admin" if grant else "user"
    return {
        "client_id": identity.actor_id,
        "actor_id": identity.actor_id,
        "owner_id": identity.owner_id,
        "user_id": identity.user_id,
        "username": principal.username if principal else "unknown",
        "client_ip": ip,
        "host_id": get_client_display_id_from_request(request) or None,
        "authority_type": authority,
        "elevated_by_user_id": grant["elevated_by_user_id"] if grant else None,
    }


def get_client_username_from_request(request, fallback: str | None = None) -> str:
    """Return the client machine username for display/SSH routing."""
    client_ip = get_client_ip(request)
    try:
        config = runtime.config_manager.load_config()
        client_hosts = config.get('client_hosts') or {}
        username = str(client_hosts.get(client_ip) or '').strip()
        if username and username != 'unknown':
            return username
    except Exception as exc:
        # Host lookup failure must not silently turn a platform account
        # into an SSH username.
        logger.debug(
            "client_hosts lookup failed for %s; trying source-bound host identity",
            client_ip,
            exc_info=exc,
        )

    # A platform account (e.g. gms) is not an SSH username. Only a
    # source-bound client account can supply a missing machine identity.
    user = get_authenticated_user(request)
    username = str(getattr(user, 'username', '') or '').strip()
    if username.endswith(f'@{client_ip}'):
        return username.rsplit('@', 1)[0]
    return str(fallback or '').strip() or 'unknown'


def normalize_client_display_id(value: str) -> str:
    """Collapse a repeated host suffix in a persisted username@ip identity."""
    normalized = str(value or '').strip()
    while '@' in normalized:
        prefix, separator, host = normalized.rpartition('@')
        if not separator or not host or not prefix.endswith(f'@{host}'):
            break
        normalized = prefix
    return normalized


def format_client_display_id(username: str, client_ip: str) -> str:
    """Build username@ip without appending the same host more than once."""
    normalized_username = normalize_client_display_id(username)
    normalized_ip = str(client_ip or '').strip()
    if not normalized_username or normalized_username == 'unknown':
        return normalized_ip
    if not normalized_ip or normalized_ip == 'unknown':
        return normalized_username
    if normalized_username.endswith(f'@{normalized_ip}'):
        return normalized_username
    return f"{normalized_username}@{normalized_ip}"


def get_client_display_id_from_request(request) -> str:
    """Return username@ip for UI and tools that require a reachable client host."""
    client_ip = get_client_ip(request)
    username = get_client_username_from_request(request)
    return format_client_display_id(username, client_ip)


def resolve_client_display_id(
    client_id: str,
    stored_display_id: str = "",
) -> str:
    """Resolve an internal account id to the user-management display identity."""
    identity = str(client_id or "").strip()
    stored = normalize_client_display_id(stored_display_id)
    account_username = ""
    try:
        from features.auth import auth_service

        account = next(
            (
                item for item in auth_service.list_users()
                if str(item.get("id") or "") == identity
            ),
            None,
        )
        if account:
            account_username = normalize_client_display_id(str(
                account.get("username") or account.get("display_name") or ""
            ).strip())
    except Exception as exc:
        # auth_service.list_users 失败时退回 stored/identity 身份。身份解析
        # 已被 owner / SSH / USB/IP 路由高度依赖，fallback 到错误 identity
        # 表现为找不到 Windows Client / SSH 用户名异常，必须可观测。
        logger.debug(
            "account lookup failed while resolving client display id %r",
            identity,
            exc_info=exc,
        )
    account_base_username = (
        parse_client_id(account_username)[0] if account_username else ""
    )

    try:
        with runtime.global_state.user_states_lock:
            states = list(runtime.global_state.user_states.items())
        for state_id, state in states:
            state_display = normalize_client_display_id(
                state.get("display_client_id") or ""
            )
            state_username = normalize_client_display_id(
                state.get("client_username") or ""
            )
            state_ip = str(state.get("client_ip") or "").strip()
            # A display name or matching SSH username must never select
            # another account's runtime state.
            matches = str(state_id) == identity
            if not matches:
                continue
            if state_display:
                return state_display
            if state_username and state_ip:
                return format_client_display_id(state_username, state_ip)
    except Exception as exc:
        # 会话状态读取失败时退回配置/stored 解析；与上同理，静默 fallback
        # 会把身份问题伪装成下游 SSH/USB/IP 路由问题。
        logger.debug(
            "user_states scan failed while resolving client display id %r",
            identity,
            exc_info=exc,
        )

    if account_username and '@' in account_username:
        # A source-bound account already specifies its host exactly.
        return account_username

    if account_username and not authentication_required():
        try:
            config = runtime.config_manager.load_config()
            matching_ips = [
                str(ip)
                for ip, username in (config.get("client_hosts") or {}).items()
                if str(username or "").strip() == account_base_username
            ]
            if len(matching_ips) == 1:
                return format_client_display_id(
                    account_base_username,
                    matching_ips[0],
                )
        except Exception as exc:
            # config 匹配 IP 失败时退回 stored 展示身份；同上，可观测。
            logger.debug(
                "client_hosts reverse lookup failed for %r",
                account_base_username,
                exc_info=exc,
            )

    if stored and stored != identity:
        return stored
    return account_username or stored or identity or "unknown"


def parse_client_id(client_id: str) -> tuple[str, str]:
    """解析 username@ip 格式，用户名里含 @ 时也能保留。"""
    if not client_id or '@' not in client_id:
        return client_id or 'unknown', 'unknown'
    username, client_ip = client_id.rsplit('@', 1)
    return username or 'unknown', client_ip or 'unknown'


def get_client_source(ip: str) -> dict[str, str]:
    """按客户端 IP 判断来源类型。"""
    try:
        ip_obj = ipaddress.ip_address(ip)
        if ip_obj.is_private:
            return {'source': 'internal', 'source_label': '内网'}
        return {'source': 'public', 'source_label': '公网'}
    except (ValueError, TypeError):
        return {'source': 'unknown', 'source_label': '未知'}


def _is_tailscale_host(value: str) -> bool:
    host = (value or '').strip().lower()
    if '://' in host:
        host = host.split('://', 1)[1]
    host = host.split('/', 1)[0].split(',', 1)[0].strip()
    if host.startswith('[') and ']' in host:
        host = host[1:host.index(']')]
    else:
        host = host.split(':', 1)[0]
    return host == 'tailscale.com' or host.endswith('.tailscale.com')


def is_public_origin_request(request) -> bool:
    """Return True when the browser is accessing through a Tailscale network."""
    if not request:
        return False
    hosts = [
        (request.headers.get('host') or '').lower(),
        (request.headers.get('x-forwarded-host') or '').lower(),
    ]
    for part in hosts:
        if part and part.split(':')[0].startswith('100.'):
            return True
    if any(_is_tailscale_host(h) for h in hosts):
        return True
    origin = (request.headers.get('origin') or '').lower()
    return _is_tailscale_host(origin)


def resolve_tailscale_device_host(request, client_id: str) -> tuple[str | None, str | None]:
    """Return (device_host, usbip_attach_host) for Tailscale-origin requests."""
    if not is_public_origin_request(request):
        return None, None
    # Tailscale SSH targets are host identities, never platform login names.
    username = get_client_username_from_request(request)
    client_ip = get_client_ip(request)
    if not client_ip or client_ip == 'unknown':
        return None, None
    device_host = f"{username}@{client_ip}" if username and username != 'unknown' else client_ip
    return device_host, client_ip


async def run_windows_command_via_ssh(device_host: str, command: str, timeout: int = 30) -> dict:
    """Execute a command on a Windows client via direct SSH over Tailscale."""
    config = runtime.config_manager.load_config()
    password = runtime.config_manager.find_device_host_password(device_host, config) or config.get('device_pswd', '')
    if not password:
        return {'returncode': -1, 'stdout': '', 'stderr': f'No SSH credentials for {device_host}'}
    username, hostname = parse_host_address(device_host)
    if not username or not hostname:
        return {'returncode': -1, 'stdout': '', 'stderr': f'Invalid device_host: {device_host}'}
    try:
        result = await runtime.ssh_async_manager.execute_command_simple(
            hostname, username, password, command, timeout=timeout
        )
        return {'returncode': result.code, 'stdout': result.stdout, 'stderr': result.stderr}
    except Exception as e:
        return {'returncode': -1, 'stdout': '', 'stderr': str(e)}


async def probe_windows_usbipd(device_host: str) -> dict[str, Any]:
    """Check if usbipd is installed on the Windows client via SSH."""
    result = await run_windows_command_via_ssh(device_host, 'usbipd --version', timeout=15)
    output = (result.get('stdout') or '').strip() or (result.get('stderr') or '').strip()
    return {
        'installed': result.get('returncode', -1) == 0 and bool(output),
        'version': output,
        'raw': result,
    }


def is_manual_username_fallback_error(error: str | None) -> bool:
    """判断用户名识别失败是否属于可手动保存的网络不可达场景。"""
    if not error:
        return True
    error_lower = error.lower()
    return any(keyword in error_lower for keyword in (
        'network is unreachable',
        'no route to host',
        'connection refused',
        'timed out',
        'timeout',
        '连接超时',
        '连接被拒绝',
        '网络不可达',
        '无法访问',
    ))


def _mask_value(value: str) -> str:
    return value[:4] + '*' * (len(value) - 4) if len(value) > 4 else '****'


def hide_sensitive_info(config: dict) -> dict:
    """隐藏配置中的敏感信息。"""
    if not isinstance(config, dict):
        return config
    safe = {}
    for key, value in config.items():
        if is_sensitive_field(str(key)) and isinstance(value, str) and value:
            safe[key] = _mask_value(value)
        elif isinstance(value, dict):
            safe[key] = hide_sensitive_info(value)
        elif isinstance(value, list):
            safe[key] = [hide_sensitive_info(item) if isinstance(item, dict) else item for item in value]
        else:
            safe[key] = value
    return safe
