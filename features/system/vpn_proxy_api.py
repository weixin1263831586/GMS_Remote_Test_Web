"""Elevated local rk-vpn-proxy control and loopback-only statistics bridge."""
from __future__ import annotations

import ipaddress
import json
import re
import shutil
import socket
import stat
import subprocess
import threading
import time
from pathlib import Path
from typing import Literal
from urllib.error import HTTPError, URLError
from urllib.request import Request

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from features.auth import (
    CurrentUser,
    require_authenticated_user_when_auth_required,
    require_elevated_admin,
)
from foundation.error_model import ApiError
from foundation.errors import handle_api_errors
from foundation.outbound import open_outbound, resolve_outbound_target
from foundation.processes import run_checked_command
from foundation.runtime_env import env_get


router = APIRouter(prefix="/api/tools/vpn-proxy", tags=["vpn-proxy"])
DEPLOYED_CONFIG = Path("/etc/rk-vpn-proxy/config.json")
DISABLED_CLIENTS = Path("/etc/rk-vpn-proxy/disabled_clients.json")
CLIENT_CONTROL_HELPER = Path("/usr/local/libexec/rk-vpn-proxy-client-control")
SYSTEMCTL = shutil.which("systemctl") or "/usr/bin/systemctl"
CONTROL_SOCKET = Path("/run") / f"{env_get('GMS_SERVICE_NAME', 'gms-web-app')}-vpn-proxy-control.sock"
SERVICES = {
    "proxy": "rk-vpn-proxy.service",
    "firewall": "rk-vpn-proxy-firewall.service",
    "stats": "rk-vpn-proxy-stats.service",
    "installer": "rk-vpn-proxy-installer.service",
}
_CONTROL_LOCK = threading.Lock()


class ProxyControlRequest(BaseModel):
    action: Literal["start", "stop"]


class ProxyClientAccessRequest(BaseModel):
    action: Literal["enable", "disable", "allow-add", "allow-remove"]
    client: str


def _deployed_config() -> dict:
    try:
        # Treat only the installed config as the source of truth.  The GitHub
        # checkout config.json may differ from the running service.
        if DEPLOYED_CONFIG.stat().st_size > 65536:
            raise ValueError("proxy configuration is too large")
        config = json.loads(DEPLOYED_CONFIG.read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            raise ValueError("proxy configuration must be an object")
        return config
    except (OSError, ValueError, json.JSONDecodeError):
        return {}


def _port(value, default: int) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError):
        return default
    return result if 1 <= result <= 65535 else default


def _service_state(unit: str) -> str:
    try:
        result = run_checked_command([SYSTEMCTL, "is-active", unit], timeout=4, check=False)
        state = result.stdout.strip()
        return state if state in ("active", "inactive", "failed", "activating",
                                   "deactivating") else "unknown"
    except (OSError, subprocess.TimeoutExpired):
        return "unavailable"


def _stats(port: int) -> tuple[dict | None, str | None]:
    # Localhost is fixed to prevent SSRF.  No proxy environment may interfere.
    url = f"http://127.0.0.1:{port}/api/stats"
    try:
        # Same pinned opener as every other outbound call. Loopback and this
        # non-standard port are an authorized host, and the opener ignores proxy env.
        target = resolve_outbound_target(url, allowed_private_hosts={"127.0.0.1"})
        with open_outbound(Request(url), target, timeout=2, connect_timeout=2) as response:
            if response.status != 200:
                return None, "统计服务响应异常"
            payload = response.read(256 * 1024 + 1)
            if len(payload) > 256 * 1024:
                return None, "客户端统计数据过大"
            parsed = json.loads(payload.decode("utf-8"))
            if not isinstance(parsed, dict):
                return None, "统计服务返回格式无效"
            # Upstream client_stats.py keeps last good rows when polling fails.
            # Do not present those old clients as currently connected.
            if parsed.get("failed") or parsed.get("error"):
                return None, "统计采集失败，请检查客户端统计服务日志"
            if not isinstance(parsed.get("connected"), list) or not isinstance(
                parsed.get("recent"), list
            ):
                return None, "统计服务返回格式无效"
            sources = parsed.get("sources")
            if not isinstance(sources, dict) or not all(
                isinstance(sources.get(key), bool)
                for key in ("connections", "access_log")
            ):
                return None, "统计来源状态缺失，无法确认客户端数据是否完整"
            try:
                age = time.time() - float(parsed["time"])
            except (KeyError, TypeError, ValueError):
                return None, "统计服务缺少采集时间"
            if not -5 <= age <= 45:
                return None, "统计快照已过期，请检查统计服务"
            return parsed, None
    except (URLError, HTTPError, OSError, ValueError, TimeoutError) as error:
        return None, f"统计服务不可用：{type(error).__name__}"


