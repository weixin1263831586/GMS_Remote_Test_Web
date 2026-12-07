"""Authentication and runtime identity helpers for system WebSockets."""

from __future__ import annotations

import asyncio
import logging

from fastapi import WebSocket

from features.auth import (
    CurrentUser,
    is_elevated,
    validate_websocket_request,
)
from features.users import format_client_display_id, get_client_ip, get_client_username_from_request


logger = logging.getLogger(__name__)


def get_websocket_client_ip(websocket: WebSocket) -> str:
    """Resolve browser client IP for WebSocket requests."""

    return get_client_ip(websocket)


def get_websocket_client_identity(
    websocket: WebSocket,
    path_client_id: str,
    current_user: CurrentUser | None,
) -> tuple[str, str, str]:
    """Return the isolated runtime key, display id, and username."""

    client_ip = get_websocket_client_ip(websocket)
    username = get_client_username_from_request(websocket)
    display_id = format_client_display_id(username, client_ip)
    if current_user:
        if path_client_id.startswith("terminal_"):
            return f"{current_user.actor_id}:{path_client_id}", display_id, username
        return current_user.actor_id, display_id, username
    if path_client_id.startswith("terminal_"):
        return path_client_id, display_id or path_client_id, username
    resolved_id = display_id or path_client_id or "unknown"
    if path_client_id and path_client_id != resolved_id:
        logger.debug(
            "WebSocket anonymous client_id adjusted: path=%s resolved=%s",
            path_client_id,
            resolved_id,
        )
    return resolved_id, display_id or resolved_id, username


async def authorize_websocket_identity(
    websocket: WebSocket,
    path_client_id: str,
) -> tuple[str, str, str] | None:
    """Validate the handshake and resolve identity, closing rejected clients."""

    current_user, close_code = await asyncio.to_thread(validate_websocket_request, websocket)
    if close_code:
        await websocket.close(code=close_code)
        return None
    websocket.state.current_user = current_user
    if (
        path_client_id.startswith("terminal_")
        and current_user is not None
        and not await asyncio.to_thread(is_elevated, websocket, revalidate_session=True)
    ):
        await websocket.close(code=4403)
        return None
    if path_client_id.startswith("terminal_") and current_user is not None:
        websocket.state.requires_live_elevation = True
    return get_websocket_client_identity(
        websocket,
        path_client_id,
        current_user,
    )
