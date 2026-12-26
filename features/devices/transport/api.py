"""Unified remote device transport control-plane API routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse

from features.auth import require_permission_when_auth_required
from foundation.ports import cluster as cluster_port

from .. import runtime
from ..adb.proxy_service import adb_proxy_service
from ..usbip.persistence import get_usbip_source_os_cache
from . import store as transport_store
from .sources import build_source_host_inventory


router = APIRouter()


def _configured_usbip_hosts(extra_hosts: str = "") -> list[str]:
    loader = getattr(runtime.config_manager, "load_config", None)
    config = (loader() if callable(loader) else {}) or {}
    candidates: list[str] = []
    for key in ("usbip_device_host", "device_host"):
        value = str(config.get(key) or "").strip()
        if value and "@" in value:
            candidates.append(value)
    client_hosts = config.get("client_hosts") or {}
    if isinstance(client_hosts, dict):
        for host, username in client_hosts.items():
            host_str = str(host or "").strip()
            user_str = str(username or "").strip()
            if host_str and user_str:
                candidates.append(f"{user_str}@{host_str}")
    for raw in str(extra_hosts or "").split(","):
        value = raw.strip()
        if value:
            candidates.append(value)
    return list(dict.fromkeys(candidates))


@router.get("/api/devices/transport/sources")
async def list_transport_sources(
    hosts: str = Query(default="", max_length=2048),
    _user=Depends(require_permission_when_auth_required("devices.lease")),
):
    """Return unified remote device source host inventory with capability tags."""
    cluster = cluster_port.get_cluster_service()
    workers = cluster.list_workers()
    if not cluster.effective_enabled:
        workers = [
            item
            for item in workers
            if (
                item.get("id") == cluster.config.local_worker_id
                or bool(
                    (item.get("capabilities") or {}).get("adb_proxy_source_only")
                )
            )
        ]

    inventory = build_source_host_inventory(
        workers=workers,
        usbip_hosts=_configured_usbip_hosts(hosts),
        usbip_source_os=get_usbip_source_os_cache(),
        usbip_assignments=transport_store.load_usbip_assignments(
            runtime.config_manager
        ),
        adb_proxy_assignments=adb_proxy_service.assignments(),
    )
    return JSONResponse(content={"success": True, "sources": inventory})
