"""Elevated local rk-vpn-proxy control and loopback-only statistics bridge."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import re
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Literal
from urllib.error import HTTPError, URLError
from urllib.request import Request

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from features.auth import (
    CurrentUser,
    require_authenticated_user_when_auth_required,
    require_elevated_admin,
)
from foundation.config.runtime_env import env_get
from foundation.net.outbound import open_outbound, resolve_outbound_target
from foundation.proc.processes import run_checked_command
from foundation.web.error_model import ApiError
from foundation.web.errors import handle_api_errors


router = APIRouter(prefix="/api/tools/vpn-proxy", tags=["vpn-proxy"])
DEPLOYED_CONFIG = Path("/etc/rk-vpn-proxy/config.json")
DISABLED_CLIENTS = Path("/etc/rk-vpn-proxy/disabled_clients.json")
INSTALLER_BUILD_DIR = Path("/usr/local/lib/rk-vpn-proxy/build")
SYSTEMCTL = shutil.which("systemctl") or "/usr/bin/systemctl"
CONTROL_SOCKET = Path("/run") / f"{env_get('GMS_SERVICE_NAME', 'gms-web-app')}-vpn-proxy-control.sock"
SERVICES = {
    "proxy": "rk-vpn-proxy.service",
    "firewall": "rk-vpn-proxy-firewall.service",
    "stats": "rk-vpn-proxy-stats.service",
    "installer": "rk-vpn-proxy-installer.service",
}
_CONTROL_LOCK = threading.Lock()
_LOG = logging.getLogger(__name__)
# Receipt evidence published by vpn-proxy's receipt store.  It proves that the
# owned client child process reported a matching listener for the current
# release; it never proves per-domain routing or kernel policy state.
RECEIPT_EVIDENCE = "owned-child-listener-observed"
RECEIPT_SCOPE = "controlled-listener-observation"


class ProxyControlRequest(BaseModel):
    action: Literal["start", "stop"]


class ProxyClientAccessRequest(BaseModel):
    action: Literal["enable", "disable", "allow-add", "allow-remove"]
    client: str


class ProxyRoutingRequest(BaseModel):
    mode: Literal["smart", "global", "specified", "direct"] | None = None
    action: Literal["routing-domain-add", "routing-domain-remove"] | None = None
    domain: str | None = Field(default=None, max_length=253)


class ProxyBandwidthRequest(BaseModel):
    action: Literal["bandwidth-set", "client-limit"]
    download_mbps: int = Field(strict=True, ge=0, le=1000000)
    upload_mbps: int = Field(strict=True, ge=0, le=1000000)
    reserve_percent: int = Field(default=20, strict=True, ge=10, le=90)
    client_down_mbps: int = Field(default=30, strict=True, ge=1, le=1000000)
    client_up_mbps: int = Field(default=10, strict=True, ge=1, le=1000000)
    max_connections: int = Field(default=128, strict=True, ge=1, le=4096)
    client: str | None = None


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


def _bandwidth_protection(config: dict, stats: dict | None, firewall_active: bool) -> str:
    """Never promote configured policy or a stale snapshot to enforced state."""
    policy = config.get("bandwidth_policy")
    if not policy:
        return "unconfigured"
    if not isinstance(policy, dict) or not stats or not firewall_active:
        return "unverified"
    proof = stats.get("bandwidth_protection")
    bandwidth = stats.get("bandwidth")
    if (not isinstance(proof, dict) or proof.get("state") != "enforced"
            or not isinstance(proof.get("revision"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", proof["revision"])
            or stats.get("bandwidth_policy") != policy
            or not isinstance(bandwidth, dict)
            or bandwidth.get("download_capacity_mbps") != config.get("vpn_download_mbps")
            or bandwidth.get("upload_capacity_mbps") != config.get("vpn_upload_mbps")
            or bandwidth.get("interface") != config.get("vpn_interface")):
        return "unverified"
    stamp = proof.get("time")
    if type(stamp) not in (int, float) or not -2 <= time.time() - stamp <= 12:
        return "unverified"
    return "enforced"


def _host(config: dict) -> str:
    hostname = str(config.get("advertise_host") or config.get("listen_host") or "")
    # Only ASCII hostnames/IPs may appear in generated shell snippets.
    return hostname if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", hostname) else ""


def _installer_base(config: dict) -> str:
    host = _host(config)
    if not host or config.get("installer_enabled") is not True:
        return ""
    return f"http://{host}:{_port(config.get('installer_port'), 8089)}"


def _signed_policy_endpoint(config: dict) -> str:
    base = _installer_base(config)
    if not base or not isinstance(config.get("routing_policy"), dict):
        return ""
    return base + "/policy.json"


def _install_script_hashes() -> dict[str, str]:
    """Digest the deployed one-line installers so the copied command pins them."""
    hashes: dict[str, str] = {}
    for platform, name in (("linux", "client-install.sh"), ("windows", "client-install.ps1")):
        path = INSTALLER_BUILD_DIR / name
        try:
            if path.is_symlink() or not path.is_file():
                continue
            if path.stat().st_size > 65536:
                continue
            hashes[platform] = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            continue
    return hashes


def _install_scripts(config: dict, routing: dict | None = None,
                     script_hashes: dict[str, str] | None = None) -> dict:
    """Generate hash-pinned commands for a signed managed deployment.

    The installer service is reached over plain HTTP on the authorized client
    network, so the copied command pins the exact installer bytes by SHA-256
    before executing them.  The installer itself pins the client bundle digest
    and embeds the reviewed root public key; no script or policy is executed
    without matching a digest known to the Controller.
    """
    endpoint = _signed_policy_endpoint(config)
    if (not endpoint or not routing or routing.get("available") is not True
            or routing.get("signed_policy_url") != endpoint
            or not _valid_policy_version(routing.get("policy_version"))
            or not isinstance(routing.get("revision"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", routing["revision"])):
        return {'linux': '', 'windows': ''}
    hashes = _install_script_hashes() if script_hashes is None else script_hashes
    if (set(hashes) != {'linux', 'windows'}
            or any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
                   for value in hashes.values())):
        return {'linux': '', 'windows': ''}
    base = _installer_base(config)
    linux_hash = hashes['linux']
    windows_hash = hashes['windows']
    linux = (
        f"tmp=$(mktemp) && curl --noproxy '*' -fsSL \"{base}/install.sh\" -o \"$tmp\" && "
        f"printf '%s  %s\\n' '{linux_hash}' \"$tmp\" | "
        "sha256sum --check --status - && bash \"$tmp\""
    )
    windows = (
        "$p = Join-Path ([IO.Path]::GetTempPath()) 'rk-vpn-install.ps1'; "
        f"curl.exe --noproxy \"*\" -fsSL \"{base}/install.ps1\" -o $p; "
        "if ($LASTEXITCODE -ne 0) { throw \"Installer download failed\" }; "
        f"if ((Get-FileHash -LiteralPath $p -Algorithm SHA256).Hash.ToLowerInvariant() -ne \"{windows_hash}\") "
        "{ throw \"Installer SHA-256 mismatch\" }; "
        "& ([scriptblock]::Create((Get-Content -LiteralPath $p -Raw -Encoding UTF8))) -SystemProxy"
    )
    return {'linux': linux, 'windows': windows}


_PROXY_ACTIONS = frozenset(("identity-list", "identity-approve", "identity-reject", "identity-revoke",
                            "identity-unblock", "start", "stop", "enable", "disable", "allow-add", "allow-remove",
                            "bandwidth-set", "client-limit", "routing-set", "routing-get",
                            "routing-domain-add", "routing-domain-remove"))


def _run_proxy_socket(action: str, client: str | None = None) -> dict | None:
    """Use the one fixed local protocol. Never retry an uncertain mutation."""
    if action not in _PROXY_ACTIONS and action != "capabilities":
        raise ValueError("Invalid proxy control action")
    frame = (action + (" " + client if client is not None else "") + "\n").encode("ascii")
    if len(frame) > (280 if action in ("routing-domain-add", "routing-domain-remove") else 128) or frame.count(b"\n") != 1:
        raise ApiError.malformed_request("客户端控制参数无效")
    phase = "connect"
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(3)
            connection.connect(str(CONTROL_SOCKET))
            phase = "send"
            connection.settimeout(3 if action == "capabilities" else 420)
            connection.sendall(frame)
            phase = "receive"
            with connection.makefile("rb") as reply:
                limit = 131072 if action == "identity-list" else 65536
                response = reply.readline(limit + 1)
                if action in ("start", "stop") and response == b"OK\n":
                    return None
                if response.endswith(b"\n") and len(response) <= limit:
                    result = json.loads(response)
                    if isinstance(result, dict):
                        if result.get("ok") is False and result.get("action") == action:
                            code = result.get("error_code")
                            if code == "busy":
                                raise ApiError.conflict("代理部署或控制操作正在执行，请刷新状态")
                            if code in ("helper_failed", "operation_failed"):
                                _LOG.warning("VPN handler reported failure action=%s code=%s", action, code)
                                raise ApiError.dependency_unavailable(
                                    "代理控制服务执行失败，请检查本机授权事务阶段日志；刷新状态确认结果")
                        elif action not in ("start", "stop") and result.get("ok") is not False:
                            return result
    except TimeoutError as error:
        _LOG.warning("VPN control timeout action=%s phase=%s", action, phase)
        raise ApiError.dependency_timeout(
            "等待代理控制结果超时，执行结果未知，请刷新状态，不要直接重试",
        ) from error
    except FileNotFoundError as error:
        raise ApiError.dependency_unavailable(
            "本机代理控制套接字未安装，请升级 vpn-proxy 并重新部署 GMS 控制套接字",
            next_actions=({"action": "先更新 vpn-proxy，再运行 GMS restart_services.sh"},),
        ) from error
    except (OSError, ValueError) as error:
        # Log diagnostic metadata locally, never disclose host paths or helper stderr to Web clients.
        _LOG.warning("VPN control failure action=%s phase=%s type=%s errno=%s",
                     action, phase, type(error).__name__, getattr(error, "errno", None))
        message = ("无法连接本机代理控制套接字，请检查 systemd 控制服务"
                   if phase == "connect" else
                   "本机代理控制连接中断或响应无效，执行结果未知，请刷新状态后核对授权规则")
        raise ApiError.dependency_unavailable(message) from error
    _LOG.warning("VPN control missing or invalid reply action=%s bytes=%d", action, len(response))
    raise ApiError.dependency_unavailable("代理控制服务未返回有效结果，请刷新状态并检查 systemd 日志")


def _control_capabilities() -> frozenset[str]:
    try:
        result = _run_proxy_socket("capabilities")
        if (isinstance(result, dict) and result.get("version") == 2
                and isinstance(result.get("actions"), list)
                and all(isinstance(action, str) for action in result["actions"])):
            return _PROXY_ACTIONS.intersection(result["actions"])
    except ApiError:
        pass
    return frozenset()


def _client_control_available() -> bool:
    return {"enable", "disable"}.issubset(_control_capabilities())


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
    return {"allow-add", "allow-remove"}.issubset(_control_capabilities())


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


def _valid_policy_version(value) -> bool:
    return (isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,18}", value) is not None
            and int(value) <= (1 << 63) - 1)


def _routing_status(config: dict, actions) -> dict:
    """Expose deployed policy, not a claim about the remote client's state."""
    policy = config.get("routing_policy")
    endpoint = _signed_policy_endpoint(config)
    configured = isinstance(policy, dict)
    mode = policy.get("mode", "smart") if configured else None
    ready = configured and "routing-set" in actions and bool(endpoint)
    revision = None
    policy_version = None
    history = []
    receipt_summary = None
    if ready and "routing-get" in actions:
        try:
            published = _run_proxy_socket("routing-get")
            if (isinstance(published, dict) and published.get("action") == "routing-get"
                    and isinstance(published.get("policy"), dict)
                    and published["policy"].get("mode") == mode
                    and isinstance(published.get("revision"), str)
                    and re.fullmatch(r"[0-9a-f]{64}", published["revision"])):
                revision = published["revision"]
                # Bind the displayed policy to the same publisher response as the digest.
                policy = published["policy"]
                version = published.get("policy_version")
                if _valid_policy_version(version):
                    policy_version = version
                    observed = published.get("receipt_summary")
                    if (isinstance(observed, dict)
                            and observed.get("evidence") == RECEIPT_EVIDENCE
                            and type(observed.get("registered")) is int
                            and type(observed.get("observed_current")) is int
                            and 0 <= observed["observed_current"] <= observed["registered"] <= 256):
                        receipt_summary = {"registered": observed["registered"],
                                           "observed_current": observed["observed_current"]}
                    raw_history = published.get("history", [])
                    if isinstance(raw_history, list) and len(raw_history) <= 32:
                        history = [{"version": e["version"], "revision": e["revision"]}
                                   for e in raw_history if isinstance(e, dict)
                                   and isinstance(e.get("version"), str)
                                   and re.fullmatch(r"[1-9][0-9]{0,18}", e["version"])
                                   and int(e["version"]) <= (1 << 63) - 1
                                   and isinstance(e.get("revision"), str)
                                   and re.fullmatch(r"[0-9a-f]{64}", e["revision"])]
        except ApiError:
            pass  # Publication state is unknown; never display a fabricated digest.
    return {"available": bool(ready), "configured": configured,
            "revision": revision, "policy_version": policy_version, "history": history,
            "receipt_summary": receipt_summary,
            # Say what the receipt actually proves so no caller can present it
            # as network-policy verification.
            "receipt_evidence": RECEIPT_EVIDENCE if receipt_summary else None,
            "receipt_scope": RECEIPT_SCOPE if receipt_summary else None,
            "domain_edit_available": bool(ready and revision and {"routing-domain-add", "routing-domain-remove"}.issubset(actions)),
            "signed_policy_url": endpoint if policy_version else "",
            "mode": mode, "policy": policy if configured else None,
            "local_proxy_url": "http://127.0.0.1:17890" if ready else "",
            "client_applied": None}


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
    actions = _control_capabilities() if installed else frozenset()
    rates = (stats or {}).get("client_rates", {})
    if isinstance(rates, dict) and rates.get("state") == "ready":
        sampled = rates.get("clients")
        if isinstance(sampled, dict):
            for row in rows:
                rate = sampled.get(row["client"])
                if isinstance(rate, dict):
                    for key in ("down_bps", "up_bps"):
                        value = rate.get(key)
                        if type(value) is int and value >= 0:
                            row[key] = value
    routing = _routing_status(config, actions)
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
        "control_available": {"start": "start" in actions, "stop": "stop" in actions},
        "bandwidth_control": {
            "available": "bandwidth-set" in actions,
            "client_available": "client-limit" in actions,
            "download_capacity_mbps": config.get("vpn_download_mbps"),
            "upload_capacity_mbps": config.get("vpn_upload_mbps"),
            "policy": config.get("bandwidth_policy", {}),
            "firewall_active": services["firewall"] == "active",
            "protection_state": _bandwidth_protection(config, stats, services["firewall"] == "active"),
        },
        "client_access": {
            "available": bool({"enable", "disable"}.issubset(actions) and not disabled_error),
            "disabled": disabled,
            "allowlist_available": bool({"allow-add", "allow-remove"}.issubset(actions) and not disabled_error),
            "error": disabled_error,
        },
        "routing": routing,
        "install": _install_scripts(config, routing),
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
    """Use the upstream local socket for exact IP and CIDR operations."""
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
    if not allowlist and not _client_control_available():
        raise ApiError.dependency_unavailable("客户端访问控制套接字尚未就绪，请先升级 vpn-proxy")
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
        reported = _run_proxy_socket(body.action, client)
        valid = (isinstance(reported, dict) and reported.get("client") == client
                 and reported.get("action") == body.action)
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


