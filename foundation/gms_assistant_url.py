"""Shared GMS Assistant URL validation and transport policy."""

import ipaddress
import re
from urllib.parse import SplitResult, urlsplit, urlunsplit


_LAN_NETWORKS = tuple(ipaddress.ip_network(value) for value in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
))
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}


def assistant_url_parts(value: str) -> SplitResult:
    """Validate an HTTP(S) URL without embedded credentials or ambiguous paths."""
    if any(ch.isspace() or ord(ch) < 32 or ch == "\\" for ch in value):
        raise ValueError("地址不能包含空白、控制字符或反斜线")
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("请输入完整的 HTTP 或 HTTPS 地址")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("地址不能包含用户名或密码")
    if parsed.port is not None and not 1 <= parsed.port <= 65535:
        raise ValueError("端口无效")
    if parsed.fragment or parsed.query:
        raise ValueError("地址不能包含查询参数或 URL 片段")
    if parsed.path not in {"", "/"} and not re.fullmatch(
        r"/public/agents/[A-Za-z0-9_-]+/chat/?", parsed.path
    ):
        raise ValueError("请输入服务根地址或 /public/agents/Agent-ID/chat 聊天页地址")
    return parsed


def assistant_is_loopback(value: str) -> bool:
    return assistant_url_parts(value).hostname in _LOOPBACK


def assistant_transport_allowed(value: str) -> bool:
    """Permit HTTPS, loopback HTTP and explicit RFC1918 IPv4 HTTP only."""
    try:
        parsed = assistant_url_parts(value)
        if parsed.scheme == "https" or parsed.hostname in _LOOPBACK:
            return True
        ip = ipaddress.ip_address(parsed.hostname)
        return any(ip in network for network in _LAN_NETWORKS)
    except ValueError:
        return False


def normalize_assistant_url(value: str) -> str:
    """Preserve the entry path independently of the upstream origin."""
    if not value:
        return ""
    parsed = assistant_url_parts(value)
    if not assistant_transport_allowed(value):
        raise ValueError("外部服务须使用 HTTPS；HTTP 仅支持回环或内网 IPv4 地址")
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", ""))
