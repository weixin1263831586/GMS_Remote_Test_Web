"""Unified source host capability view across USB/IP and adb-proxy.

Bridges the identity gap between Cluster Worker IDs (used by ``adb-proxy``)
and SSH host strings (used by ``USB/IP``) so UI and diagnostics can inspect
available remote device sources with explicit transport capability tags.
"""

from __future__ import annotations

from typing import Any

from .state import ACTIVE_USBIP_STATES, TRANSPORT_ADB_PROXY, TRANSPORT_USBIP


def _normalize_host_address(host: str) -> str:
    value = str(host or "").strip()
    if "@" in value:
        value = value.split("@", 1)[-1]
    if ":" in value and not value.startswith("["):
        value = value.split(":", 1)[0]
    return value.strip().lower()


def build_source_host_inventory(
    *,
    workers: list[dict[str, Any]] | None = None,
    usbip_hosts: list[str] | None = None,
    usbip_source_os: dict[str, dict[str, Any] | str] | None = None,
    usbip_assignments: dict[str, dict[str, Any]] | None = None,
    adb_proxy_assignments: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Build a unified, deduplicated inventory of remote device sources.

    Each entry carries:
      - ``source_id``: canonical identifier (Worker ID or SSH host string)
      - ``display_name``: human-readable label
      - ``address``: normalized IP/hostname used for cross-transport correlation
      - ``worker_id``: associated Cluster Worker ID (empty if SSH-only)
      - ``ssh_host``: associated USB/IP SSH host string (empty if Worker-only)
      - ``transports``: supported transports (``["usbip"]``, ``["adb_proxy"]``, or both)
      - ``capabilities``: explicit capability tags
        (``usbip_win``, ``usbip_linux``, ``adb_proxy_worker``, ``adb_proxy_source_only``)
      - ``active_counts``: ``{"usbip": int, "adb_proxy": int}``
    """
    os_map = usbip_source_os or {}
    usbip_active_by_host: dict[str, int] = {}
    for item in (usbip_assignments or {}).values():
        if not isinstance(item, dict):
            continue
        if str(item.get("status") or "") not in ACTIVE_USBIP_STATES:
            continue
        host = str(item.get("device_host") or "").strip()
        if host:
            usbip_active_by_host[host] = usbip_active_by_host.get(host, 0) + 1

    proxy_active_by_worker: dict[str, int] = {}
    for item in (adb_proxy_assignments or {}).values():
        if not isinstance(item, dict):
            continue
        source_id = str(item.get("source_worker_id") or "").strip()
        if source_id:
            proxy_active_by_worker[source_id] = (
                proxy_active_by_worker.get(source_id, 0)
                + len(item.get("devices") or [])
            )

    entries_by_address: dict[str, dict[str, Any]] = {}
    ordered_entries: list[dict[str, Any]] = []

    for worker in workers or []:
        if not isinstance(worker, dict):
            continue
        worker_id = str(worker.get("id") or worker.get("worker_id") or "").strip()
        if not worker_id:
            continue
        caps = worker.get("capabilities") or {}
        address = _normalize_host_address(
            str(worker.get("address") or worker.get("hostname") or "")
        )
        capabilities: list[str] = []
        transports: list[str] = []
        if bool(caps.get("adb_proxy")) or bool(caps.get("adb_proxy_source_only")):
            capabilities.append("adb_proxy_worker")
            transports.append(TRANSPORT_ADB_PROXY)
        if bool(caps.get("adb_proxy_source_only")):
            capabilities.append("adb_proxy_source_only")

        entry: dict[str, Any] = {
            "source_id": worker_id,
            "display_name": str(worker.get("name") or worker_id),
            "address": address,
            "worker_id": worker_id,
            "ssh_host": "",
            "transports": transports,
            "capabilities": capabilities,
            "active_counts": {
                TRANSPORT_USBIP: 0,
                TRANSPORT_ADB_PROXY: proxy_active_by_worker.get(worker_id, 0),
            },
        }
        ordered_entries.append(entry)
        if address and address not in entries_by_address:
            entries_by_address[address] = entry

    all_usbip_hosts = list(dict.fromkeys([
        *(str(h or "").strip() for h in (usbip_hosts or []) if str(h or "").strip()),
        *usbip_active_by_host.keys(),
    ]))
    for ssh_host in all_usbip_hosts:
        raw_os_entry = os_map.get(ssh_host)
        if isinstance(raw_os_entry, dict):
            source_os = str(raw_os_entry.get("os") or "").strip().lower()
        else:
            source_os = str(raw_os_entry or "").strip().lower()
        os_cap = (
            "usbip_win"
            if source_os == "windows"
            else "usbip_linux"
            if source_os in {"linux", "ubuntu"}
            else "usbip_ssh"
        )
        address = _normalize_host_address(ssh_host)
        existing = entries_by_address.get(address) if address else None
        if existing is not None:
            if not existing["ssh_host"]:
                existing["ssh_host"] = ssh_host
            if TRANSPORT_USBIP not in existing["transports"]:
                existing["transports"].append(TRANSPORT_USBIP)
            if os_cap not in existing["capabilities"]:
                existing["capabilities"].append(os_cap)
            existing["active_counts"][TRANSPORT_USBIP] += usbip_active_by_host.get(
                ssh_host, 0
            )
            continue

        entry = {
            "source_id": ssh_host,
            "display_name": ssh_host,
            "address": address,
            "worker_id": "",
            "ssh_host": ssh_host,
            "transports": [TRANSPORT_USBIP],
            "capabilities": [os_cap],
            "active_counts": {
                TRANSPORT_USBIP: usbip_active_by_host.get(ssh_host, 0),
                TRANSPORT_ADB_PROXY: 0,
            },
        }
        ordered_entries.append(entry)
        if address:
            entries_by_address[address] = entry

    return ordered_entries
