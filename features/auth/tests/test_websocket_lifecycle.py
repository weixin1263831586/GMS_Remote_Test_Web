"""Revoked browser cookies cannot retain an idle WebSocket."""
import asyncio
from types import SimpleNamespace

import pytest

from features.auth import websocket_lifecycle as lifecycle


@pytest.mark.asyncio
async def test_revoked_idle_session_disconnects(monkeypatch):
    user = SimpleNamespace(actor_id="alice", role="user")
    sessions = {"old": user, "other": user}
    monkeypatch.setattr(lifecycle.auth_service, "get_user_for_token",
                        lambda token, **kw: sessions.get(token))
    messages = []
    entered = asyncio.Event()

    async def app(scope, receive, send):
        await send({"type": "websocket.accept"})
        entered.set()
        assert await receive() == {"type": "websocket.disconnect", "code": 4401}

    async def receive():
        await asyncio.Event().wait()

    async def send(message):
        messages.append(message)

    middleware = lifecycle.BrowserWebSocketSessionMiddleware(app, poll_interval=0.01)
    scope = {"type": "websocket", "headers": [(b"cookie", b"gms_session=old")], "query_string": b""}
    task = asyncio.create_task(middleware(scope, receive, send))
    await asyncio.wait_for(entered.wait(), 1)
    sessions.pop("old")
    await asyncio.wait_for(task, 1)
    assert messages == [{"type": "websocket.accept"}, {"type": "websocket.close", "code": 4401}]
    assert sessions["other"] is user


@pytest.mark.asyncio
async def test_stale_document_cannot_open_socket_as_replacement_account(monkeypatch):
    monkeypatch.setattr(lifecycle.auth_service, "get_user_for_token",
                        lambda token, **kw: SimpleNamespace(actor_id="bob", role="user"))
    messages = []

    async def app(scope, receive, send):
        pytest.fail("stale actor reached endpoint")

    async def receive():
        return {"type": "websocket.connect"}

    async def send(message):
        messages.append(message)

    middleware = lifecycle.BrowserWebSocketSessionMiddleware(app)
    scope = {"type": "websocket", "headers": [(b"cookie", b"gms_session=new")],
             "query_string": b"_gms_actor=user%3Aalice"}
    await middleware(scope, receive, send)
    assert messages == [{"type": "websocket.close", "code": 4401}]


@pytest.mark.asyncio
async def test_elevation_expiry_closes_privileged_socket_without_revoking_login(monkeypatch):
    user = SimpleNamespace(actor_id="alice", role="user")
    monkeypatch.setattr(lifecycle.auth_service, "get_user_for_token", lambda *args, **kw: user)
    grants = {"session": {"elevated_until": "valid"}}
    monkeypatch.setattr(lifecycle.auth_service, "get_elevation_grant", lambda token: grants.get(token))
    entered = asyncio.Event()
    messages = []

    async def app(scope, receive, send):
        scope.setdefault("state", {})["requires_live_elevation"] = True
        await send({"type": "websocket.accept"})
        entered.set()
        assert (await receive())["type"] == "websocket.disconnect"

    async def receive():
        await asyncio.Event().wait()

    async def send(message):
        messages.append(message)

    middleware = lifecycle.BrowserWebSocketSessionMiddleware(app, poll_interval=0.01)
    scope = {"type": "websocket", "headers": [(b"cookie", b"gms_session=session")],
             "query_string": b"_gms_actor=user%3Aalice"}
    task = asyncio.create_task(middleware(scope, receive, send))
    await asyncio.wait_for(entered.wait(), 1)
    grants.clear()
    await asyncio.wait_for(task, 1)
    assert messages[-1] == {"type": "websocket.close", "code": 4401}
    assert lifecycle.auth_service.get_user_for_token("session") is user


@pytest.mark.asyncio
async def test_revocation_closes_endpoint_that_never_calls_receive(monkeypatch):
    registry = lifecycle.websocket_registry
    user = SimpleNamespace(actor_id="alice", id="alice", role="user")
    monkeypatch.setattr(lifecycle.auth_service, "get_user_for_token", lambda *args, **kw: user)
    entered = asyncio.Event()
    cleaned = asyncio.Event()
    messages = []

    async def app(scope, receive, send):
        try:
            await send({"type": "websocket.accept"})
            entered.set()
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    async def send(message):
        messages.append(message)

    middleware = lifecycle.BrowserWebSocketSessionMiddleware(app, poll_interval=60)
    scope = {"type": "websocket", "headers": [(b"cookie", b"gms_session=revoked-test")], "query_string": b""}
    task = asyncio.create_task(middleware(scope, None, send))
    await asyncio.wait_for(entered.wait(), 1)
    await asyncio.to_thread(registry.revoke_sessions, (lifecycle.auth_service.hash_token("revoked-test"),))
    await asyncio.wait_for(task, 1)
    assert cleaned.is_set()
    assert messages[-1] == {"type": "websocket.close", "code": 4401}


@pytest.mark.asyncio
async def test_denied_handshake_closes_once_and_discards_late_sends(monkeypatch):
    user = SimpleNamespace(actor_id="alice", role="user")
    monkeypatch.setattr(lifecycle.auth_service, "get_user_for_token", lambda *args, **kw: user)
    messages = []

    async def app(scope, receive, send):
        await send({"type": "websocket.close", "code": 4403})
        await send({"type": "websocket.send", "text": "late"})
        assert await receive() == {"type": "websocket.disconnect", "code": 4401}

    async def receive():
        pytest.fail("closed endpoint must not read the transport")

    async def send(message):
        messages.append(message)

    middleware = lifecycle.BrowserWebSocketSessionMiddleware(app)
    scope = {"type": "websocket", "headers": [(b"cookie", b"gms_session=denied")], "query_string": b""}
    await middleware(scope, receive, send)
    assert messages == [{"type": "websocket.close", "code": 4403}]


@pytest.mark.asyncio
async def test_active_frames_do_not_query_auth_db_per_frame(monkeypatch):
    user = SimpleNamespace(actor_id="alice", role="admin")
    lookups = 0

    def counting_lookup(token, **kw):
        nonlocal lookups
        lookups += 1
        return user if token == "active" else None

    monkeypatch.setattr(lifecycle.auth_service, "get_user_for_token", counting_lookup)
    frames_left = 100

    async def app(scope, receive, send):
        await send({"type": "websocket.accept"})
        for _ in range(100):
            msg = await receive()
            assert msg["bytes"] == b"ptr"
            await send({"type": "websocket.send", "bytes": b"fb"})

    async def receive():
        nonlocal frames_left
        if frames_left > 0:
            frames_left -= 1
            return {"type": "websocket.receive", "bytes": b"ptr"}
        return {"type": "websocket.disconnect", "code": 1000}

    async def send(_message):
        return None

    middleware = lifecycle.BrowserWebSocketSessionMiddleware(app, poll_interval=10.0)
    scope = {"type": "websocket", "headers": [(b"cookie", b"gms_session=active")], "query_string": b""}
    await middleware(scope, receive, send)
    # Only the initial handshake and post-registration verification hit the DB.
    assert lookups == 2
