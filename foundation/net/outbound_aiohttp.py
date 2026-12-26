"""DNS-pinning adapter for server-side aiohttp clients."""

from __future__ import annotations

import socket
from contextlib import asynccontextmanager

import aiohttp
from aiohttp.abc import AbstractResolver, ResolveResult

from foundation.net.outbound import ResolvedOutboundTarget, UnsafeOutboundURL, normalized_hostname


class PinnedOutboundResolver(AbstractResolver):
    """Connect only to validated addresses, retaining the URL's Host and TLS name."""

    def __init__(self, target: ResolvedOutboundTarget):
        self.target = target

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET) -> list[ResolveResult]:
        try:
            actual_host = normalized_hostname(host).encode("idna").decode("ascii")
            expected_host = self.target.hostname.encode("idna").decode("ascii")
        except UnicodeError as exc:
            raise UnsafeOutboundURL("Outbound host is invalid") from exc
        if actual_host != expected_host or port != self.target.port:
            raise UnsafeOutboundURL("Outbound connection differs from the validated target")
        results = [
            ResolveResult(
                hostname=host, host=address, port=port,
                family=socket.AF_INET6 if ":" in address else socket.AF_INET,
                proto=socket.IPPROTO_TCP, flags=socket.AI_NUMERICHOST,
            )
            for address in self.target.addresses
        ]
        if family in (socket.AF_INET, socket.AF_INET6):
            filtered = [entry for entry in results if entry["family"] == family]
            if filtered:
                return filtered
        return results

    async def close(self) -> None:
        return None


def create_async_http_session(*, policy=None, **options) -> aiohttp.ClientSession:
    """Create an event-loop-bound, caller-owned pool.

    A ``foundation.net.transport_policy`` preset supplies the timeouts and pool
    policy; explicit options still win, and connector ownership/shutdown keep
    aiohttp's documented semantics.
    """
    if policy is not None:
        from foundation.net.transport_policy import aiohttp_timeout

        options.setdefault("timeout", aiohttp_timeout(policy))
        options.setdefault("trust_env", False)
    return aiohttp.ClientSession(**options)


@asynccontextmanager
async def pinned_http_session(target: ResolvedOutboundTarget, *, timeout: float | None = None,
                              ssl=True, auth=None, headers=None, policy=None):
    """Own a scoped connection pool for a previously authorized, resolved origin."""
    if policy is not None:
        from foundation.net.transport_policy import aiohttp_timeout

        client_timeout = aiohttp_timeout(policy)
        if timeout is not None:
            client_timeout = aiohttp.ClientTimeout(
                total=timeout,
                connect=client_timeout.connect,
                sock_connect=client_timeout.sock_connect,
                sock_read=client_timeout.sock_read,
            )
    else:
        client_timeout = aiohttp.ClientTimeout(total=timeout)
    connector = aiohttp.TCPConnector(
        ssl=ssl, resolver=PinnedOutboundResolver(target), use_dns_cache=False,
    )
    try:
        async with create_async_http_session(
            connector=connector, connector_owner=False, trust_env=False,
            timeout=client_timeout, auth=auth, headers=headers,
        ) as session:
            yield session
    finally:
        await connector.close()