@router.post("/bandwidth-control", include_in_schema=False)
@handle_api_errors
def proxy_bandwidth_control(
    body: ProxyBandwidthRequest,
    _admin: CurrentUser = Depends(require_elevated_admin),
) -> dict:
    """Forward a bounded policy mutation; upstream owns validation and enforcement."""
    config = _deployed_config()
    if not config:
        raise ApiError.conflict("vpn-proxy 尚未安装")
    if not _CONTROL_LOCK.acquire(blocking=False):
        raise ApiError.conflict("已有代理控制操作进行中")
    try:
        config = _deployed_config()
        if body.action not in _control_capabilities():
            raise ApiError.dependency_unavailable("带宽控制能力未部署，请升级 vpn-proxy")
        policy = config.get("bandwidth_policy") or {}
        if body.action == "bandwidth-set":
            if (body.client is not None or not body.download_mbps or not body.upload_mbps
                    or body.client_down_mbps > body.download_mbps
                    or body.client_up_mbps > body.upload_mbps):
                raise ApiError.malformed_request("请填写有效实测容量及客户端上限")
            values = (body.download_mbps, body.upload_mbps, body.reserve_percent,
                      body.client_down_mbps, body.client_up_mbps, body.max_connections)
            expected = {**policy, "reserve_percent": body.reserve_percent,
                        "client_down_mbps": body.client_down_mbps,
                        "client_up_mbps": body.client_up_mbps,
                        "max_connections": body.max_connections}
            expected.setdefault("clients", {})
            capacities = (body.download_mbps, body.upload_mbps)
        else:
            capacities = (config.get("vpn_download_mbps"), config.get("vpn_upload_mbps"))
            if (not policy or not _is_authorized_client(body.client, config)
                    or any(type(v) not in (int, float) or v <= 0 for v in capacities)
                    or (body.download_mbps == 0) != (body.upload_mbps == 0)
                    or body.download_mbps > capacities[0] or body.upload_mbps > capacities[1]):
                raise ApiError.malformed_request("客户端未授权、保护未配置或限速参数无效")
            values = (body.client, body.download_mbps, body.upload_mbps)
            expected = {**policy, "clients": dict(policy.get("clients", {}))}
            if body.download_mbps == 0:
                expected["clients"].pop(body.client, None)
            else:
                expected["clients"][body.client] = {"down": body.download_mbps, "up": body.upload_mbps}
        frame = " ".join(map(str, values))
        reported = _run_proxy_socket(body.action, frame)
        if (not isinstance(reported, dict) or reported.get("action") != body.action
                or reported.get("client") != frame or reported.get("policy") != expected
                or (reported.get("download_capacity_mbps"), reported.get("upload_capacity_mbps")) != capacities):
            raise ApiError.dependency_unavailable("带宽控制结果未确认，请刷新状态，不要直接重试")
        return {"success": True, "data": reported}
    finally:
        _CONTROL_LOCK.release()


