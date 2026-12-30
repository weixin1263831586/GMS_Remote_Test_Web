"""Canonical device & firmware execution channel routing.

Centralizes the decision of whether a device or firmware operation runs via:
- ``LOCAL_SUBPROCESS``: direct local subprocess on the Controller host
- ``WORKER_RPC``: delegated to a Cluster Worker agent over the worker RPC link
- ``LEGACY_SSH_FALLBACK``: legacy direct SSH execution against ``ubuntu_host``
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import Enum
from typing import Any

from foundation.net.networking import is_local_host


class DeviceExecutionChannel(str, Enum):
    """Supported execution channels for device and firmware operations."""

    LOCAL_SUBPROCESS = "local_subprocess"
    WORKER_RPC = "worker_rpc"
    LEGACY_SSH_FALLBACK = "legacy_ssh_fallback"


def resolve_device_execution_channel(
    config: Mapping[str, Any] | str | None = None,
    *,
    host: str | None = None,
    worker_id: str | None = None,
    ssh_override: object | None = None,
) -> DeviceExecutionChannel:
    """Resolve the canonical execution channel for a device/firmware operation."""
    if str(worker_id or "").strip():
        return DeviceExecutionChannel.WORKER_RPC
    if ssh_override is not None:
        return DeviceExecutionChannel.LEGACY_SSH_FALLBACK
    effective_host = host
    if effective_host is None:
        if isinstance(config, Mapping):
            effective_host = str(config.get("ubuntu_host") or "")
        elif isinstance(config, str):
            effective_host = config
    if is_local_host(str(effective_host or "")):
        return DeviceExecutionChannel.LOCAL_SUBPROCESS
    return DeviceExecutionChannel.LEGACY_SSH_FALLBACK


def is_local_execution_channel(
    config: Mapping[str, Any] | str | None = None,
    *,
    host: str | None = None,
    worker_id: str | None = None,
    ssh_override: object | None = None,
) -> bool:
    """Return True iff the resolved execution channel is ``LOCAL_SUBPROCESS``."""
    return (
        resolve_device_execution_channel(
            config,
            host=host,
            worker_id=worker_id,
            ssh_override=ssh_override,
        )
        is DeviceExecutionChannel.LOCAL_SUBPROCESS
    )


__all__ = [
    "DeviceExecutionChannel",
    "is_local_execution_channel",
    "resolve_device_execution_channel",
]