def _host(config: dict) -> str:
    hostname = str(config.get("advertise_host") or config.get("listen_host") or "")
    # Only ASCII hostnames/IPs may appear in generated shell snippets.
    return hostname if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", hostname) else ""


def _install_scripts(config: dict) -> dict:
    host = _host(config)
    if not host or not config.get("installer_enabled"):
        return {"linux": "", "windows": ""}
    port = _port(config.get("installer_port"), 8089)
    prefix = f"http://{host}:{port}"
    # Both values are complete, executable single-line commands.
    # Download before executing; clean up and propagate failure.
    linux = (
        '_rk_file=$(mktemp) && { '
        f'if curl --noproxy "*" -fsSL "{prefix}/install.sh" -o "$_rk_file"; then '
        'source "$_rk_file"; _rk_rc=$?; '
        'else echo "Installer download failed" >&2; _rk_rc=1; fi; '
        'rm -f -- "$_rk_file"; test "$_rk_rc" -eq 0; }'
    )
    windows = (
        f'$proxyScript = curl.exe --noproxy "*" -fsSL "{prefix}/install.ps1"; '
        'if ($LASTEXITCODE -ne 0) { throw "Installer download failed" }; '
        '& ([scriptblock]::Create(($proxyScript -join "`n"))) -SystemProxy'
    )
    return {"linux": linux, "windows": windows}


def _run_proxy_socket(action: Literal["start", "stop"]) -> None:
    """Send one fixed action to the deployed socket-activated control handler.

    The handler is the only supported path: it is root-owned, runs under systemd
    hardening, and keeps the start order (firewall first) in one place. There is
    deliberately no sudo fallback -- a Controller account holding NOPASSWD
    systemctl rights can stop the production proxy and its kill switch from any
    process it spawns, which is how an accident takes a working proxy down.
    A missing control socket therefore fails closed with an install hint.
    """
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(45)
            connection.connect(str(CONTROL_SOCKET))
            connection.sendall(action.encode("ascii") + b"\n")
            with connection.makefile("rb") as reply:
                if reply.readline(4) == b"OK\n":
                    return
    except TimeoutError as error:
        raise ApiError.dependency_timeout(
            "等待代理服务操作超时，请刷新状态后查看 systemd 日志",
        ) from error
    except FileNotFoundError as error:
        raise ApiError.dependency_unavailable(
            "本机代理控制套接字未安装，无法启停代理",
            next_actions=({"action": "在主机上运行 sudo ./restart_services.sh，或执行 "
                                     "scripts/deployment/install_vpn_proxy_control.sh "
                                     "<运行账号> <服务名> 安装控制套接字"},),
        ) from error
    except OSError as error:
        raise ApiError.dependency_unavailable(
            "无法连接本机代理控制服务，请检查 systemd 套接字及其授权用户",
        ) from error
    raise ApiError.dependency_unavailable("代理控制服务执行失败，请检查 systemd 日志")


def _client_control_available() -> bool:
    try:
        meta = CLIENT_CONTROL_HELPER.stat()
        return (not CLIENT_CONTROL_HELPER.is_symlink()
                and stat.S_ISREG(meta.st_mode)
                and meta.st_uid == 0
                and (meta.st_mode & 0o022) == 0)
    except OSError:
        return False


def _disabled_client_state() -> tuple[list[str], str | None]:
    try:
        if not DISABLED_CLIENTS.exists():
            return [], None
        if DISABLED_CLIENTS.is_symlink() or DISABLED_CLIENTS.stat().st_size > 32768:
            raise ValueError("invalid client state file")
        state = json.loads(DISABLED_CLIENTS.read_text(encoding="utf-8"))
        if not isinstance(state, dict) or state.get("version") != 1:
            raise ValueError("invalid client state version")
        clients = state.get("disabled_clients")
        if not isinstance(clients, list) or len(clients) > 256:
            raise ValueError("invalid client list")
        parsed = [str(ipaddress.ip_address(value)) for value in clients]
        if len(set(parsed)) != len(parsed):
            raise ValueError("duplicate client addresses")
        return sorted(parsed), None
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return [], "客户端禁用记录不可读；已暂停操作以避免覆盖现有策略"


def _is_authorized_client(client: str, config: dict) -> bool:
    try:
        address = ipaddress.ip_address(client)
        if str(address) != client or address.is_loopback or address.is_unspecified:
            return False
        networks = config.get("allowed_clients")
        return isinstance(networks, list) and any(
            address in ipaddress.ip_network(network, strict=False)
            for network in networks
        )
    except ValueError:
        return False


