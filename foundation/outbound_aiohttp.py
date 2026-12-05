"""DNS-pinning adapter for server-side aiohttp clients."""

from __future__ import annotations

import socket
from contextlib import asynccontextmanager

import aiohttp
from aiohttp.abc import AbstractResolver, ResolveResult

from .outbound import ResolvedOutboundTarget, UnsafeOutboundURL, normalized_hostname


class PinnedOutboundResolver(AbstractResolver):
    """Connect only to validated addresses, retaining the URL's Host and TLS name."""

    def __init__(self, target: ResolvedOutboundTarget):
        self.target = target

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET) -> list[ResolveResult]:
        actual_host = normalized_hostname(host).encode("idna").decode("ascii")
        expected_host = self.target.hostname.encode("idna").decode("ascii")
        if actual_host != expected_host or port != self.target.port:
            raise UnsafeOutboundURL("Outbound connection differs from the validated target")
        return [
            ResolveResult(
                hostname=host, host=address, port=port,
                family=socket.AF_INET6 if ":" in address else socket.AF_INET,
                proto=socket.IPPROTO_TCP, flags=socket.AI_NUMERICHOST,
            )
            for address in self.target.addresses
        ]

    async def close(self) -> None:
        return None


def create_async_http_session(**options) -> aiohttp.ClientSession:
    """Create an event-loop-bound, caller-owned pool.

    Accept explicit connector/timeout/auth policies from the service adapter;
    connector ownership and shutdown retain aiohttp's documented semantics.
    """
    return aiohttp.ClientSession(**options)


@asynccontextmanager
async def pinned_http_session(target: ResolvedOutboundTarget, *, timeout: float, ssl=True,
                              auth=None, headers=None):
    """Own a scoped connection pool for a previously authorized, resolved origin."""
    connector = aiohttp.TCPConnector(
        ssl=ssl, resolver=PinnedOutboundResolver(target), use_dns_cache=False,
    )
    try:
        async with create_async_http_session(
            connector=connector, connector_owner=False, trust_env=False,
            timeout=aiohttp.ClientTimeout(total=timeout), auth=auth, headers=headers,
        ) as session:
            yield session
    finally:
        await connector.close()
