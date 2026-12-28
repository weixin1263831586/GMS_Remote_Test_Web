"""Configuration and Tailscale routes - config CRUD, sidebar order, Tailscale status."""

import asyncio
import ipaddress
import json
import re
import subprocess
import threading
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Depends, Request
from fastapi.responses import JSONResponse

from features.auth import (
    CurrentUser,
    require_authenticated_user_when_auth_required,
    require_elevated_admin,
    require_elevated_admin_when_auth_required,
    require_human_principal_when_auth_required,
)
from foundation.config import runtime_env
from foundation.config.private import atomic_write_json
from foundation.config.runtime_env import env_get
from foundation.net.gms_assistant_url import normalize_assistant_url
from foundation.proc.processes import run_checked_command
from foundation.web.error_model import ApiError
from foundation.web.errors import handle_api_errors
from foundation.web.responses import success_response
from foundation.web.static_routes import apply_static_routes

from . import runtime
from .clients import (
    get_client_display_id_from_request,
    get_client_id_from_request,
    hide_sensitive_info,
    owner_id_from_request,
)
from .storage_paths import owner_preferences_dir


config_manager = runtime.config_manager
_SSH_DEVICE_HOST_RE = re.compile(r"^[^@\s<>\"'`]+@[^@\s<>\"'`]+$")


def get_effective_local_server(request: Request) -> str:
    """Resolve a client or deployment host for callback configuration."""
    display_id = get_client_display_id_from_request(request)
    if "@" in display_id:
        return display_id
    runtime_local_server = str(
        config_manager.get_runtime_config().get("local_server") or ""
    ).strip()
    if "@" in runtime_local_server:
        return runtime_local_server
    return display_id if display_id != "unknown" else ""


router = APIRouter()


SIDEBAR_PAGES = {
    'test',
    'desktop',
    'terminal',
    'users',
    'devices',
    'reports',
    'report-analysis',
    'apk-analysis',
    'test-suites',
    'api-docs',
    'architecture',
    'websites',
    'tools',
    'security-audit',
    'gms-assistant',
    'automation',
    'cluster',
    'devices-console',
    'redmine-agent',
    'gerrit-dashboard',
    'notes',
    'agent',
}


# ==================== Tailscale helpers ====================

def _get_tailscale_ip() -> str:
    """Read the daemon state and return one assigned IPv4 address."""
    try:
        result = run_checked_command(['tailscale', 'status', '--json', '--peers=false'], timeout=3)
    except FileNotFoundError as exc:
        raise ApiError.dependency_unavailable('请先在 Controller 上安装 Tailscale') from exc
    except subprocess.TimeoutExpired as exc:
        raise ApiError.dependency_timeout('查询 Tailscale 状态超时，请稍后重试') from exc
    except OSError as exc:
        raise ApiError.dependency_unavailable('无法执行 Tailscale 状态查询，请检查 Controller 上的安装') from exc

    if result.code != 0:
        raise ApiError.dependency_unavailable(
            '无法读取 Tailscale 状态，请检查 Controller 上的 tailscaled 服务',
            next_actions=[{'action': '在 Controller 上查看 tailscaled 服务', 'command': 'systemctl status tailscaled'}],
        )
    try:
        status = json.loads(result.stdout)
    except json.JSONDecodeError:
        raise ApiError.dependency_unavailable('Tailscale 返回了无效的状态，请检查 Controller 上的服务') from None
    if not isinstance(status, dict):
        raise ApiError.dependency_unavailable('Tailscale 返回了无效的状态，请检查 Controller 上的服务')

    state = status.get('BackendState')
    if state == 'Running':
        addresses = status.get('TailscaleIPs')
        for address in addresses if isinstance(addresses, list) else ():
            if isinstance(address, str):
                try:
                    return str(ipaddress.IPv4Address(address))
                except ipaddress.AddressValueError:
                    continue
        raise ApiError.dependency_unavailable('Tailscale 已连接，暂未分配 IPv4 地址')
    if state == 'NeedsLogin':
        raise ApiError.dependency_unavailable(
            '请在 Controller 终端执行 sudo tailscale up 并完成账号授权',
            next_actions=[{'action': '在 Controller 上登录 Tailscale', 'command': 'sudo tailscale up'}],
        )
    if state == 'NeedsMachineAuth':
        raise ApiError.dependency_unavailable(
            '请由 Tailnet 管理员批准 Controller 设备接入',
            next_actions=[{'action': '在 Tailnet 管理界面批准 Controller 设备'}],
        )
    if state == 'Stopped':
        raise ApiError.dependency_unavailable(
            'Tailscale 已停止，请在 Controller 终端执行 sudo tailscale up',
            next_actions=[{'action': '在 Controller 上连接 Tailscale', 'command': 'sudo tailscale up'}],
        )
    raise ApiError.dependency_unavailable('Tailscale 尚未连接，请检查 Controller 上的 tailscaled 服务')


