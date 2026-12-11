"""Low-latency WebSocket protocol defaults for interactive streams (noVNC, terminal)."""

from __future__ import annotations

import socket
from contextlib import suppress

from uvicorn.protocols.websockets.auto import AutoWebSocketsProtocol


def enable_tcp_nodelay(transport) -> None:
    """Disable Nagle's algorithm on TCP sockets carrying interactive frames."""
    if transport is None:
        return
    sock = transport.get_extra_info("socket")
    if sock is None:
        return
    with suppress(OSError, AttributeError):
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)


if AutoWebSocketsProtocol is not None:

    class LowLatencyWebSocketProtocol(AutoWebSocketsProtocol):
        """Uvicorn WebSocket protocol with TCP_NODELAY enabled on accept."""

        def connection_made(self, transport):
            enable_tcp_nodelay(transport)
            super().connection_made(transport)

else:  # pragma: no cover
    LowLatencyWebSocketProtocol = None
