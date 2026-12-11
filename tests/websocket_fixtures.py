"""Collect rejection messages from the application before accepting a WebSocket."""

import asyncio
from urllib.parse import urlsplit


def rejected_websocket_messages(client, path, *, origin):
    async def upgrade():
        url = urlsplit(origin)
        request = client.build_request("GET", path)
        cookie = request.headers.get("cookie", "")
        events = iter(({"type": "websocket.connect"}, {"type": "websocket.disconnect", "code": 1000}))
        sent = []

        async def receive():
            return next(events)

        async def send(message):
            sent.append((message["type"], message.get("code")))

        await client.app({
            "type": "websocket", "scheme": "wss" if url.scheme == "https" else "ws", "path": path,
            "query_string": b"", "subprotocols": [],
            "headers": [(b"host", url.netloc.encode()), (b"origin", origin.encode()), (b"cookie", cookie.encode())],
            "client": ("127.0.0.1", 12345), "server": (url.hostname, url.port or (443 if url.scheme == "https" else 80)),
        }, receive, send)
        return sent

    return asyncio.run(upgrade())