def _is_trusted_proxy_peer(request: Request | None) -> bool:
    """Return True only when the immediate peer is loopback or explicitly trusted."""
    if request is None or request.client is None or not request.client.host:
        return False
    peer_host = str(request.client.host).strip()
    configured = {
        item.strip()
        for item in str(env_get('GMS_TRUSTED_PROXIES', '') or '').split(',')
        if item.strip()
    }
    if peer_host in configured:
        return True
    try:
        return ipaddress.ip_address(peer_host).is_loopback
    except ValueError:
        return False


def _build_tailscale_url(ip: str, request: Request | None = None) -> str:
    """Build Tailscale access URL from IP and GMS port."""
    port = env_get('GMS_PORT', '5001')
    forwarded_proto = (
        request.headers.get('x-forwarded-proto')
        if _is_trusted_proxy_peer(request)
        else None
    )
    scheme = (
        env_get('GMS_TAILSCALE_SCHEME')
        or env_get('GMS_PUBLIC_SCHEME')
        or forwarded_proto
        or (request.url.scheme if request else None)
        or 'http'
    )
    scheme = str(scheme).split(',', 1)[0].strip().lower()
    if scheme not in {'http', 'https'}:
        scheme = 'http'
    return f'{scheme}://{ip}:{port}'


def normalize_sidebar_order(raw_order: Any) -> list[str]:
    """校验并去重侧边栏排序，丢弃不属于当前页面的历史残留名。"""
    if not isinstance(raw_order, list):
        raise ApiError.malformed_request("order 必须是数组")

    order = []
    seen = set()
    for item in raw_order:
        if not isinstance(item, str):
            continue
        page = item.strip()
        # 只保留当前真实存在的页面，过滤掉重构改名前的残留（如 ai-assistant）
        if page and page in SIDEBAR_PAGES and page not in seen:
            order.append(page)
            seen.add(page)

    if not order:
        raise ApiError.malformed_request("order 不能为空")
    return order


def normalize_sidebar_visible_pages(raw_pages: Any) -> list[str]:
    """校验并去重侧边栏可见页面。空数组表示使用默认全量可见。"""
    if not isinstance(raw_pages, list):
        return []

    pages = []
    seen = set()
    for item in raw_pages:
        if not isinstance(item, str):
            continue
        page = item.strip()
        if page in SIDEBAR_PAGES and page not in seen:
            pages.append(page)
            seen.add(page)
    return pages


# ==================== Routes ====================

@router.get("/api/config/external-services")
async def get_external_services_config(
    _user: CurrentUser | None = Depends(
        require_authenticated_user_when_auth_required
    ),
):
    """Return user-editable external service addresses without exposing secrets."""
    config = config_manager.load_config()
    external = config.get("external_services") or {}
    return success_response({
        "gms_assistant_url": str(external.get("gms_assistant_url") or "").strip().rstrip("/"),
    })


@router.post("/api/config/external-services")
async def update_external_services_config(
    req: dict[str, Any],
    _admin: CurrentUser | None = Depends(
        require_elevated_admin_when_auth_required
    ),
):
    """Save the full GMS Assistant entry URL in runtime configuration."""
    try:
        url = normalize_assistant_url(str(req.get("gms_assistant_url") or "").strip())
    except ValueError as exc:
        return ApiError.malformed_request(str(exc)).to_response()
    if runtime_env.assistant_url_override():
        return ApiError.conflict("GMS_ASSISTANT_URL 环境变量已覆盖运行时配置").to_response()
    external = dict(config_manager.load_config().get("external_services") or {})
    external["gms_assistant_url"] = url
    if not config_manager.update_runtime_config({"external_services": external}):
        return ApiError.dependency_unavailable("保存 GMS助手配置失败").to_response()
    return success_response({"gms_assistant_url": url})

