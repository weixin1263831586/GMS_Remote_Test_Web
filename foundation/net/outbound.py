"""HTTP(S) target validation and pinned synchronous streaming."""

from __future__ import annotations

import http.client
import ipaddress
import socket
import urllib.request
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlparse


if TYPE_CHECKING:
    import requests


class UnsafeOutboundURLError(ValueError):
    """Raised when an outbound URL could reach an untrusted network target."""


# 调用方统一捕获此边界错误。
UnsafeOutboundURL = UnsafeOutboundURLError


@dataclass(frozen=True)
class ResolvedOutboundTarget:
    url: str
    hostname: str
    port: int
    addresses: tuple[str, ...]


def normalized_hostname(value: str) -> str:
    return str(value or "").strip().rstrip(".").lower()


def url_hostname(url: str) -> str:
    try:
        return normalized_hostname(urlparse(str(url or "")).hostname or "")
    except ValueError:
        return ""


def resolve_outbound_target(
    url: str,
    *,
    allowed_private_hosts: set[str] | None = None,
) -> ResolvedOutboundTarget:
    """Resolve and validate an HTTP(S) target for connection pinning.

    Callers that invoke another HTTP client should pin the returned addresses;
    otherwise DNS rebinding can change the destination after validation.
    """

    text = str(url or "").strip()
    try:
        parsed = urlparse(text)
        port = parsed.port
    except ValueError as exc:
        raise UnsafeOutboundURL("Invalid outbound URL") from exc
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise UnsafeOutboundURL("Only HTTP(S) URLs are allowed")
    if parsed.username or parsed.password:
        raise UnsafeOutboundURL("Credentials in URLs are not allowed")

    host = normalized_hostname(parsed.hostname)
    allowed = {
        normalized_hostname(item) for item in (allowed_private_hosts or set())
        if normalized_hostname(item)
    }
    if host not in allowed and port not in {None, 80, 443}:
        raise UnsafeOutboundURL("Non-standard ports require an authorized host")
    try:
        addresses = {
            item[4][0]
            for item in socket.getaddrinfo(
                host,
                port or (443 if parsed.scheme.lower() == "https" else 80),
                type=socket.SOCK_STREAM,
            )
        }
    except OSError as exc:
        raise UnsafeOutboundURL("Outbound host cannot be resolved") from exc
    if not addresses:
        raise UnsafeOutboundURL("Outbound host cannot be resolved")
    for address in addresses:
        try:
            ip = ipaddress.ip_address(str(address).split("%", 1)[0])
        except ValueError as exc:
            raise UnsafeOutboundURL("Outbound host resolved unexpectedly") from exc
        if host not in allowed and not ip.is_global:
            raise UnsafeOutboundURL("Private or reserved outbound address is blocked")
    return ResolvedOutboundTarget(
        url=parsed.geturl(),
        hostname=host,
        port=port or (443 if parsed.scheme.lower() == "https" else 80),
        addresses=tuple(sorted(addresses)),
    )


def validate_outbound_url(
    url: str,
    *,
    allowed_private_hosts: set[str] | None = None,
) -> str:
    """Allow HTTP(S) URLs whose resolved addresses are public or pre-authorized.

    Private destinations are allowed only by exact hostname. This helper
    validates a URL but does not pin a subsequent HTTP connection. Callers
    must also disable redirects and use resolve_outbound_target with a pinned
    resolver when the HTTP client would otherwise resolve the hostname again.
    """

    text = str(url or "").strip()
    try:
        parsed = urlparse(text)
        _ = parsed.port
    except ValueError as exc:
        raise UnsafeOutboundURL("Invalid outbound URL") from exc
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise UnsafeOutboundURL("Only HTTP(S) URLs are allowed")
    if parsed.username or parsed.password:
        raise UnsafeOutboundURL("Credentials in URLs are not allowed")
    allowed = {
        normalized_hostname(item)
        for item in (allowed_private_hosts or set())
        if normalized_hostname(item)
    }
    if normalized_hostname(parsed.hostname) in allowed:
        # 私网目标由组织配置授权，连接固定场景需直接解析目标地址。
        return parsed.geturl()
    return resolve_outbound_target(url).url


def same_http_origin(left: str, right: str) -> bool:
    """Return whether two HTTP(S) URLs have the same normalized origin."""

    try:
        first = urlparse(str(left or ""))
        second = urlparse(str(right or ""))
        if first.scheme.lower() not in {"http", "https"}:
            return False
        if second.scheme.lower() not in {"http", "https"}:
            return False
        first_port = first.port or (443 if first.scheme.lower() == "https" else 80)
        second_port = second.port or (443 if second.scheme.lower() == "https" else 80)
    except ValueError:
        return False
    return (
        first.scheme.lower() == second.scheme.lower()
        and normalized_hostname(first.hostname or "")
        == normalized_hostname(second.hostname or "")
        and first_port == second_port
    )


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, _newurl):
        return None