def _allowlist_control_available() -> bool:
    # Older installed helpers support only enable/disable. Detect the actual
    # installed capability, not the upstream checkout revision.
    if not _client_control_available():
        return False
    try:
        result = run_checked_command([str(CLIENT_CONTROL_HELPER), "--help"], timeout=4, check=False)
        return (result.code == 0 and "allow-add" in result.stdout
                and "allow-remove" in result.stdout
                and Path("/usr/local/lib/rk-vpn-proxy/build-installer.py").is_file()
                and Path("/usr/local/libexec/rk-vpn-proxy-deployment").is_file())
    except (OSError, subprocess.TimeoutExpired):
        return False


def _client_networks(config: dict) -> list:
    values = config.get("allowed_clients", [])
    if not isinstance(values, list):
        raise ValueError("Invalid allowed_clients")
    return list(dict.fromkeys(ipaddress.ip_network(value, strict=False) for value in values))


def _aggregate_clients(stats: dict | None, config: dict, disabled: list[str], state_known: bool) -> tuple[list[dict], dict]:
    """Join TCP and access-log statistics by IP, excluding local probes.
    Exact host rules share their IP row; subnet rules have their own row.
    Counts and rows use the same client identity and source-health rules.
    """
    stats = stats or {}
    sources = stats.get("sources") or {}
    connections_known = sources.get("connections") is True
    recent_known = sources.get("access_log") is True
    try:
        networks = _client_networks(config)
        policy_known = bool(config) and isinstance(config.get("allowed_clients"), list)
    except (ValueError, TypeError):
        networks, policy_known = [], False
    rows = {}
    connected_clients, recent_clients, disabled_clients = set(), set(), set()

    def client_row(value):
        try:
            address = ipaddress.ip_address(value)
        except (ValueError, TypeError):
            return None
        mapped = getattr(address, "ipv4_mapped", None)
        if address.is_loopback or address.is_unspecified or (
            mapped is not None and (mapped.is_loopback or mapped.is_unspecified)
        ):
            return None
        key = str(address)
        if key not in rows:
            matched = [str(net) for net in networks if address.version == net.version and address in net]
            exact = str(ipaddress.ip_network(key))
            rows[key] = {
                "client": key, "kind": "ip", "networks": matched,
                "rule": exact if exact in matched else None,
                "connections": 0 if connections_known else None,
                "requests": 0 if recent_known else None,
                "bytes": 0 if recent_known else None,
                "errors": 0 if recent_known else None,
                "last_seen": None,
                "access": ("unknown" if not policy_known or not state_known
                           else "disabled" if key in disabled else "allowed" if matched else "unauthorized"),
                "can_toggle": bool(matched and policy_known and state_known),
            }
        return rows[key]

    for item in stats.get("connected", []) if connections_known else []:
        if isinstance(item, dict) and (row := client_row(item.get("client"))) is not None:
            row["connections"] += max(0, int(item.get("connections") or 0))
            if row["connections"] > 0:
                connected_clients.add(row["client"])
    for item in stats.get("recent", []) if recent_known else []:
        if isinstance(item, dict) and (row := client_row(item.get("client"))) is not None:
            recent_clients.add(row["client"])
            for field in ("requests", "bytes", "errors"):
                row[field] += max(0, int(item.get(field) or 0))
            seen = item.get("last_seen")
            if isinstance(seen, (int, float)) and seen > (row["last_seen"] or 0):
                row["last_seen"] = seen
    for value in disabled:
        if (row := client_row(value)) is not None:
            disabled_clients.add(row["client"])
    for net in networks:
        if net.is_loopback or net.is_unspecified:
            continue
        if net.prefixlen == net.max_prefixlen:
            client_row(str(net.network_address))
        else:
            key = str(net)
            rows[key] = {"client": key, "kind": "network", "networks": [key], "rule": key,
                         "connections": None, "requests": None, "bytes": None, "errors": None,
                         "last_seen": None, "access": "network" if state_known else "unknown",
                         "can_toggle": False}
    def sort_key(row):
        network = ipaddress.ip_network(row["client"])
        return network.version, int(network.network_address), network.prefixlen

    return sorted(rows.values(), key=sort_key), {
        "connected": len(connected_clients) if connections_known else None,
        "recent": len(recent_clients) if recent_known else None,
        "disabled": len(disabled_clients) if state_known else None,
    }