@router.get("/api/config/read")
async def get_config(
    request: Request,
    _admin: CurrentUser | None = Depends(require_elevated_admin_when_auth_required),
):
    """获取配置 - 隐藏敏感信息后返回配置对象"""
    return JSONResponse(content=_config_view(request))


def _config_view(request: Request) -> dict:
    # 跟踪用户访问
    client_id = get_client_id_from_request(request)
    runtime.get_or_create_user_state(client_id)

    config = config_manager.load_config()
    # local_server 是客户端回传地址；没有显式动态配置时，按当前请求用户/IP 展示。
    config['local_server'] = get_effective_local_server(request)

    safe_config = hide_sensitive_info(config.copy())
    effective_ubuntu_user = config_manager.get_ubuntu_user(config)
    configured_suites_path = str(config.get("suites_path") or "").strip()
    if configured_suites_path == "~":
        effective_suites_path = f"/home/{effective_ubuntu_user}"
    elif configured_suites_path.startswith("~/"):
        effective_suites_path = f"/home/{effective_ubuntu_user}/{configured_suites_path[2:]}"
    else:
        effective_suites_path = configured_suites_path or f"/home/{effective_ubuntu_user}/GMS-Suite"
    # 编辑值保持原样，操作值使用解析后的运行时默认配置。
    safe_config["effective_ubuntu_user"] = effective_ubuntu_user
    safe_config["effective_suites_path"] = effective_suites_path
    wifi = config.get("wifi") if isinstance(config.get("wifi"), dict) else {}
    if isinstance(safe_config.get("wifi"), dict):
        safe_config["wifi"].pop("encrypted_password", None)
        safe_config["wifi"]["password"] = ""
        safe_config["wifi"]["has_password"] = bool(
            env_get("GMS_WIFI_PASSWORD")
            or wifi.get("encrypted_password")
            or wifi.get("password")
        )
    list_profiles = getattr(config_manager, "list_wifi_profiles", None)
    raw_profiles = list_profiles() if callable(list_profiles) else []
    safe_config["wifi_profiles"] = raw_profiles if isinstance(raw_profiles, list) else []
    return safe_config


@router.get("/api/config/client")
async def get_client_config(
    request: Request,
    _user: CurrentUser | None = Depends(require_authenticated_user_when_auth_required),
):
    """Return shell defaults without deployment topology or stored passwords."""
    config = _config_view(request)
    public = {key: config.get(key, "") for key in (
        "effective_ubuntu_user", "effective_suites_path", "local_server",
    )}
    wifi = config.get("wifi") or {}
    public["wifi"] = {"ssid": wifi.get("ssid", ""), "password": "", "has_password": bool(wifi.get("has_password"))}
    public["wifi_profiles"] = list(config.get("wifi_profiles") or [])
    return JSONResponse(content=public)


@router.get("/api/config/wifi-profiles")
@handle_api_errors
async def list_wifi_profiles_api(
    request: Request,
    include_password: bool = False,
    _user: CurrentUser | None = Depends(require_authenticated_user_when_auth_required),
):
    """Return all configured and historically connected Wi-Fi profiles.

    Passwords are omitted by default; authenticated human sessions may pass
    ``include_password=true`` so the Connect Wi-Fi dialog can prefill the
    saved password field.
    """
    if include_password:
        require_human_principal_when_auth_required(request)
    profiles = config_manager.list_wifi_profiles(include_secrets=bool(include_password))
    default_ssid = next((item["ssid"] for item in profiles if item.get("is_default")), "")
    response = success_response(
        message=None,
        wifi_profiles=profiles,
        default_ssid=default_ssid,
    )
    if include_password:
        response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/api/config/wifi-profiles")
@handle_api_errors
async def upsert_wifi_profile_api(
    req: dict,
    _user: CurrentUser | None = Depends(require_human_principal_when_auth_required),
):
    """Save or update a Wi-Fi profile in encrypted runtime storage."""
    if not isinstance(req, dict):
        return ApiError.bad_request("请求体必须是 JSON 对象").to_response()
    ssid = str(req.get("ssid") or "").strip()
    password = req.get("password")
    if not ssid:
        return ApiError.bad_request("Wi-Fi 名称不能为空").to_response()
    try:
        profile = config_manager.upsert_wifi_profile(
            ssid,
            password=str(password) if password is not None else None,
            mark_used=bool(req.get("mark_used", False)),
            source="saved",
        )
    except ValueError as exc:
        return ApiError.bad_request(str(exc)).to_response()
    return success_response(
        message=f"已保存 Wi-Fi 配置: {ssid}",
        profile=profile,
        wifi_profiles=config_manager.list_wifi_profiles(),
    )


