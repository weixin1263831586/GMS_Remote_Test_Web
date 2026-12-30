from __future__ import annotations

import asyncio
import logging
import re
import shlex
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from features.auth import CurrentUser, require_authenticated_user_when_auth_required
from foundation.devices.execution_channel import is_local_execution_channel
from foundation.proc.command_result import CommandResult
from foundation.ssh_runtime.connection import acquire_ssh_async
from foundation.web.error_model import ApiError, record_internal_error

from . import runtime
from .inventory.host import run_on_test_host_command as _run_on_test_host
from .inventory.management import (
    aliased_device_claims,
    local_management_inventory,
    merged_lock_view,
)
from .manager import device_manager, has_blocked_adb_process
from .support import SSHConnection, device_fencing_owner_id, device_lock_manager
from .usbip.persistence import update_usbip_source_records
from .usbip.transaction import USBIP_PORT_COMMAND
from .utils import DeviceUtils


logger = logging.getLogger(__name__)
router = APIRouter()


def known_usbip_device_ids() -> set:
    return set(known_usbip_sources().keys())


def known_usbip_sources() -> dict[str, dict[str, Any]]:
    """Return persisted, in-memory, and currently attached USB/IP sources."""
    from .usbip.manager import usbip_manager

    sources: dict[str, dict[str, Any]] = {}
    runtime_sources = (runtime.config_manager.get_runtime_config() or {}).get(
        "usbip_devices_source"
    ) or {}
    if isinstance(runtime_sources, dict):
        for device_id, source in runtime_sources.items():
            if device_id and isinstance(source, dict):
                sources[str(device_id)] = dict(source)

    with runtime.global_state.usbip_devices_source_lock:
        for device_id, source in runtime.global_state.usbip_devices_source.items():
            if device_id and isinstance(source, dict):
                sources[str(device_id)] = dict(source)

    for device_id, source in (getattr(usbip_manager, "device_sources", {}) or {}).items():
        if device_id and isinstance(source, dict):
            sources[str(device_id)] = dict(source)
    return sources


def _source_host_token(source: str) -> str:
    source = str(source or "").strip()
    return source.rsplit("@", 1)[1].strip() if "@" in source else source