@router.get("/status")
def proxy_status(
    _user: CurrentUser | None = Depends(require_authenticated_user_when_auth_required),
) -> dict:
    config = _deployed_config()
    installed = bool(config)
    services = {name: _service_state(unit) for name, unit in SERVICES.items()}
    port = _port(config.get("stats_port"), 17898)
    stats, stats_error = _stats(port) if installed else (None, "服务尚未部署或配置不可读")
    host = _host(config)
    proxy_url = f"http://{host}:{_port(config.get('proxy_port'), 7897)}" if host else ""
    disabled, disabled_error = _disabled_client_state()
    rows, summary = _aggregate_clients(stats, config, disabled, not disabled_error)
    return {"success": True, "data": {
        "installed": installed,
        "services": services,
        "config": {
            "proxy_url": proxy_url,
            "installer_enabled": bool(config.get("installer_enabled")),
            "allowed_clients": config.get("allowed_clients", [])
            if isinstance(config.get("allowed_clients"), list) else [],
        },
        "clients": stats,
        "client_rows": rows,
        "client_summary": summary,
        "stats_error": stats_error,
        "client_access": {
            "available": bool(installed and _client_control_available() and not disabled_error),
            "disabled": disabled,
            "allowlist_available": bool(installed and not disabled_error and _allowlist_control_available()),
            "error": disabled_error,
        },
        "install": _install_scripts(config),
    }}


@router.post("/control")
@handle_api_errors
def proxy_control(
    body: ProxyControlRequest,
    _admin: CurrentUser = Depends(require_elevated_admin),
) -> dict:
    if not _deployed_config():
        raise ApiError.conflict("代理尚未部署，不能操作服务")
    if not _CONTROL_LOCK.acquire(blocking=False):
        raise ApiError.conflict("已有代理服务操作进行中")
    try:
        _run_proxy_socket(body.action)
        current = _service_state(SERVICES["proxy"])
        desired = "active" if body.action == "start" else "inactive"
        if current != desired:
            raise ApiError.dependency_unavailable("服务未达到目标状态，请查看 systemd 日志")
        return {"success": True, "data": {"action": body.action, "state": current}}
    finally:
        _CONTROL_LOCK.release()



@router.post("/client-control", include_in_schema=False)
@handle_api_errors
def proxy_client_control(
    body: ProxyClientAccessRequest,
    _admin: CurrentUser = Depends(require_elevated_admin),
) -> dict:
    """Use the fixed upstream root helper for exact IP and CIDR operations."""
    config = _deployed_config()
    if not config:
        raise ApiError.conflict("vpn-proxy 尚未安装")
    allowlist = body.action in {"allow-add", "allow-remove"}
    client = body.client
    if allowlist:
        try:
            network = ipaddress.ip_network(client.strip(), strict=False)
            if network.prefixlen == 0 or network.is_loopback or network.is_unspecified:
                raise ValueError("Invalid client network")
            client = str(network)
        except (ValueError, TypeError) as error:
            raise ApiError.malformed_request("请输入有效的客户端 IP 或网段") from error
        if not _allowlist_control_available():
            raise ApiError.dependency_unavailable("授权网段管理尚未部署，请升级 vpn-proxy")
    elif not _is_authorized_client(client, config):
        raise ApiError.malformed_request("IP 不属于当前授权网段或格式不合法")
    if not _client_control_available():
        raise ApiError.dependency_unavailable("客户端访问控制尚未部署，请先升级 vpn-proxy")
    _, state_error = _disabled_client_state()
    if state_error:
        raise ApiError.dependency_unavailable(state_error)
    if not _CONTROL_LOCK.acquire(blocking=False):
        raise ApiError.conflict("已有代理控制操作进行中")
    try:
        if allowlist:
            try:
                current = [str(net) for net in _client_networks(_deployed_config())]
            except (ValueError, TypeError) as error:
                raise ApiError.dependency_unavailable("授权网段配置不可读") from error
            if body.action == "allow-add" and client in current:
                raise ApiError.conflict("该网段已授权")
            if body.action == "allow-remove" and (client not in current or len(current) <= 1):
                raise ApiError.conflict("网段未授权或为最后一个授权网段")
        try:
            result = run_checked_command(
                ["sudo", "-n", str(CLIENT_CONTROL_HELPER), body.action, client],
                timeout=180 if allowlist else 25, check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise ApiError.dependency_timeout("客户端访问控制不可用或超时") from error
        except OSError as error:
            raise ApiError.dependency_unavailable("客户端访问控制不可用或超时") from error
        if result.code:
            raise ApiError.dependency_unavailable(
                "客户端访问控制失败；检查 sudoers、Squid ACL 和 systemd 日志",
            )
        try:
            reported = json.loads(result.stdout)
        except (TypeError, ValueError, json.JSONDecodeError) as error:
            raise ApiError.dependency_unavailable("客户端控制结果格式无效") from error
        valid = isinstance(reported, dict) and reported.get("client") == client
        if allowlist:
            expected = [*current, client] if body.action == "allow-add" else [net for net in current if net != client]
            valid = valid and reported.get("action") == body.action and reported.get("allowed_clients") == expected
        else:
            valid = valid and reported.get("disabled") is (body.action == "disable")
        if not valid:
            raise ApiError.dependency_unavailable("客户端控制结果与请求不一致")
        return {"success": True, "data": reported}
    finally:
        _CONTROL_LOCK.release()