@router.delete("/api/config/wifi-profiles")
@handle_api_errors
async def delete_wifi_profile_api(
    ssid: str = "",
    _user: CurrentUser | None = Depends(require_human_principal_when_auth_required),
):
    """Remove a saved/historical Wi-Fi profile from runtime storage."""
    clean_ssid = str(ssid or "").strip()
    if not clean_ssid:
        return ApiError.bad_request("请指定要删除的 Wi-Fi 名称").to_response()
    deleted = config_manager.delete_wifi_profile(clean_ssid)
    if not deleted:
        return ApiError.not_found(f"未找到可删除的历史 Wi-Fi 配置: {clean_ssid}").to_response()
    return success_response(
        message=f"已移除历史 Wi-Fi 配置: {clean_ssid}",
        ssid=clean_ssid,
        wifi_profiles=config_manager.list_wifi_profiles(),
    )


@router.get("/api/config/opengrok")
async def get_opengrok_config(
    request: Request,
    _user: CurrentUser | None = Depends(
        require_authenticated_user_when_auth_required
    ),
):
    """获取OpenGrok配置 - 供前端源码链接使用"""
    config = config_manager.load_config()
    opengrok_config = config.get('opengrok', {})

    if not opengrok_config or 'base_url' not in opengrok_config:
        return ApiError.not_found('OpenGrok未配置，请在configs/local/config.json中配置opengrok段').to_response()

    return success_response(opengrok_config)


@router.get("/api/tailscale/status")
@handle_api_errors
async def get_tailscale_status(
    request: Request,
    _user: CurrentUser | None = Depends(
        require_authenticated_user_when_auth_required
    ),
):
    """Read the Controller's Tailscale access address."""
    return await _tailscale_status_response(request)


@router.post("/api/tailscale/ensure")
@handle_api_errors
async def ensure_tailscale_url(
    request: Request,
    _admin: CurrentUser = Depends(require_elevated_admin),
):
    """Compatibility endpoint with the same read-only probe and admin requirement."""
    return await _tailscale_status_response(request)


async def _tailscale_status_response(request: Request) -> JSONResponse:
    ip = await asyncio.to_thread(_get_tailscale_ip)
    return success_response(message=None, public_url=_build_tailscale_url(ip, request), connected=True)


@router.post("/api/config/update")
async def update_config(
    req: dict,
    _admin: CurrentUser = Depends(require_elevated_admin),
):
    """更新配置 - 只修改运行时配置，禁止修改config.json"""
    # 运行时配置字段（保存在 configs/config_runtime.json）
    # client_ip 和 client_username 属于运行时状态，不持久化。
    runtime_keys = {'client_hosts', 'local_server'}

    invalid_fields = set(req.keys()) - runtime_keys
    if invalid_fields:
        return ApiError.malformed_request(
            f"不允许修改以下字段: {', '.join(invalid_fields)}. 可修改的字段: {', '.join(runtime_keys)}",
        ).to_response()

    # 只更新允许字段，保留 Gerrit/Redmine/USB-IP 等其他运行时段落。
    runtime_updates = {key: req[key] for key in runtime_keys if key in req}

    if config_manager.update_runtime_config(runtime_updates):
        return success_response()
    else:
        return ApiError.dependency_unavailable("保存配置失败").to_response()


# ==================== Client SSH Credentials ====================

def _public_credentials(credentials: list) -> list:
    """返回凭据列表的脱敏副本（密码替换为 ***，永不回传明文）。"""
    public = []
    for cred in credentials or []:
        if not isinstance(cred, dict):
            continue
        public.append({
            "device_host": str(cred.get("device_host") or "").strip(),
            "username": str(cred.get("username") or "").strip(),
            "host": str(cred.get("host") or cred.get("hostname") or "").strip(),
            "has_password": bool(
                cred.get("encrypted_password") or cred.get("password")
            ),
        })
    return public


def _validate_ssh_device_host(device_host: str) -> bool:
    return bool(_SSH_DEVICE_HOST_RE.fullmatch(device_host or ""))


