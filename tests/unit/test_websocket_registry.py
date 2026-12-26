import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from foundation.net.websocket_registry import WebSocketRegistry, send_public, send_to_owner


def test_registry_owner_and_transport_lifetimes():
    registry = WebSocketRegistry()
    alice, bob = AsyncMock(), AsyncMock()
    state = SimpleNamespace(websocket_connections=registry.subscribers,
                            websocket_connections_lock=registry.lock)
    registry.subscribe("alice", alice)
    registry.subscribe("bob", bob)
    with registry.track("alice", "/terminal") as connection:
        assert connection
        assert registry.transport_count == 1
        asyncio.run(send_to_owner(state, "alice", {"private": True}))
        alice.send_json.assert_awaited_once()
        bob.send_json.assert_not_awaited()
    assert registry.transport_count == 0
    registry.unsubscribe("alice", alice)
    asyncio.run(send_public(state, {"public": True}))
    alice.send_json.assert_awaited_once()
    bob.send_json.assert_awaited_once()
