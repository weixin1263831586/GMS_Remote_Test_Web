"""Shared transport registration and owner-scoped notification delivery."""
from __future__ import annotations

import asyncio
import logging
import threading
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from uuid import uuid4

from foundation.config.runtime_env import env_get


logger = logging.getLogger(__name__)


def _parse_limit_env(name: str, default: int) -> int:
    raw = str(env_get(name, str(default)) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


WS_MAX_CONNECTIONS_PER_USER = _parse_limit_env("GMS_WS_MAX_PER_USER", 16)
WS_MAX_CONNECTIONS_GLOBAL = _parse_limit_env("GMS_WS_MAX_GLOBAL", 512)
VNC_MAX_CONNECTIONS = _parse_limit_env("GMS_VNC_MAX_CONNECTIONS", 4)


class WebSocketLimitExceededError(RuntimeError):
    """Raised when a per-user, per-route, or global WebSocket quota is exceeded."""


@dataclass(frozen=True)
class _Transport:
    actor_id: str | None
    route: str
    session_key: str | None
    loop: asyncio.AbstractEventLoop | None
    revoked: asyncio.Event | None


class WebSocketRegistry:
    def __init__(self):
        self.lock = threading.Lock()
        self.subscribers = {}
        self._transports = {}
        self._route_counts: dict[str, int] = {}

    @contextmanager
    def acquire_route_slot(self, route_key: str, *, limit: int):
        """Atomically enforce a concurrent WebSocket limit for a heavy route (e.g. noVNC)."""
        effective_limit = max(1, int(limit))
        with self.lock:
            current = self._route_counts.get(route_key, 0)
            if current >= effective_limit:
                raise WebSocketLimitExceededError(
                    f"WebSocket route {route_key!r} reached max concurrency ({effective_limit})"
                )
            self._route_counts[route_key] = current + 1
        try:
            yield
        finally:
            with self.lock:
                remaining = self._route_counts.get(route_key, 1) - 1
                if remaining > 0:
                    self._route_counts[route_key] = remaining
                else:
                    self._route_counts.pop(route_key, None)

    @contextmanager
    def track(self, actor_id, route, *, session_key=None, revoked=None):
        connection_id = uuid4().hex
        loop = asyncio.get_running_loop() if revoked is not None else None
        with self.lock:
            self._transports[connection_id] = _Transport(actor_id, route, session_key, loop, revoked)
        try:
            yield connection_id
        finally:
            with self.lock:
                self._transports.pop(connection_id, None)

    def revoke_sessions(self, session_keys):
        """Wake matching sockets in their owning ASGI event loops."""
        keys = frozenset(session_keys)
        if not keys:
            return
        with self.lock:
            targets = [
                entry for entry in self._transports.values()
                if entry.revoked is not None and entry.session_key in keys
            ]
        for entry in targets:
            if entry.loop is None:
                continue
            with suppress(RuntimeError):
                entry.loop.call_soon_threadsafe(entry.revoked.set)

    def subscribe(
        self,
        owner,
        socket,
        *,
        max_per_owner: int | None = None,
        max_global: int | None = None,
    ):
        if not owner:
            raise ValueError("WebSocket subscriber identity is required")
        per_owner_cap = WS_MAX_CONNECTIONS_PER_USER if max_per_owner is None else max_per_owner
        global_cap = WS_MAX_CONNECTIONS_GLOBAL if max_global is None else max_global
        with self.lock:
            owner_sockets = self.subscribers.get(owner)
            if owner_sockets is not None and socket in owner_sockets:
                return
            if per_owner_cap > 0 and owner_sockets is not None and len(owner_sockets) >= per_owner_cap:
                raise WebSocketLimitExceededError(
                    f"Too many WebSocket connections for account (limit={per_owner_cap})"
                )
            if global_cap > 0:
                total = sum(len(items) for items in self.subscribers.values())
                if total >= global_cap:
                    raise WebSocketLimitExceededError(
                        f"Server WebSocket subscriber limit reached (limit={global_cap})"
                    )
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
        targets = []
        for actor, sockets in state.websocket_connections.items():
            if owner is not None and actor != owner:
                continue
            # Injected state may use a single socket.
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


def _evict_dead_sockets(state, dead_targets) -> None:
    """Remove timed-out or broken sockets so future broadcasts never stall on zombies."""
    if not dead_targets:
        return
    with state.websocket_connections_lock:
        for actor, socket in dead_targets:
            current = state.websocket_connections.get(actor)
            if current is None:
                continue
            if isinstance(current, set):
                current.discard(socket)
                if not current:
                    state.websocket_connections.pop(actor, None)
            elif isinstance(current, list):
                remaining = [item for item in current if item is not socket]
                if remaining:
                    state.websocket_connections[actor] = remaining
                else:
                    state.websocket_connections.pop(actor, None)
            elif isinstance(current, tuple):
                remaining = tuple(item for item in current if item is not socket)
                if remaining:
                    state.websocket_connections[actor] = remaining
                else:
                    state.websocket_connections.pop(actor, None)
            elif current is socket:
                state.websocket_connections.pop(actor, None)
    for actor, socket in dead_targets:
        websocket_registry.unsubscribe(actor, socket)


async def _deliver_and_prune(state, targets, message) -> None:
    if not targets:
        return
    results = await asyncio.gather(
        *(send_notification(socket, message) for _, socket in targets)
    )
    dead = [
        target
        for target, delivered in zip(targets, results)
        if not delivered
    ]
    if dead:
        _evict_dead_sockets(state, dead)


async def send_to_owner(state, owner, message):
    if not owner:
        raise ValueError("Private WebSocket message requires an owner")
    await _deliver_and_prune(state, notification_targets(state, owner), message)


async def send_public(state, message):
    await _deliver_and_prune(state, notification_targets(state), message)