@router.get("/api/config/client-ssh-credentials")
async def list_client_ssh_credentials(
    _admin: CurrentUser = Depends(require_elevated_admin),
):
    """列出已保存的客户端 SSH 凭据（密码脱敏）。"""
    runtime_cfg = config_manager.get_runtime_config()
    credentials = runtime_cfg.get("client_ssh_credentials") or []
    if not isinstance(credentials, list):
        credentials = []
    return success_response({"credentials": _public_credentials(credentials)})


@router.post("/api/config/client-ssh-credentials")
async def upsert_client_ssh_credential(
    req: dict = Body(default={}),
    _admin: CurrentUser = Depends(require_elevated_admin),
):
    """新增或更新一条客户端 SSH 凭据（按 device_host 增改）。"""
    device_host = str(req.get("device_host") or "").strip()
    password = str(req.get("password") or "")
    if not _validate_ssh_device_host(device_host):
        return ApiError.malformed_request(
            "设备主机格式错误，应为 user@ip，例如 gms@192.168.1.100",
        ).to_response()
    if not password:
        return ApiError.malformed_request("密码不能为空").to_response()

    if config_manager.upsert_device_host_password(device_host, password):
        return success_response(message="凭据已保存")
    return ApiError.dependency_unavailable("保存凭据失败").to_response()


@router.delete("/api/config/client-ssh-credentials")
async def delete_client_ssh_credential(
    req: dict = Body(default={}),
    _admin: CurrentUser = Depends(require_elevated_admin),
):
    """删除一条客户端 SSH 凭据（按 device_host 或 username@host 匹配）。"""
    device_host = str(req.get("device_host") or "").strip()
    if not _validate_ssh_device_host(device_host):
        return ApiError.malformed_request(
            "设备主机格式错误，应为 user@ip，例如 gms@192.168.1.100",
        ).to_response()
    # 删除走 ConfigManager 的单一锁内临界区，避免与并发 upsert 交错丢凭据。
    # （user@host 拆分与匹配都在 ConfigManager 内部完成。）
    if config_manager.delete_client_ssh_credential(device_host):
        return success_response(message="凭据已删除")
    return ApiError.dependency_unavailable("删除凭据失败").to_response()


# ==================== Static Routes ====================

def _load_static_routes_config() -> dict:
    """读取合并后的 static_routes 配置（config.json 默认值 + 运行时覆盖）。"""
    config = config_manager.load_config()
    routes_config = config.get('static_routes')
    routes_config = routes_config if isinstance(routes_config, dict) else {}
    routes = routes_config.get('routes')
    routes = routes if isinstance(routes, list) else []
    return {
        'enabled': bool(routes_config.get('enabled', False)),
        'routes': [entry for entry in routes if isinstance(entry, dict)],
    }


def _public_route(entry: dict) -> dict:
    return {
        'destination': str(entry.get('destination') or '').strip(),
        'gateway': str(entry.get('gateway') or '').strip(),
    }


def _validate_static_routes_payload(routes: Any, enabled: Any) -> tuple[list[dict], bool, str | None]:
    """校验前端提交的路由列表；返回 (规范化列表, enabled, 错误信息)。"""
    if not isinstance(routes, list):
        return [], False, 'routes 必须是数组'
    normalized = []
    seen = set()
    for entry in routes:
        if not isinstance(entry, dict):
            return [], False, '路由条目格式错误'
        route = _public_route(entry)
        try:
            dest_net = ipaddress.ip_network(route['destination'], strict=False)
        except ValueError:
            return [], False, f"无效的目标网段: {route['destination'] or '(空)'}"
        try:
            gw_addr = ipaddress.ip_address(route['gateway'])
        except ValueError:
            return [], False, f"无效的网关地址: {route['gateway'] or '(空)'}"
        if dest_net.version != gw_addr.version:
            return [], False, f"目标网段与网关 IP 版本不一致: {route['destination']} -> {route['gateway']}"
        key = (route['destination'], route['gateway'])
        if key in seen:
            continue
        seen.add(key)
        normalized.append(route)
    return normalized, bool(enabled), None


@router.get("/api/config/static-routes")
async def get_static_routes_config(
    _admin: CurrentUser = Depends(require_elevated_admin),
):
    """读取静态路由配置（系统配置弹框使用）。"""
    config = _load_static_routes_config()
    return success_response(config)


