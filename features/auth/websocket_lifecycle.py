"""Controller-wide browser WebSocket session revocation boundary.

The original Cookie is pinned for the lifetime of the ASGI connection.
Worker/service authentication remains the responsibility of its own routes.
"""
from __future__ import annotations

import asyncio
import time
import uuid

from starlette.requests import HTTPConnection

from .service import AUTH_COOKIE_NAME, auth_service


class BrowserWebSocketSessionMiddleware:
    """Revalidate browser sessions on input, output and idle receives."""

    def __init__(self, app, *, poll_interval: float = 1.0):
        self.app = app
        self.poll_interval = poll_interval
        self.connections = {}  # ASGI connection ID -> authenticated actor and route

    async def __call__(self, scope, receive, send):
        if scope["type"] != "websocket":
            await self.app(scope, receive, send)
            return
        connection = HTTPConnection(scope)
        token = connection.cookies.get(AUTH_COOKIE_NAME)
        expected_actor = connection.query_params.get("_gms_actor")
        if not token and expected_actor not in (None, "anonymous"):
            await send({"type": "websocket.close", "code": 4401})
            return
        if not token:
            # The endpoint's normal handshake still enforces authentication.
            # Do not change worker/service or explicit anonymous dev protocols.
            await self.app(scope, receive, send)
            return

        original = await asyncio.to_thread(auth_service.get_user_for_token, token, refresh=False)
        if original is None:
            await send({"type": "websocket.close", "code": 4401})
            return
        identity = (original.actor_id, original.role)
        if expected_actor is not None and expected_actor != "user:" + original.actor_id:
            await send({"type": "websocket.close", "code": 4401})
            return
        checked_at = time.monotonic()
        closed = False
        check_lock = asyncio.Lock()
        send_lock = asyncio.Lock()

        async def valid(*, force=False):
            nonlocal checked_at
            async with check_lock:
                if closed:
                    return False
                if not force and time.monotonic() - checked_at < self.poll_interval:
                    return True
                current = await asyncio.to_thread(auth_service.get_user_for_token, token, refresh=False)
                if current is None or (current.actor_id, current.role) != identity:
                    return False
                # Routes that authorize an ongoing privileged connection declare
                # that requirement once; no feature owns its own expiry timer.
                if getattr(connection.state, "requires_live_elevation", False) and current.role != "admin":
                    grant = await asyncio.to_thread(auth_service.get_elevation_grant, token)
                    if not grant:
                        return False
                checked_at = time.monotonic()
                return True

        async def close():
            nonlocal closed
            async with send_lock:
                if not closed:
                    closed = True
                    await send({"type": "websocket.close", "code": 4401})

        async def guarded_receive():
            task = asyncio.create_task(receive())
            try:
                while not closed:
                    done, _ = await asyncio.wait({task}, timeout=self.poll_interval)
                    if not await valid(force=True):
                        await close()
                        break
                    if done:
                        return task.result()
                return {"type": "websocket.disconnect", "code": 4401}
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        async def guarded_send(message):
            nonlocal closed
            if not await valid():
                await close()
                return
            async with send_lock:
                if closed:
                    return
                await send(message)
                if message["type"] == "websocket.close":
                    closed = True

        connection_id = uuid.uuid4().hex
        self.connections[connection_id] = (original.actor_id, scope.get('path', ''))
        connection.state.transport_connection_id = connection_id
        try:
            await self.app(scope, guarded_receive, guarded_send)
        finally:
            self.connections.pop(connection_id, None)
