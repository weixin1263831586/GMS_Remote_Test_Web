"""Controller-wide browser WebSocket session revocation boundary.

The original Cookie is pinned for the lifetime of the ASGI connection.
Worker/service authentication remains the responsibility of its own routes.
"""
from __future__ import annotations

import asyncio
import time

from anyio import fail_after
from starlette.requests import HTTPConnection

from foundation.websocket_registry import websocket_registry

from .service import AUTH_COOKIE_NAME, auth_service


class BrowserWebSocketSessionMiddleware:
    """Revalidate browser sessions on input, output and idle receives."""

    def __init__(self, app, *, poll_interval: float = 1.0):
        self.app = app
        self.poll_interval = poll_interval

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
            with websocket_registry.track(None, scope.get("path", "")) as connection_id:
                connection.state.transport_connection_id = connection_id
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
        revoked = asyncio.Event()
        checked_at = time.monotonic()
        closed = False
        check_lock = asyncio.Lock()
        send_lock = asyncio.Lock()

        async def valid(*, force=False):
            nonlocal checked_at
            async with check_lock:
                if closed or revoked.is_set():
                    return False
                if not force and time.monotonic() - checked_at < self.poll_interval:
                    return True
                current = await asyncio.to_thread(auth_service.get_user_for_token, token, refresh=False)
                if current is None or (current.actor_id, current.role) != identity:
                    return False
                # Routes that authorize an ongoing privileged connection declare
                # that requirement once; no feature owns its own expiry timer.
                privileged = (getattr(connection.state, "requires_live_elevation", False)
                              or bool(getattr(connection.state, "terminal_connection_id", "")))
                if privileged and current.role != "admin":
                    grant = await asyncio.to_thread(auth_service.get_elevation_grant, token)
                    if not grant:
                        return False
                # Revocation may have arrived while the database or grant lookup was running.
                if closed or revoked.is_set():
                    return False
                checked_at = time.monotonic()
                return True

        async def close():
            nonlocal closed
            async with send_lock:
                if not closed:
                    closed = True
                    with fail_after(5):
                        await send({"type": "websocket.close", "code": 4401})

        async def guarded_receive():
            if closed:
                return {"type": "websocket.disconnect", "code": 4401}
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

        pending_sends = 0

        async def guarded_send(message):
            nonlocal closed, pending_sends
            if pending_sends >= 128:
                await close()
                raise ConnectionError("WebSocket send backlog exceeded")
            pending_sends += 1
            try:
                async with send_lock:
                    if closed:
                        return
                    if not await valid():
                        closed = True
                        with fail_after(5):
                            await send({"type": "websocket.close", "code": 4401})
                        return
                    if message["type"] == "websocket.close":
                        closed = True
                    # Keep ASGI send in the endpoint task: a separate wait_for task
                    # can deliver a close before the endpoint records its terminal state.
                    with fail_after(10):
                        await send(message)
            finally:
                pending_sends -= 1

        with websocket_registry.track(
            original.actor_id, scope.get("path", ""), session_key=auth_service.hash_token(token),
            revoked=revoked,
        ) as connection_id:
            connection.state.transport_connection_id = connection_id
            # Revalidate once after registration to cover revocation during authentication.
            if not await valid(force=True):
                await close()
                return
            endpoint = asyncio.create_task(self.app(scope, guarded_receive, guarded_send))
            revocation = asyncio.create_task(revoked.wait())
            try:
                completed, _ = await asyncio.wait({endpoint, revocation}, return_when=asyncio.FIRST_COMPLETED)
                if endpoint in completed:
                    await endpoint
                else:
                    await close()
            finally:
                for task in (endpoint, revocation):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(endpoint, revocation, return_exceptions=True)