def open_outbound(request, target, *, timeout=60, connect_timeout=None, context=None):
    """Connect to a prevalidated address while retaining Host and TLS SNI.

    ``timeout`` bounds a socket read once connected; ``connect_timeout``
    bounds reaching each authorized address so a dead address cannot consume
    the whole read deadline.
    """
    connect_limit = timeout if connect_timeout is None else connect_timeout

    def connection(host, *, secure=False, **kwargs):
        if secure:
            conn = http.client.HTTPSConnection(host, context=context, **kwargs)
        else:
            conn = http.client.HTTPConnection(host, **kwargs)
        if normalized_hostname(conn.host) != normalized_hostname(target.hostname) or conn.port != target.port:
            raise UnsafeOutboundURL("Connection differs from the authorized target")

        def connect(_address, _socket_timeout=None, source_address=None):
            last_error = None
            for ip in target.addresses:
                try:
                    sock = socket.create_connection((ip, target.port), connect_limit, source_address)
                    sock.settimeout(timeout)
                    return sock
                except OSError as exc:
                    last_error = exc
            raise last_error or UnsafeOutboundURL("Authorized target has no addresses")

        conn._create_connection = connect
        return conn

    class HTTPHandler(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(connection, req)

    class HTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(lambda host, **kw: connection(host, secure=True, **kw), req)

    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _NoRedirects(), HTTPHandler(), HTTPSHandler(),
    )
    return opener.open(request, timeout=timeout)


def open_pinned_outbound_url(
    url: str,
    *,
    timeout: float = 90,
    connect_timeout: float | None = None,
    user_agent: str = "GMS-Remote-Test/1.0",
    max_redirects: int = 5,
):
    """Stream an HTTPS/HTTP URL across validated, IP-pinned redirect hops."""
    import urllib.error
    import urllib.parse

    current_url = url
    for _ in range(max(0, int(max_redirects)) + 1):
        target = resolve_outbound_target(current_url)
        request = urllib.request.Request(current_url, headers={"User-Agent": user_agent})
        try:
            return open_outbound(request, target, timeout=timeout, connect_timeout=connect_timeout)
        except urllib.error.HTTPError as exc:
            location = exc.headers.get("Location") if exc.headers else None
            if exc.code in {301, 302, 303, 307, 308} and location:
                with exc:
                    current_url = urllib.parse.urljoin(current_url, location)
                continue
            raise
    raise RuntimeError(f"too many redirects downloading {url}")


def create_http_session(*, trust_env: bool = True, policy=None) -> requests.Session:
    """Create a caller-owned synchronous HTTP pool.

    Pass a ``foundation.net.transport_policy`` preset to get the shared execution
    policy (connect/read budget, retry eligibility, max response size) attached
    to the session; credentials, TLS trust roots and origin policy stay with the
    configured service adapter. The caller closes the pool (or uses its context
    manager). Do not share mutable sessions across identities.
    """
    # Worker imports the stdlib transport without installing web dependencies.
    import requests

    if policy is not None:
        if not policy.allow_redirects:
            class _NoRedirectSession(requests.Session):
                def send(self, request, **kwargs):
                    kwargs["allow_redirects"] = False
                    return super().send(request, **kwargs)

            session = _NoRedirectSession()
        else:
            session = requests.Session()
        session.trust_env = trust_env
        adapter = _policy_adapter(policy)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        session.max_redirects = 0 if not policy.allow_redirects else requests.models.DEFAULT_REDIRECT_LIMIT
        return session
    session = requests.Session()
    session.trust_env = trust_env
    return session


def _policy_adapter(policy):
    """Attach the policy's timeouts, retries, and retryable-status marker to the adapter."""
    import requests
    from requests.adapters import HTTPAdapter

    class PolicyAdapter(HTTPAdapter):
        def send(self, request, **kwargs):
            kwargs.setdefault("timeout", (policy.connect_timeout, policy.read_timeout or policy.timeout))
            return super().send(request, **kwargs)

        def build_response(self, req, resp):
            response = super().build_response(req, resp)
            if policy.is_retryable_status(response.status_code):
                response.headers["X-GMS-Retryable"] = "1"
            return response

    adapter = PolicyAdapter(
        max_retries=requests.adapters.Retry(
            total=policy.retries, status_forcelist=sorted(policy.retry_statuses),
            allowed_methods=frozenset({"GET", "HEAD", "OPTIONS"}), backoff_factor=0.3,
        ),
    )
    return adapter