@router.post("/routing-control", include_in_schema=False)
@handle_api_errors
def proxy_routing_control(
    body: ProxyRoutingRequest,
    _admin: CurrentUser = Depends(require_elevated_admin),
) -> dict:
    """Delegate policy publication to the upstream privileged owner."""
    if not _CONTROL_LOCK.acquire(blocking=False):
        raise ApiError.conflict("已有代理控制操作进行中")
    try:
        config = _deployed_config()
        actions = _control_capabilities()
        if not _routing_status(config, actions - {"routing-get"})["available"]:
            raise ApiError.dependency_unavailable("分流策略能力未部署，请升级 vpn-proxy")
        if body.mode is not None and body.action is None and body.domain is None:
            action, value = "routing-set", body.mode
        elif body.mode is None and body.action is not None and body.domain is not None:
            action, value = body.action, body.domain.lower()
            if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
                                r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+", body.domain):
                raise ApiError.malformed_request("请输入合法域名后缀")
        else:
            raise ApiError.malformed_request("每次仅允许一种分流策略变更")
        if action not in actions:
            raise ApiError.dependency_unavailable("当前控制器不支持该策略操作")
        reported = _run_proxy_socket(action, value)
        policy = reported.get("policy") if isinstance(reported, dict) else None
        domains = policy.get("proxy_domains") if isinstance(policy, dict) else None
        confirmed = (isinstance(policy, dict) and
                     (policy.get("mode") == value if action == "routing-set" else
                      isinstance(domains, list) and ((value in domains) == (action == "routing-domain-add"))))
        if (not isinstance(reported, dict) or reported.get("action") != action
                or reported.get("client") != value or not confirmed
                or not isinstance(reported.get("revision"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", reported["revision"])):
            raise ApiError.dependency_unavailable("策略发布结果未确认，请刷新状态，不要直接重试")
        return {"success": True, "data": reported}
    finally:
        _CONTROL_LOCK.release()


class ProxyIdentityReview(BaseModel):
    client_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    action: Literal["approve", "reject", "revoke", "unblock"]


@router.get("/identities", include_in_schema=False)
@handle_api_errors
def proxy_identities(_admin: CurrentUser = Depends(require_elevated_admin)) -> dict:
    if "identity-list" not in _control_capabilities():
        raise ApiError.dependency_unavailable("客户端身份管理未部署，请升级 vpn-proxy")
    report = _run_proxy_socket("identity-list")
    items = report.get("items") if isinstance(report, dict) else None
    if (not isinstance(items, list) or len(items) > 576 or report.get("action") != "identity-list"
            or any(not isinstance(row, dict)
                   or set(row) != {"client_id", "status", "source_ip", "last_seen", "current"}
                   or not isinstance(row["client_id"], str)
                   or not re.fullmatch("[a-f0-9]{64}", row["client_id"])
                   or row["status"] not in ("pending", "registered", "blocked")
                   or type(row["current"]) is not bool
                   or (row["last_seen"] is not None and type(row["last_seen"]) is not int)
                   or (row["source_ip"] is not None and not isinstance(row["source_ip"], str))
                   for row in items)):
        raise ApiError.dependency_unavailable("客户端身份列表无效")
    return {"success": True, "data": {"items": items}}


@router.post("/identities", include_in_schema=False)
@handle_api_errors
def review_proxy_identity(body: ProxyIdentityReview, _admin: CurrentUser = Depends(require_elevated_admin)) -> dict:
    action = "identity-" + body.action
    if not _CONTROL_LOCK.acquire(blocking=False):
        raise ApiError.conflict("已有代理控制操作进行中")
    try:
        if action not in _control_capabilities():
            raise ApiError.dependency_unavailable("客户端身份管理未部署，请升级 vpn-proxy")
        result = _run_proxy_socket(action, body.client_id)
        if result != {"action": action, "client": body.client_id}:
            raise ApiError.dependency_unavailable("身份审核结果未确认，请刷新列表核对")
        return {"success": True, "data": result}
    finally:
        _CONTROL_LOCK.release()
