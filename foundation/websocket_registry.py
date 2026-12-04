"""Shared transport registration and owner-scoped notification delivery."""
from __future__ import annotations

import asyncio
import logging
import threading
from contextlib import contextmanager
from uuid import uuid4


logger = logging.getLogger(__name__)


class WebSocketRegistry:
    def __init__(self):
        self.lock = threading.Lock()
        self.subscribers = {}
        self._transports = {}

    @contextmanager
    def track(self, actor_id, route):
        connection_id = uuid4().hex
        with self.lock:
            self._transports[connection_id] = (actor_id, route)
        try:
            yield connection_id
        finally:
            with self.lock:
                self._transports.pop(connection_id, None)

    def subscribe(self, owner, socket):
        if not owner:
            raise ValueError("WebSocket subscriber identity is required")
        with self.lock:
            self.subscribers.setdefault(owner, set()).add(socket)

    def unsubscribe(self, owner, socket):
        with self.lock:
            sockets = self.subscribers.get(owner)
            if sockets is not None:
                sockets.discard(socket)
                if not sockets:
                    self.subscribers.pop(owner, None)

    @property
    def transport_count(self):
        with self.lock:
            return len(self._transports)


websocket_registry = WebSocketRegistry()


def notification_targets(state, owner=None):
    """Snapshot under lock; never perform I/O while holding the registry lock."""
    with state.websocket_connections_lock:
        groups = list(state.websocket_connections.items())
    targets = []
    for actor, sockets in groups:
        if owner is not None and actor != owner:
            continue
        # Test and injected state may use a single socket.
        sockets = sockets if isinstance(sockets, (set, list, tuple)) else (sockets,)
        targets.extend((actor, socket) for socket in sockets if socket is not None)
    return targets


def notification_owners(state):
    with state.websocket_connections_lock:
        return list(state.websocket_connections)


def has_notification_target(state, owner):
    with state.websocket_connections_lock:
        return bool(state.websocket_connections.get(owner))


async def send_notification(socket, message, timeout=5):
    """Bound slow subscriber impact without delaying other subscribers."""
    try:
        await asyncio.wait_for(socket.send_json(message), timeout=timeout)
        return True
    except Exception:
        logger.debug("WebSocket notification delivery failed", exc_info=True)
        return False


async def send_to_owner(state, owner, message):
    if not owner:
        raise ValueError("Private WebSocket message requires an owner")
    await asyncio.gather(*(send_notification(socket, message)
                           for _, socket in notification_targets(state, owner)))


async def send_public(state, message):
    await asyncio.gather(*(send_notification(socket, message)
                           for _, socket in notification_targets(state)))