def _active_usbip_source_hosts(config: dict[str, Any]) -> set[str] | None:
    command = USBIP_PORT_COMMAND
    try:
        if is_local_execution_channel(runtime.config_manager.get_ubuntu_host(config)):
            result = runtime.run_local_shell_command(command, 10)
        else:
            with SSHConnection(config) as ssh:
                result = runtime.ssh_manager.execute_command(
                    ssh, command, timeout=10
                )
        if not result.ok:
            return None
    except Exception as exc:
        logger.info("[USB/IP] Failed to query active usbip ports: %s", exc)
        return None

    hosts: set[str] = set()
    for line in (result.stdout or "").splitlines():
        match = re.search(r"\b(?:Remote|remote)\s+host\s*[:=]\s*([^\s]+)", line)
        if match:
            hosts.add(match.group(1).strip())
        hosts.update(re.findall(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", line))
    return hosts


def _active_usbip_serials(config: dict[str, Any]) -> set[str] | None:
    command = (
        "for f in $(find /sys/devices/platform/vhci_hcd* -name serial -type f 2>/dev/null); do "
        "[ -f \"$f\" ] || continue; "
        "s=$(cat \"$f\" 2>/dev/null); "
        "[ -n \"$s\" ] && [ \"$s\" != \"vhci_hcd.0\" ] && echo \"$s\"; "
        "done | sort -u"
    )
    try:
        serials_result = _run_on_test_host(config, command, timeout=10)
        if not serials_result.ok:
            return None
    except Exception as exc:
        logger.info("[USB/IP] Failed to query active usbip serials: %s", exc)
        return None
    return {
        line.strip()
        for line in (serials_result.stdout or "").splitlines()
        if line.strip()
    }


def _clear_usbip_source_record(
    device_id: str,
    sources: dict[str, dict[str, Any]],
) -> None:
    from .usbip.manager import usbip_manager

    with runtime.global_state.usbip_devices_source_lock:
        runtime.global_state.usbip_devices_source.pop(device_id, None)
    getattr(usbip_manager, "device_sources", {}).pop(device_id, None)
    sources.pop(device_id, None)

    try:
        if not update_usbip_source_records(remove=[device_id]):
            logger.warning("[USB/IP] Failed to clear stale source for %s", device_id)
    except Exception as exc:
        logger.warning("[USB/IP] Failed to clear stale source for %s: %s", device_id, exc)


def _prune_inactive_usbip_sources(
    device_ids: list[str],
    sources: dict[str, dict[str, Any]],
    config: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    """Drop stale source records when no matching USB/IP transport exists."""
    current_usbip_devices = [item for item in device_ids if item in sources]
    if not current_usbip_devices:
        return sources

    active_serials = _active_usbip_serials(config)
    active_hosts = None if active_serials is not None else _active_usbip_source_hosts(config)
    if active_serials is None and active_hosts is None:
        return sources

    for device_id in current_usbip_devices:
        if active_serials is not None:
            stale = device_id not in active_serials
        else:
            source_host = _source_host_token(sources.get(device_id, {}).get("source", ""))
            stale = bool(source_host and source_host not in active_hosts)
        if stale:
            logger.info("[USB/IP] Clearing stale source for %s", device_id)
            _clear_usbip_source_record(device_id, sources)
    return sources


def _build_management_props_command(device_ids: list[str]) -> str:
    commands = []
    for device_id in device_ids:
        device_shell = (
            f'echo "===DEVICE:{device_id}===" && '
            'echo "serial_no=$(getprop ro.serialno)" && '
            'echo "model=$(getprop ro.product.model)" && '
            'echo "android_version=$(getprop ro.build.version.release)" && '
            'echo "battery_level=$(dumpsys battery | grep "^  level:" | cut -d: -f2 | tr -d " ")" && '
            'echo "soc_model=$(getprop ro.soc.model)"'
        )
        commands.append(
            f"adb -s {shlex.quote(device_id)} shell {shlex.quote(device_shell)}"
        )
    return " ; ".join(commands)


def _parse_management_device_props(props_output: str) -> dict[str, dict[str, str]]:
    device_data: dict[str, dict[str, str]] = {}
    current_device = None
    prop_keys = ("serial_no", "model", "android_version", "battery_level", "soc_model")
    for line in props_output.split("\n"):
        line = line.strip()
        if line.startswith("===DEVICE:"):
            current_device = line.split("===DEVICE:")[1].split("===")[0]
            device_data[current_device] = dict.fromkeys(prop_keys, "")
        elif current_device and line:
            props = device_data[current_device]
            marked_key, separator, marked_value = line.partition("=")
            if separator and marked_key in prop_keys:
                props[marked_key] = marked_value
                continue
            # Compatibility with cached/legacy unlabelled probe output.
            for key in prop_keys:
                if not props[key]:
                    props[key] = line
                    break
    return device_data


def _merge_device_protocols(
    adb_devices: list[str],
    fastboot_devices: list[str],
    sysfs_devices: list[dict[str, Any]] | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Merge protocol probes: ADB -> Fastboot -> RockUSB Loader/MaskROM/USB-only."""
    from foundation.devices.usb_classification import (
        PROTOCOL_STATE_ROCKUSB_LOADER,
        PROTOCOL_STATE_ROCKUSB_MASKROM,
        PROTOCOL_STATE_USB_ONLY,
        normalize_protocol_state,
    )

    protocols = {device_id: "adb" for device_id in adb_devices}
    protocols.update({device_id: "fastboot" for device_id in fastboot_devices})
    for entry in sysfs_devices or ():
        serial = str(entry.get("serial") or "").strip()
        state = normalize_protocol_state(entry.get("state"))
        if not serial:
            continue
        # Explicit sysfs Loader/MaskROM descriptors override stale adb ghosts.
        if (
            state in {PROTOCOL_STATE_ROCKUSB_MASKROM, PROTOCOL_STATE_ROCKUSB_LOADER}
            or (state == PROTOCOL_STATE_USB_ONLY and serial not in protocols)
        ):
            protocols[serial] = state
    return list(protocols), protocols


def _local_adb_proxy_sources(device_ids: list[str]) -> dict[str, dict[str, str]]:
    """Resolve connected Controller imports from persisted ADB Proxy routes."""
    from foundation.ports.cluster import get_local_worker_id

    local_worker_id = get_local_worker_id()
    try:
        from .adb.proxy_service import adb_proxy_service

        assignments = adb_proxy_service.assignments().values()
    except Exception as exc:
        logger.info("[ADB Proxy] Failed to read assignments for management: %s", exc)
        return {}

    sources: dict[str, dict[str, str]] = {}
    for assignment in assignments:
        if (
            assignment.get("status") != "connected"
            or str(assignment.get("target_worker_id") or "") != local_worker_id
        ):
            continue
        source_worker_id = str(assignment.get("source_worker_id") or "")
        target_worker_id = str(assignment.get("target_worker_id") or local_worker_id)
        for source_serial in assignment.get("devices") or []:
            source_serial = str(source_serial or "").strip()
            if not source_serial:
                continue
            for device_id in device_ids:
                if device_id == source_serial or device_id.endswith(f":{source_serial}"):
                    sources[device_id] = {
                        "source_worker_id": source_worker_id,
                        "source_serial": source_serial,
                        "target_worker_id": target_worker_id,
                    }
    return sources


def _build_devices_management_payload(
    device_ids: list[str],
    device_data: dict[str, dict[str, str]],
    config: dict[str, Any],
    client_id: str | None = None,
    username: str | None = None,
    device_protocols: dict[str, str] | None = None,
) -> dict[str, Any]:
    client_id = client_id or runtime.client_manager.get_client_id("127.0.0.1")
    locks = device_lock_manager.get_all_locks()
    # The local key alone can be free while an alias this acquisition also
    # fences (USB port, ADB Proxy source) is isolated. One page-wide call.
    for serial, claim in aliased_device_claims(device_ids).items():
        merged = merged_lock_view(locks.get(serial), claim)
        if merged is not None:
            locks[serial] = merged
    ubuntu_host = runtime.config_manager.get_ubuntu_host(config)
    ubuntu_user = runtime.config_manager.get_ubuntu_user(config)

    from features.users import auto_assign_new_devices, build_device_group_map

    all_sources = _prune_inactive_usbip_sources(
        device_ids, known_usbip_sources(), config
    )
    adb_proxy_sources = _local_adb_proxy_sources(device_ids)
    for device_id in device_ids:
        source = all_sources.get(device_id)
        proxy_source = adb_proxy_sources.get(device_id)
        device_data.setdefault(device_id, {})["source_host"] = (
            (
                f"{proxy_source['source_worker_id']} → "
                f"{proxy_source['target_worker_id']}"
            )
            if proxy_source
            else source.get("source", "Unknown")
            if source
            else f"{ubuntu_user}@{ubuntu_host}"
        )
    group_map = build_device_group_map(auto_assign_new_devices(username, device_data))

    devices_info = []
    device_protocols = device_protocols or {}
    for device_id in device_ids:
        props = device_data.get(device_id, {})
        lock_info = locks.get(device_id, {})
        source = all_sources.get(device_id)
        proxy_source = adb_proxy_sources.get(device_id)
        protocol = device_protocols.get(device_id, "adb")
        source_type = (
            "adb_proxy" if proxy_source
            else "usbip" if source
            else "local"
        )
        source_host = (
            (
                f"{proxy_source['source_worker_id']} → "
                f"{proxy_source['target_worker_id']}"
            )
            if proxy_source
            else source.get("source", "Unknown")
            if source
            else f"{ubuntu_user}@{ubuntu_host}"
        )
        devices_info.append(
            {
                "device_id": device_id,
                "serial_no": props.get("serial_no") or device_id,
                "model": props.get("model", ""),
                "android_version": props.get("android_version", ""),
                "battery_level": props.get("battery_level", ""),
                "soc_model": props.get("soc_model", ""),
                "source_type": source_type,
                "source_host": source_host,
                "transport": (
                    "adb_proxy" if proxy_source
                    else "usbip" if source
                    else "local_usb"
                ),
                "is_usbip": bool(source),
                "usbip_source_host": (
                    source.get("source", "") if source else ""
                ),
                "adb_proxy_source_worker_id": (
                    proxy_source.get("source_worker_id", "")
                    if proxy_source else ""
                ),
                "adb_proxy_source_serial": (
                    proxy_source.get("source_serial", "")
                    if proxy_source else ""
                ),
                "status": (
                    "fastboot" if protocol == "fastboot"
                    else "loader" if protocol in {"loader", "rockusb-loader", "maskrom", "rockusb"}
                    else "usb_only" if protocol == "usb_only"
                    else "unresponsive" if protocol == "unresponsive"
                    else "online"
                ),
                "protocol": protocol,
                "locked_by": lock_info.get("username", ""),
                "locked_username": lock_info.get("username", ""),
                "locked_client_id": lock_info.get("client_id", ""),
                "locked_by_self": lock_info.get("client_id") == client_id,
                "claim_status": lock_info.get("status", ""),
                "claim_source_type": lock_info.get("source_type", ""),
                "claim_source_id": lock_info.get("source_id", ""),
                "lease_id": lock_info.get("lease_id", ""),
                "lease_generation": lock_info.get("generation", 0),
                "groups": group_map.get(device_id, []),
            }
        )
    return {"devices": devices_info}


def _cached_management_payload(client_id: str) -> dict[str, Any] | None:
    from foundation.ports.cluster import get_local_worker_id

    from .reconnect import filter_suppressed_usbip_devices

    cache = runtime.global_state.device_cache
    cached_devices = cache.get(None, allow_expired=True)
    if not cached_devices:
        return None
    expired = cache.get(None) is not cached_devices
    local_worker_id = get_local_worker_id()
    sources = known_usbip_sources()
    visible = set(filter_suppressed_usbip_devices(device.get('device_id', '') for device in cached_devices))
    visible_ids = [device_id for device_id in (
        device.get("device_id") or device.get("serial_no") or device.get("serial")
        for device in cached_devices if isinstance(device, dict)
    ) if device_id in visible]
    # One batch read replaces a per-device lookup: the lock facade already lists
    # every local claim, and the alias read adds the isolated USB/proxy rows.
    locks = dict(device_lock_manager.get_all_locks())
    for serial, claim in aliased_device_claims(visible_ids, local_worker_id).items():
        merged = merged_lock_view(locks.get(serial), claim)
        if merged is not None:
            locks[serial] = merged
    for claim in locks.values():
        claim.setdefault("locked_by", claim.get("username", ""))
    devices_info = []
    for device in cached_devices:
        if not isinstance(device, dict):
            continue
        device_id = device.get("device_id") or device.get("serial_no") or device.get("serial")
        if device_id not in visible:
            continue
        lock = locks.get(device_id) or {}
        is_adb_proxy = device.get("transport") == "adb_proxy"
        usbip_source = sources.get(device_id, {}).get('source') or ''
        is_usbip = bool(usbip_source)
        status = device.get('status') or 'online'
        stale = expired or bool(device.get('stale'))
        proxy_source_worker = str(
            device.get("adb_proxy_source_worker_id") or ""
        )
        devices_info.append(
            {
                "device_id": device_id,
                "serial_no": device_id,
                "model": device.get("model") or "",
                "android_version": device.get("android_version") or "",
                "battery_level": device.get("battery_level") or "",
                "soc_model": device.get("soc_model") or "",
                "source_type": (
                    "adb_proxy" if is_adb_proxy
                    else "usbip" if is_usbip
                    else "local"
                ),
                "source_host": (
                    f"{proxy_source_worker} → {local_worker_id}"
                    if is_adb_proxy and proxy_source_worker
                    else usbip_source
                    or device.get("source_host")
                    or "-"
                ),
                "transport": device.get("transport") or "local_usb",
                "is_usbip": is_usbip,
                "usbip_source_host": usbip_source,
                "adb_proxy_source_worker_id": proxy_source_worker,
                "adb_proxy_source_serial": (
                    device.get("adb_proxy_source_serial") or ""
                ),
                "status": 'unknown' if stale and status == 'online' else status,
                "stale": stale,
                "protocol": device.get("protocol") or (
                    "fastboot" if device.get("status") == "fastboot" else "adb"
                ),
                "locked_by": lock.get("locked_by") or "",
                "locked_username": lock.get("username") or "",
                "locked_client_id": lock.get("client_id") or "",
                "locked_by_self": lock.get("client_id") == client_id,
                "claim_status": lock.get("status", ""),
                "claim_source_type": lock.get("source_type", ""),
                "claim_source_id": lock.get("source_id", ""),
                "lease_id": lock.get("lease_id", ""),
                "lease_generation": lock.get("generation", 0),
            }
        )
    if not devices_info:
        return None
    return {
        "devices": devices_info,
        "success": True,
        "source": "cache",
        "warning": "ADB scan returned no devices; using cached device list",
    }


def _mgmt_username(request: Request) -> str | None:
    try:
        from features.auth import get_authenticated_user

        user = get_authenticated_user(request)
    except Exception:
        return None
    return getattr(user, "username", None) if user else None


def _sanitize_management_payload(
    payload: dict[str, Any],
    *,
    principal: CurrentUser | None,
) -> dict[str, Any]:
    """Hide another owner's identity and lease capabilities from operators."""

    sanitized = dict(payload)
    devices: list[dict[str, Any]] = []
    for raw in payload.get("devices") or []:
        item = dict(raw)
        owned_by_principal = bool(item.get("locked_by_self"))
        if (principal is None or principal.role != "admin") and not owned_by_principal:
            occupied = bool(
                item.get("locked_by")
                or item.get("locked_client_id")
                or item.get("lease_id")
            )
            item["locked_by"] = "occupied" if occupied else ""
            item["locked_username"] = ""
            item["locked_client_id"] = ""
            item["lease_id"] = ""
            item["lease_generation"] = 0
        devices.append(item)
    sanitized["devices"] = devices
    return sanitized


@router.get("/api/devices/management")
async def devices_management(request: Request, force_refresh: bool = False):
    """Return detailed device management data without leaking cached ownership."""
    principal = require_authenticated_user_when_auth_required(request)

    def response(payload: dict[str, Any], status_code: int = 200, *, is_local: bool | None = None):
        enriched = dict(payload)
        if is_local is not None:
            enriched.setdefault("is_local", is_local)
        return JSONResponse(
            content=_sanitize_management_payload(enriched, principal=principal),
            status_code=status_code,
        )

    try:
        config = runtime.config_manager.load_config()
        # locked_by_self 比较资源所有者，不比较 Agent 的 actor id。
        client_id = device_fencing_owner_id(request)
        if is_local_execution_channel(runtime.config_manager.get_ubuntu_host(config)):
            inventory = (
                None
                if force_refresh
                else await asyncio.to_thread(local_management_inventory)
            )
            if inventory is not None:
                device_ids, properties, protocols, observed_at = inventory
                payload = await asyncio.to_thread(
                    _build_devices_management_payload, device_ids, properties,
                    config, client_id, _mgmt_username(request), protocols,
                )
                payload.update({'success': True, 'source': 'worker-heartbeat', 'observed_at': observed_at})
                return response(payload, is_local=True)
            adb_blocked = await asyncio.to_thread(has_blocked_adb_process)
            adb_result = CommandResult(stdout="", stderr="", code=0)
            if not adb_blocked:
                adb_result = await asyncio.to_thread(
                    runtime.run_local_shell_command, "adb devices", 5
                )
            adb_devices = DeviceUtils.parse_adb_devices(adb_result.stdout)
            fastboot_devices = await asyncio.to_thread(
                device_manager.get_fastboot_devices,
            )
            sysfs_devices: list[dict[str, Any]] = []
            try:
                sysfs_devices = await asyncio.to_thread(
                    device_manager.get_local_usb_sysfs_devices,
                    set(),
                )
            except Exception:
                logger.warning("[Device Management] local sysfs fallback scan failed", exc_info=True)
            device_ids, device_protocols = _merge_device_protocols(
                adb_devices,
                fastboot_devices,
                sysfs_devices,
            )
            if not device_ids:
                cached = _cached_management_payload(client_id)
                warning = (
                    "Local adb server is blocked; skipped adb scan"
                    if adb_blocked
                    else (
                        adb_result.stderr if not adb_result.ok else ""
                    )
                )
                if cached:
                    # A no-device probe cannot prove cached USB identities are
                    # still connected. Keep UI context but mark it stale.
                    cached.update({
                        "stale": True,
                        "warning": warning or "ADB/Fastboot returned no devices; showing cached inventory",
                    })
                return response(cached or {
                    "devices": [], "success": True, "source": "local",
                    "warning": warning,
                }, is_local=True)
            props_output = ""
            if adb_devices:
                props_result = await asyncio.to_thread(
                    runtime.run_local_shell_command,
                    _build_management_props_command(adb_devices),
                    15,
                )
                props_output = props_result.stdout
                if not props_result.ok:
                    logger.warning(
                        "[Device Management] property query failed: %s",
                        props_result.stderr,
                    )
            payload = await asyncio.to_thread(
                _build_devices_management_payload,
                device_ids,
                _parse_management_device_props(props_output),
                config,
                client_id,
                _mgmt_username(request),
                device_protocols,
            )
            payload.update({"success": True, "source": "local"})
            return response(payload, is_local=True)

        ssh = await acquire_ssh_async(runtime.ssh_manager.get_connection, config)
        if not ssh:
            cached = _cached_management_payload(client_id)
            if cached:
                cached.update({"stale": True, "warning": "SSH connection failed; showing cached device data"})
                return response(cached, is_local=False)
            return response({
                "success": False, "devices": [], "source": "ssh",
                "error": "SSH connection failed",
                "warning": "设备主机 SSH 连接失败，请检查主机、账号、密码或密钥配置。",
            }, is_local=False)
        try:
            adb_result = await asyncio.to_thread(
                runtime.ssh_manager.execute_command,
                ssh,
                "adb devices",
                timeout=5,
            )
            adb_devices = DeviceUtils.parse_adb_devices(adb_result.stdout)
            fastboot_devices = await asyncio.to_thread(
                device_manager.get_fastboot_devices,
                ssh,
            )
            device_ids, device_protocols = _merge_device_protocols(
                adb_devices,
                fastboot_devices,
            )
            if not device_ids:
                cached = _cached_management_payload(client_id)
                if cached:
                    cached.update({
                        "stale": True,
                        "warning": "Remote ADB/Fastboot returned no devices; showing cached inventory",
                    })
                return response(cached or {"devices": [], "source": "ssh"}, is_local=False)
            props_output = ""
            if adb_devices:
                props_result = await asyncio.to_thread(
                    runtime.ssh_manager.execute_command,
                    ssh,
                    _build_management_props_command(adb_devices),
                    timeout=15,
                )
                props_output = props_result.stdout
            payload = await asyncio.to_thread(
                _build_devices_management_payload,
                device_ids,
                _parse_management_device_props(props_output),
                config,
                client_id,
                _mgmt_username(request),
                device_protocols,
            )
            payload.update({"success": True, "source": "ssh"})
            return response(payload, is_local=False)
        finally:
            await asyncio.to_thread(runtime.ssh_manager.return_connection, ssh)
    except Exception:
        message = record_internal_error(
            logger, "获取设备管理信息", "Error getting devices management"
        )
        return ApiError.internal(message).to_response()
