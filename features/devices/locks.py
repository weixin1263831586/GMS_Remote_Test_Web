"""Device lock facade and identity-aware display-name resolver.

The lock implementation and singleton live in
:mod:`foundation.devices.locks`; this module adds the display-name resolver
built from platform identity (users / auth).
"""

from __future__ import annotations

import contextlib

from features.auth import auth_service
from foundation.devices.locks import (
    DeviceLockManager,
    configure_display_name_resolver,
    device_lock_manager,
)


def devices_display_name_resolver(client_id: str, username: str | None) -> str:
    """Resolve a lock owner's display name from user identity."""
    cleaned = str(username or "").strip()
    with contextlib.suppress(Exception):
        from features.users import resolve_client_display_id

        return resolve_client_display_id(client_id, cleaned)
    if cleaned and cleaned not in {"unknown", client_id}:
        return cleaned
    with contextlib.suppress(Exception):
        for user in auth_service.list_users():
            if str(user.get("id") or "") == str(client_id):
                return str(user.get("username") or user.get("display_name") or client_id)
    return cleaned or client_id


# The feature that owns the resolver is also the one that installs it, so the
# Controller and isolated CLI/worker entry points agree without a second
# registration in the composition root.
configure_display_name_resolver(devices_display_name_resolver)


__all__ = [
    "DeviceLockManager",
    "device_lock_manager",
    "devices_display_name_resolver",
]