@router.post("/api/config/static-routes")
async def update_static_routes_config(
    req: dict[str, Any],
    _admin: CurrentUser = Depends(require_elevated_admin),
):
    """保存静态路由配置到运行时配置，并立即应用到本机路由表。

    保存即生效：成功添加的路由立即进入内核路由表；单条失败不阻塞
    其他路由，失败详情在返回的 results 中逐条给出。
    """
    enabled = req.get('enabled')
    routes = req.get('routes')
    if enabled is None and routes is None:
        return ApiError.malformed_request("缺少可保存的路由配置").to_response()

    current = _load_static_routes_config()
    next_enabled = bool(enabled) if enabled is not None else current['enabled']
    if routes is None:
        routes = current['routes']
    else:
        routes, next_enabled, error = _validate_static_routes_payload(routes, next_enabled)
        if error:
            return ApiError.malformed_request(error).to_response()

    payload = {'enabled': next_enabled, 'routes': routes}
    if not config_manager.update_runtime_config({'static_routes': payload}):
        return ApiError.dependency_unavailable("保存路由配置失败").to_response()
    config_manager.invalidate_cache()

    applied = await asyncio.to_thread(apply_static_routes, {'static_routes': payload})
    failed = [item for item in applied if item.get('status') == 'failed']
    return success_response({
        'static_routes': payload,
        'applied': applied,
        'success': not failed,
        'error': (
            '部分路由添加失败（需要 root/sudoers 免密权限）: '
            + '; '.join(f"{item['destination']}: {item.get('error')}" for item in failed)
            if failed else ''
        ),
    })


@router.get("/api/sidebar-order")
@handle_api_errors
async def get_sidebar_order(
    request: Request,
    _user: CurrentUser | None = Depends(
        require_authenticated_user_when_auth_required
    ),
):
    """获取侧边栏导航顺序。"""
    owner_id = owner_id_from_request(request)
    preferences = load_navigation_preferences(owner_id)
    order = preferences["order"]
    order = [page for page in order if isinstance(page, str) and page in SIDEBAR_PAGES]
    if order:
        order = normalize_sidebar_order(order)
    visible_pages = normalize_sidebar_visible_pages(preferences["visible_pages"])
    return success_response({'order': order, 'visible_pages': visible_pages})


@router.post("/api/sidebar-order")
@handle_api_errors
async def save_sidebar_order(
    request: Request,
    req: dict = Body(default={}),
    _user: CurrentUser | None = Depends(require_human_principal_when_auth_required),
):
    """保存侧边栏导航顺序和可见页面。"""
    owner_id = owner_id_from_request(request)
    existing = load_navigation_preferences(owner_id)
    order = existing["order"]
    updates = {}

    if 'order' in req:
        order = normalize_sidebar_order(req.get('order'))
        updates['order'] = order

    if 'visible_pages' in req:
        visible_pages = normalize_sidebar_visible_pages(req.get('visible_pages'))
        if not visible_pages:
            raise ApiError.malformed_request("侧边栏至少需要保留一个可见页面")
        updates['visible_pages'] = visible_pages
    if 'order' not in req and 'visible_pages' not in req:
        raise ApiError.malformed_request("缺少可保存的侧边栏配置")
    saved = save_navigation_preferences(owner_id, updates)
    return success_response(saved)


_storage_lock = threading.RLock()


def _preferences_path(owner_id: str) -> Path:
    return owner_preferences_dir(runtime.data_root, owner_id) / 'navigation.json'


def load_navigation_preferences(owner_id: str) -> dict[str, list[str]]:
    path = _preferences_path(owner_id)
    with _storage_lock:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
    if not isinstance(data, dict):
        data = {}
    return {
        "order": data.get("order") if isinstance(data.get("order"), list) else [],
        "visible_pages": (
            data.get("visible_pages")
            if isinstance(data.get("visible_pages"), list)
            else []
        ),
    }


def save_navigation_preferences(
    owner_id: str,
    updates: dict[str, Any],
) -> dict[str, list[str]]:
    path = _preferences_path(owner_id)
    with _storage_lock:
        current = load_navigation_preferences(owner_id)
        for key in ("order", "visible_pages"):
            if key in updates:
                current[key] = list(updates[key])
        try:
            atomic_write_json(path, current)
        except OSError as exc:
            raise ApiError.dependency_unavailable("保存导航偏好失败") from exc
    return current
