"""Background USB/IP reconnect coordination."""

import logging
import os
import subprocess
import threading
import time
from collections.abc import Iterable
from typing import Any

from foundation.proc.processes import run_checked_command
from foundation.ssh_runtime.client import find_device_host_password
from foundation.task_runtime.tasks import start_daemon_thread

from . import runtime
from .manager import device_manager, has_blocked_adb_process, local_adb_suppressed
from .transport import store as transport_store
from .usbip.flash import resolve_usbip_flash_routes
from .usbip.manager import usbip_manager
from .usbip.operations import usbip_operation_gate
from .usbip.persistence import migrate_local_usbip_busid, update_usbip_source_records
from .usbip.status_reconcile import usbip_reconciler
from .usbip.support import (
    _invalidate_device_cache,
    _known_usbip_sources,
    _local_worker_id,
    _normalize_host,
)
from .usbip.transport_probe import probe_existing_local_usbip_transport


logger = logging.getLogger(__name__)

USBIP_RECONNECT_ATTEMPTS = 30
USBIP_RECONNECT_INTERVAL_SECONDS = 5
USBIP_RECONNECT_STABLE_CHECKS = 3
USBIP_RECONNECT_STABLE_INTERVAL_SECONDS = 2
# 来源主机 SSH 正常但目标 BUSID/序列号连续缺失超过正常重启重新枚举窗口时，
# 判定为物理拔出并提前终止后台重连，避免空转 30 次或持续占锁。
USBIP_RECONNECT_PHYSICAL_UNPLUG_CHECKS = 6
USBIP_RECONNECT_PHYSICAL_UNPLUG_MIN_SECONDS = 35.0

_tasks: dict[str, threading.Thread] = {}
_stop_events: dict[str, threading.Event] = {}
_transport_only_hosts: set[str] = set()
_tasks_lock = threading.Lock()
_suppressed_hosts: dict[str, float] = {}
_suppressed_devices: dict[str, float] = {}
_suppression_lock = threading.Lock()
USBIP_MANUAL_DISCONNECT_SUPPRESS_SECONDS = 300

# Firmware flashing owns the selected physical USB/IP route while the device
# changes ADB/Loader/MaskROM identities.  This pause is deliberately separate
# from manual-disconnect suppression: paused devices remain visible in normal
# device views, but generic disappearance monitoring must not start a second
# attach loop against the same BUSID.
_paused_hosts: dict[str, float] = {}
_paused_devices: dict[str, float] = {}
_pause_lock = threading.Lock()
USBIP_FIRMWARE_RECONNECT_PAUSE_SECONDS = 2 * 60 * 60


def _runtime_usbip_sources() -> dict[str, dict[str, Any]]:
    runtime_config = runtime.config_manager.get_runtime_config() or {}
    assignments = transport_store.load_usbip_assignments(runtime.config_manager)
    canonical = transport_store.derive_local_usbip_sources(
        assignments,
        local_worker_id=_local_worker_id(),
    )
    if "usbip_cluster_assignments" in runtime_config:
        return canonical
    legacy = runtime_config.get("usbip_devices_source", {})
    sources = dict(legacy) if isinstance(legacy, dict) else {}
    sources.update(canonical)
    return sources


def _record_local_usbip_observation(
    attached_busids: Iterable[str],
    *,
    usbip_port_checked: bool = True,
) -> None:
    """Publish local USB/IP probe state to the shared USBIPTransportReconciler."""
    usbip_reconciler.observe_worker(
        _local_worker_id(),
        {
            "attached_busids": [
                str(item or "").strip()
                for item in attached_busids
                if str(item or "").strip()
            ],
            "usbip_port_checked": bool(usbip_port_checked),
        },
    )


def usbip_source_host_for_device(device_id: str) -> str:
    """Return the persisted USB/IP source host for an Android serial."""
    source_info = _known_usbip_sources().get(str(device_id or "").strip()) or {}
    return str(source_info.get("source") or "").strip()


def suppress_usbip_reconnect(
    device_host: str = "",
    device_ids: Iterable[str] = (),
    ttl_seconds: int = USBIP_MANUAL_DISCONNECT_SUPPRESS_SECONDS,
) -> None:
    """Temporarily suppress auto reconnect after an explicit user disconnect."""
    expires_at = time.time() + max(1, ttl_seconds)
    with _suppression_lock:
        if device_host:
            _suppressed_hosts[str(device_host).strip()] = expires_at
        for device_id in device_ids or []:
            if device_id:
                _suppressed_devices[str(device_id).strip()] = expires_at


def clear_usbip_reconnect_suppression(device_host: str = "", device_ids: Iterable[str] = ()) -> None:
    """Clear manual-disconnect suppression when the user explicitly reconnects."""
    with _suppression_lock:
        if device_host:
            _suppressed_hosts.pop(str(device_host).strip(), None)
        for device_id in device_ids or []:
            if device_id:
                _suppressed_devices.pop(str(device_id).strip(), None)


def is_usbip_reconnect_suppressed(device_host: str = "", device_id: str = "") -> bool:
    now = time.time()
    with _suppression_lock:
        for table, key in ((_suppressed_hosts, device_host), (_suppressed_devices, device_id)):
            key = str(key or "").strip()
            if not key:
                continue
            expires_at = table.get(key)
            if expires_at and expires_at > now:
                return True
            if expires_at:
                table.pop(key, None)
    return False


def pause_usbip_reconnect(
    device_host: str = "",
    device_ids: Iterable[str] = (),
    ttl_seconds: int = USBIP_FIRMWARE_RECONNECT_PAUSE_SECONDS,
) -> None:
    """Pause generic reconnect without hiding an owned firmware device."""
    expires_at = time.time() + max(1, ttl_seconds)
    with _pause_lock:
        if device_host:
            _paused_hosts[str(device_host).strip()] = expires_at
        for device_id in device_ids or []:
            if device_id:
                _paused_devices[str(device_id).strip()] = expires_at


def resume_usbip_reconnect(
    device_host: str = "", device_ids: Iterable[str] = (),
) -> None:
    """Release a firmware reconnect pause."""
    with _pause_lock:
        if device_host:
            _paused_hosts.pop(str(device_host).strip(), None)
        for device_id in device_ids or []:
            if device_id:
                _paused_devices.pop(str(device_id).strip(), None)


def is_usbip_reconnect_paused(
    device_host: str = "", device_id: str = "",
) -> bool:
    now = time.time()
    with _pause_lock:
        for table, key in (
            (_paused_hosts, device_host),
            (_paused_devices, device_id),
        ):
            key = str(key or "").strip()
            if not key:
                continue
            expires_at = table.get(key)
            if expires_at and expires_at > now:
                return True
            if expires_at:
                table.pop(key, None)
    return False


def _reconnect_paused_for_devices(
    device_host: str, device_ids: Iterable[str],
) -> bool:
    if is_usbip_reconnect_paused(device_host=device_host):
        return True
    return any(
        is_usbip_reconnect_paused(device_id=device_id)
        for device_id in device_ids or ()
    )


def _resolved_busids_for_devices(device_ids: set[str]) -> list[str]:
    """Resolve assigned physical BUSIDs for the given Android serials.

    Returns [] when no persistent assignment matches so callers can keep
    their whole-host fallback.
    """
    if not device_ids:
        return []
    try:
        routes = resolve_usbip_flash_routes(sorted(device_ids)) or []
    except Exception as exc:
        logger.warning("[USB/IP Reconnect] busid resolution failed: %s", exc)
        return []
    busids: list[str] = []
    for route in routes:
        for busid in route.get("busids") or []:
            busid = str(busid or "").strip()
            if busid and busid not in busids:
                busids.append(busid)
    return busids


def _probe_source_presence_and_refresh_busids(
    device_host: str,
    expected_devices: set[str],
    selected_busids: list[str],
    device_password: str,
) -> tuple[list[str], bool | None]:
    """Query source USB inventory, migrate re-enumerated BUSIDs, and report presence.

    Returns ``(busids, present)`` where ``present`` is:
    - ``True``: source SSH succeeded and at least one target BUSID is present;
    - ``False``: source SSH succeeded and NONE of the target BUSIDs (nor an
      exact serial match) are present on the source host;
    - ``None``: source inventory could not be queried (SSH error/unavailable).
    """
    if not expected_devices or not selected_busids:
        return selected_busids, None
    list_source_devices = getattr(usbip_manager, "list_source_devices", None)
    if not callable(list_source_devices):
        return selected_busids, None
    inventory = list_source_devices(device_host, device_password)
    if not isinstance(inventory, dict) or not inventory.get("success"):
        return selected_busids, None
    source_devices = [
        item for item in inventory.get("devices") or []
        if isinstance(item, dict) and str(item.get("busid") or "").strip()
    ]
    current_busids = {
        str(item.get("busid") or "").strip() for item in source_devices
    }
    missing_busids = [
        busid for busid in selected_busids if busid not in current_busids
    ]
    if not missing_busids:
        return selected_busids, True

    runtime_config = runtime.config_manager.get_runtime_config() or {}
    assignments = runtime_config.get("usbip_cluster_assignments") or {}
    if not isinstance(assignments, dict):
        present = any(busid in current_busids for busid in selected_busids)
        return selected_busids, present
    refreshed = list(selected_busids)
    claimed_new_busids: set[str] = set()
    for old_busid in missing_busids:
        assignment = assignments.get(f"{device_host}|{old_busid}") or {}
        assigned_serials = {
            str(serial or "").strip()
            for serial in assignment.get("device_serials") or []
            if str(serial or "").strip()
        }
        if not assigned_serials or not assigned_serials.issubset(expected_devices):
            continue
        matches = [
            item for item in source_devices
            if str(item.get("serial") or "").strip() in assigned_serials
            and str(item.get("busid") or "").strip() not in claimed_new_busids
        ]
        if len(matches) != 1:
            continue
        source_device = matches[0]
        new_busid = str(source_device.get("busid") or "").strip()
        if new_busid in selected_busids:
            continue
        migrated, error = migrate_local_usbip_busid(
            device_host=device_host,
            old_busid=old_busid,
            new_busid=new_busid,
            expected_serials=assigned_serials,
            source_device=source_device,
        )
        if not migrated:
            logger.warning(
                "[USB/IP Reconnect] BUSID migration refused for %s/%s -> %s: %s",
                device_host, old_busid, new_busid, error,
            )
            continue
        refreshed[refreshed.index(old_busid)] = new_busid
        claimed_new_busids.add(new_busid)
        logger.info(
            "[USB/IP Reconnect] migrated re-enumerated BUSID for %s: %s -> %s (%s)",
            device_host, old_busid, new_busid,
            ", ".join(sorted(assigned_serials)),
        )
    present = any(busid in current_busids for busid in refreshed)
    return refreshed, present


def _refresh_reenumerated_busids(
    device_host: str,
    expected_devices: set[str],
    selected_busids: list[str],
    device_password: str,
) -> list[str]:
    """Replace vanished BUSIDs only when source serial identity is exact."""
    refreshed, _present = _probe_source_presence_and_refresh_busids(
        device_host, expected_devices, selected_busids, device_password,
    )
    return refreshed


def _device_host_has_remote_assignment(
    device_host: str,
    *,
    expected_devices: Iterable[str] | None = None,
) -> bool:
    """Return True if the target source host (or requested devices) is owned by a remote Worker.

    When ``expected_devices`` is supplied, only block local reconnect if one of
    those specific devices is assigned to a remote Worker (or no local
    assignment exists while a remote assignment owns the host). Co-located local
    BUSIDs on the same multi-device source host can still reconnect safely
    because local reconnect scopes strictly to ``selected_busids``.
    """
    target = _normalize_host(device_host)
    if not target:
        return False
    local = _local_worker_id()
    now = time.time()
    wanted = {
        str(item or "").strip()
        for item in (expected_devices or ())
        if str(item or "").strip()
    }
    getter = getattr(runtime.config_manager, "get_runtime_config", None)
    runtime_config = getter() if callable(getter) else {}
    runtime_config = runtime_config or {}
    assignments = runtime_config.get("usbip_cluster_assignments") or {}
    if not isinstance(assignments, dict):
        return False
    has_remote_on_host = False
    has_local_for_wanted = False
    for info in assignments.values():
        if not isinstance(info, dict):
            continue
        status = info.get("status")
        worker_id = str(info.get("worker_id") or "")
        if not worker_id:
            continue
        # "attaching" is transient; ignore stale entries left by a crashed attach.
        if status == "attaching":
            try:
                ts = float(info.get("timestamp") or 0)
            except (TypeError, ValueError):
                ts = 0.0
            if now - ts > 120:
                continue
        if status not in {
            "attaching", "attached", "unknown", "cleanup_required",
        }:
            continue
        candidates = {
            _normalize_host(info.get("device_host")),
            _normalize_host(info.get("source_host")),
        }
        if target not in candidates:
            continue
        assigned_serials = {
            str(serial or "").strip()
            for serial in info.get("device_serials") or []
            if str(serial or "").strip()
        }
        if worker_id == local:
            if wanted and (wanted & assigned_serials):
                has_local_for_wanted = True
            continue
        has_remote_on_host = True
        if not wanted:
            return True
        if wanted & assigned_serials:
            return True
    return has_remote_on_host and not has_local_for_wanted


def trigger_remote_usbip_reconnect(
    device_host: str,
    worker_id: str,
    busids: list[str],
    *,
    reason: str = "remote usbip reconnect",
    timeout_seconds: float = 45.0,
) -> dict[str, Any]:
    """Dispatch a targeted USB/IP reconnect command to a remote Cluster Worker.

    Closes the remote-worker reconnect gap (DT-01) by reusing the cluster
    ``usbip_attach`` command path with explicit ``busids`` scoping.
    """
    clean_host = str(device_host or "").strip()
    clean_worker = str(worker_id or "").strip()
    clean_busids = [str(b or "").strip() for b in (busids or []) if str(b or "").strip()]
    if not clean_host or not clean_worker or not clean_busids:
        return {"success": False, "error": "Invalid remote USB/IP reconnect parameters"}
    if clean_worker == _local_worker_id():
        return {"success": False, "error": "Target worker is local controller"}
    try:
        from foundation.ports.cluster import get_cluster_service

        cluster = get_cluster_service()
    except (AttributeError, RuntimeError):
        return {"success": False, "error": "Cluster service unavailable"}
    if cluster is None or not getattr(cluster, "effective_enabled", False):
        return {"success": False, "error": "Cluster remote dispatch is disabled"}
    if not cluster.has_command_agent(clean_worker):
        return {"success": False, "error": f"Remote worker {clean_worker} is offline"}
    payload = {
        "device_host": clean_host,
        "busids": clean_busids,
        "reconnect": True,
        "reason": reason,
    }
    try:
        result = cluster.dispatch_command(
            clean_worker,
            "usbip_attach",
            payload,
            timeout_seconds=timeout_seconds,
        )
    except Exception as exc:
        logger.warning(
            "[USB/IP Reconnect] remote dispatch failed for %s on %s: %s",
            clean_host,
            clean_worker,
            exc,
        )
        return {"success": False, "error": str(exc)}
    return dict(result) if isinstance(result, dict) else {"success": bool(result)}


def filter_suppressed_usbip_devices(devices: Iterable[str]) -> list[str]:
    """Hide manually disconnected USB/IP serials from generic device views."""
    filtered: list[str] = []
    for device_id in devices or []:
        device_id = str(device_id or "").strip()
        if not device_id:
            continue
        if is_usbip_reconnect_suppressed(device_id=device_id):
            logger.info("[USB/IP] hiding manually disconnected device from generic list: %s", device_id)
            continue
        filtered.append(device_id)
    return filtered


def schedule_usbip_reconnect_for_removed_devices(
    removed_devices: Iterable[str],
    reason: str = "USB/IP device removed",
) -> list[str]:
    """Schedule reconnect for any removed device that has a known USB/IP source."""
    known_sources = _known_usbip_sources()
    scheduled_hosts: list[str] = []
    for device_id in removed_devices or []:
        source_info = known_sources.get(device_id) or {}
        device_host = str(source_info.get("source") or "").strip()
        if not device_host:
            continue
        if is_usbip_reconnect_suppressed(device_host, device_id):
            logger.info(
                "[USB/IP Reconnect] suppressed for %s/%s (%s)",
                device_host,
                device_id,
                reason,
            )
            continue
        if _reconnect_paused_for_devices(device_host, [device_id]):
            logger.info(
                "[USB/IP Reconnect] paused by firmware ownership for %s/%s (%s)",
                device_host,
                device_id,
                reason,
            )
            continue
        _mark_usbip_reconnecting(device_host, [device_id], reason)
        if schedule_usbip_reconnect(
            device_host,
            reason=f"{reason}: {device_id}",
            expected_devices=[device_id],
        ):
            scheduled_hosts.append(device_host)
    return scheduled_hosts


def schedule_usbip_reconnect_for_missing_devices(
    current_devices: Iterable[str],
    reason: str = "USB/IP persisted device missing",
) -> list[str]:
    """Schedule reconnect for persisted USB/IP devices that are not currently online."""
    current_set = set(current_devices or [])
    scheduled_hosts: list[str] = []
    for device_id, source_info in _runtime_usbip_sources().items():
        if device_id in current_set:
            continue
        device_host = str((source_info or {}).get("source") or "").strip()
        if not device_host:
            continue
        if is_usbip_reconnect_suppressed(device_host, device_id):
            logger.info(
                "[USB/IP Reconnect] startup/missing reconnect suppressed for %s/%s (%s)",
                device_host,
                device_id,
                reason,
            )
            continue
        if _reconnect_paused_for_devices(device_host, [device_id]):
            logger.info(
                "[USB/IP Reconnect] startup/missing reconnect paused by firmware "
                "ownership for %s/%s (%s)",
                device_host,
                device_id,
                reason,
            )
            continue
        if schedule_usbip_reconnect(
            device_host,
            reason=f"{reason}: {device_id}",
            expected_devices=[device_id],
        ):
            scheduled_hosts.append(device_host)
    return scheduled_hosts


def schedule_usbip_reconnect(
    device_host: str,
    reason: str = "",
    expected_devices: Iterable[str] = (),
    *,
    accept_transport_only: bool = False,
) -> bool:
    """Start a background reconnect worker for a device host if one is not running.

    ``accept_transport_only`` is reserved for intentional flash-mode changes,
    where RockUSB Loader is valid even though neither ADB nor Fastboot is
    visible. Generic disappearance monitoring keeps waiting for a protocol.
    """
    device_host = str(device_host or "").strip()
    expected_devices = tuple(dict.fromkeys(expected_devices or ()))
    if not device_host:
        return False
    if is_usbip_reconnect_suppressed(device_host):
        logger.info("[USB/IP Reconnect] suppressed for %s (%s)", device_host, reason)
        return False
    if _reconnect_paused_for_devices(device_host, expected_devices):
        logger.info(
            "[USB/IP Reconnect] paused by firmware ownership for %s (%s)",
            device_host,
            reason,
        )
        return False
    if _device_host_has_remote_assignment(device_host):
        logger.info(
            "[USB/IP Reconnect] %s is assigned to a remote Worker, skipping local reconnect (%s)",
            device_host,
            reason,
        )
        return False

    with _tasks_lock:
        if accept_transport_only:
            # A flash-mode request may race the generic ADB removal monitor.
            # Upgrade an already-running task so Loader's protocol-less USB
            # transport is accepted instead of repeatedly detached.
            _transport_only_hosts.add(device_host)
        existing = _tasks.get(device_host)
        if existing and existing.is_alive():
            logger.info("[USB/IP Reconnect] already running for %s", device_host)
            return False

        stop_event = threading.Event()
        worker = start_daemon_thread(
            _reconnect_worker,
            device_host,
            reason,
            stop_event,
            expected_devices,
            name=f"USBIPReconnect-{device_host}",
        )
        _tasks[device_host] = worker
        _stop_events[device_host] = stop_event
        logger.info("[USB/IP Reconnect] scheduled for %s (%s)", device_host, reason)
        return True


def reconcile_observed_usbip_devices(current_devices: Iterable[str]) -> dict[str, list[str]]:
    """Promote reconnecting USB/IP devices when they reappear in ADB output.

    提升前必须验证设备确实经由本机 vhci 导入：``adb devices -l`` 的
    ``usb:X-Y`` 总线路径在 sysfs 下的 realpath 含 ``vhci`` 即导入设备，
    落在真实控制器（如 xHCI）下则是物理直连。物理直连的串号绝不提升，
    且清掉陈旧的 reconnecting 状态，终止重连循环。
    """
    current_set = {str(device_id) for device_id in current_devices or [] if str(device_id)}
    if not current_set:
        return {}

    restored: dict[str, list[str]] = {}
    with runtime.global_state.usbip_states_lock:
        state_items = list(runtime.global_state.usbip_states.items())

    attachment_class = classify_local_usb_attachment(current_set)

    for device_host, state_info in state_items:
        if not isinstance(state_info, dict) or not state_info.get("reconnecting"):
            continue
        expected = {
            str(device_id)
            for device_id in state_info.get("expected_devices", [])
            if str(device_id)
        }
        observed = sorted(expected & current_set)
        if not observed:
            continue
        physical_local = [
            device_id for device_id in observed
            if attachment_class.get(device_id) == "physical"
        ]
        if physical_local:
            logger.warning(
                "[USB/IP Reconnect] %s appears physically attached to the "
                "controller (non-vhci bus); not promoting as USB/IP: %s",
                device_host,
                physical_local,
            )
            if observed and all(
                attachment_class.get(device_id) == "physical"
                for device_id in observed
            ):
                with runtime.global_state.usbip_states_lock:
                    stale_state = runtime.global_state.usbip_states.get(device_host)
                    if isinstance(stale_state, dict) and stale_state.get("reconnecting"):
                        stale_state["reconnecting"] = False
                        stale_state["transport_connected"] = False
                        stale_state["adb_ready"] = False
                        stale_state["reason"] = (
                            "expected devices are physically attached to the "
                            "controller; stale USB/IP assignment suspected"
                        )
            continue
        _record_reconnected_devices(
            device_host,
            observed,
            {
                "transport_connected": True,
                "protocol_status": {
                    "mode": "adb",
                    "adb_ready": observed,
                },
            },
        )
        if expected and expected.issubset(current_set):
            # 所有期望设备已通过 vhci 恢复在线：通知后台重连线程退出，
            # 避免线程在几秒后醒来再次执行 start_usbip() 导致重复 detach/attach 震荡。
            stop_usbip_reconnect_for_host(device_host, timeout=0)
        restored[device_host] = observed

    return restored


def classify_local_usb_attachment(
    serials: Iterable[str],
    *,
    bus_paths: dict[str, str] | None = None,
    sysfs_root: str = "/sys/bus/usb/devices",
) -> dict[str, str]:
    """Classify serials by local USB attachment: ``vhci`` or ``physical``.

    仅返回可判定的串号（``adb devices -l`` 带 ``usb:X-Y`` 且 sysfs 可读）。
    判定不了的串号不出现在结果里，调用方据此回退既有行为（fail-open）。
    ``bus_paths``/``sysfs_root`` 供测试注入。
    """
    wanted = {str(serial or "").strip() for serial in serials or set()}
    wanted.discard("")
    if not wanted:
        return {}
    if bus_paths is None:
        bus_paths = _adb_serial_bus_paths()
    classification: dict[str, str] = {}
    for serial in wanted:
        busid = bus_paths.get(serial)
        if not busid:
            continue
        try:
            real_path = os.path.realpath(os.path.join(sysfs_root, busid))
        except OSError:
            continue
        if not real_path or real_path == os.path.join(sysfs_root, busid):
            # sysfs 路径不存在（设备刚拔出等）：保持不可判定。
            continue
        classification[serial] = "vhci" if "vhci" in real_path.lower() else "physical"
    return classification


def _adb_serial_bus_paths() -> dict[str, str]:
    """Map ADB serial -> local USB bus id (``usb:X-Y``) via ``adb devices -l``."""
    if local_adb_suppressed():
        return {}
    try:
        result = run_checked_command(["adb", "devices", "-l"], timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    bus_paths: dict[str, str] = {}
    for line in (result.stdout or "").splitlines():
        parts = line.split()
        if len(parts) < 3 or parts[1] != "device":
            continue
        for token in parts[2:]:
            if token.startswith("usb:"):
                bus_paths[parts[0]] = token[4:].strip()
                break
    return bus_paths


def stop_usbip_reconnect_tasks(timeout: float = 5) -> None:
    with _tasks_lock:
        tasks = list(_tasks.items())
        for stop_event in _stop_events.values():
            stop_event.set()

    deadline = time.monotonic() + max(0, timeout)
    for _, task in tasks:
        remaining = max(0, deadline - time.monotonic())
        task.join(timeout=remaining)

    with _tasks_lock:
        for host, task in list(_tasks.items()):
            if not task.is_alive():
                _tasks.pop(host, None)
                _stop_events.pop(host, None)
                _transport_only_hosts.discard(host)


def is_usbip_reconnect_running(device_host: str) -> bool:
    """Return True when a background reconnect worker is alive for ``device_host``."""
    device_host = str(device_host or "").strip()
    if not device_host:
        return False
    with _tasks_lock:
        task = _tasks.get(device_host)
        return bool(task and task.is_alive())


def stop_usbip_reconnect_for_host(device_host: str, timeout: float = 5) -> None:
    """Stop an in-flight reconnect worker for a single host."""
    device_host = str(device_host or "").strip()
    if not device_host:
        return
    with _tasks_lock:
        task = _tasks.get(device_host)
        stop_event = _stop_events.get(device_host)
        if stop_event:
            stop_event.set()

    if task and task is not threading.current_thread():
        task.join(timeout=max(0, timeout))

    with _tasks_lock:
        current = _tasks.get(device_host)
        if current is task and (not task or not task.is_alive()):
            _tasks.pop(device_host, None)
            _stop_events.pop(device_host, None)
            _transport_only_hosts.discard(device_host)


def _reconnect_worker(
    device_host: str,
    reason: str = "",
    stop_event: threading.Event | None = None,
    expected_devices: Iterable[str] = (),
):
    stop_event = stop_event or threading.Event()
    expected_set = {str(device_id) for device_id in expected_devices or [] if str(device_id)}
    consecutive_source_missing = 0
    first_source_missing_at: float | None = None
    try:
        for attempt in range(1, USBIP_RECONNECT_ATTEMPTS + 1):
            if stop_event.is_set():
                return
            if _reconnect_paused_for_devices(device_host, expected_set):
                logger.info(
                    "[USB/IP Reconnect] stopped by firmware ownership for %s",
                    device_host,
                )
                return
            if attempt > 1 and stop_event.wait(USBIP_RECONNECT_INTERVAL_SECONDS):
                return
            if has_blocked_adb_process():
                logger.warning(
                    "[USB/IP Reconnect] paused for %s because local adb is blocked in kernel state",
                    device_host,
                )
                # ADB can be transiently blocked while the USB gadget is
                # disappearing. Keep the scheduled task alive so the new
                # Fastboot/Loader identity can be bound on the next attempt.
                continue

            config = runtime.config_manager.load_config(force_reload=True)
            logger.info(
                "[USB/IP Reconnect] attempt %s/%s for %s (%s)",
                attempt,
                USBIP_RECONNECT_ATTEMPTS,
                device_host,
                reason,
            )
            if is_usbip_reconnect_suppressed(device_host):
                logger.info("[USB/IP Reconnect] stopped by manual disconnect suppression for %s", device_host)
                return
            if _reconnect_paused_for_devices(device_host, expected_set):
                logger.info(
                    "[USB/IP Reconnect] stopped by firmware ownership for %s",
                    device_host,
                )
                return
            if stop_event.is_set():
                return
            if _device_host_has_remote_assignment(
                device_host, expected_devices=expected_set or None,
            ):
                logger.info(
                    "[USB/IP Reconnect] stopping for %s, its devices were reassigned to a remote Worker",
                    device_host,
                )
                return
            existing_transport = probe_existing_local_usbip_transport(
                device_host, expected_set, config,
                local_worker_id=_local_worker_id(),
            )
            if existing_transport:
                device_list = existing_transport.get("device_list") or []
                _record_reconnected_devices(device_host, device_list, existing_transport)
                logger.info(
                    "[USB/IP Reconnect] preserving existing transport for %s, protocol=%s devices=%s",
                    device_host,
                    (existing_transport.get("protocol_status") or {}).get("mode", "unknown"),
                    device_list,
                )
                return

            device_password = find_device_host_password(device_host, config) or config.get("device_pswd", "")
            if not device_password:
                logger.warning("[USB/IP Reconnect] no SSH credential for %s", device_host)
                return
            with _tasks_lock:
                accept_transport_only = device_host in _transport_only_hosts
            start_kwargs = (
                {"allow_transport_only": True}
                if accept_transport_only
                else {}
            )
            # 定向重连：按已分配的物理 BUSID 限定作用范围，避免同一
            # Windows 主机上其他设备的传输被连带 detach/attach。只要调用方
            # 指定了期望设备，就不允许退化为整主机发现；缺失分配记录需要
            # 用户重新选择设备建立映射，不能拿同主机其他设备冒险兜底。
            selected_busids = _resolved_busids_for_devices(expected_set)
            if selected_busids:
                selected_busids, source_present = _probe_source_presence_and_refresh_busids(
                    device_host,
                    expected_set,
                    selected_busids,
                    device_password,
                )
                if source_present is True:
                    consecutive_source_missing = 0
                    first_source_missing_at = None
                elif source_present is False and not accept_transport_only:
                    consecutive_source_missing += 1
                    now_mono = time.monotonic()
                    if first_source_missing_at is None:
                        first_source_missing_at = now_mono
                    elapsed_missing = now_mono - first_source_missing_at
                    if (
                        consecutive_source_missing >= USBIP_RECONNECT_PHYSICAL_UNPLUG_CHECKS
                        and elapsed_missing >= USBIP_RECONNECT_PHYSICAL_UNPLUG_MIN_SECONDS
                    ):
                        _mark_usbip_physically_unplugged(
                            device_host,
                            expected_set,
                            selected_busids,
                            reason=reason,
                        )
                        logger.warning(
                            "[USB/IP Reconnect] device appears physically unplugged on %s "
                            "(busids=%s absent for %d checks / %.1fs), stopping auto-reconnect",
                            device_host,
                            selected_busids,
                            consecutive_source_missing,
                            elapsed_missing,
                        )
                        return
                    logger.info(
                        "[USB/IP Reconnect] target busids %s absent on reachable source %s "
                        "(%d/%d, %.1fs), skipping attach and waiting",
                        selected_busids,
                        device_host,
                        consecutive_source_missing,
                        USBIP_RECONNECT_PHYSICAL_UNPLUG_CHECKS,
                        elapsed_missing,
                    )
                    continue
                start_kwargs["selected_busids"] = selected_busids
            elif expected_set:
                detail = (
                    "missing persistent BUSID assignment for "
                    + ", ".join(sorted(expected_set))
                )
                _mark_usbip_reconnecting(
                    device_host, expected_set, f"{reason}; {detail}",
                )
                logger.error(
                    "[USB/IP Reconnect] refusing whole-host fallback for %s: %s",
                    device_host, detail,
                )
                return
            # 与 HTTP API 共用同一 operation gate：后台重连也是一次
            # transport mutation，不能绕开跨线程/跨进程的 owner 判定，
            # 否则可能与用户点击 Connect 对同一 source 并发 stop/restart。
            if not usbip_operation_gate.try_acquire(device_host, owner="reconnect"):
                logger.info(
                    "[USB/IP Reconnect] operation gate held for %s, retry next attempt",
                    device_host,
                )
                continue
            try:
                result = usbip_manager.start_usbip(
                    device_host,
                    device_password,
                    **start_kwargs,
                )
            finally:
                usbip_operation_gate.release(device_host)
            if (
                is_usbip_reconnect_suppressed(device_host)
                or _reconnect_paused_for_devices(device_host, expected_set)
                or stop_event.is_set()
            ):
                logger.info(
                    "[USB/IP Reconnect] result ignored after reconnect was "
                    "stopped or paused for %s",
                    device_host,
                )
                return
            device_list = result.get("device_list") or []
            if result.get("success") and result.get("transport_connected", True):
                if device_list and _usbip_devices_stable(
                    device_host,
                    device_list,
                    expected_set,
                    stop_event,
                ):
                    _record_reconnected_devices(device_host, device_list, result)
                    logger.info(
                        "[USB/IP Reconnect] success for %s, devices=%s",
                        device_host,
                        device_list,
                    )
                    return
                if not device_list:
                    protocol_mode = (result.get("protocol_status") or {}).get("mode", "unknown")
                    with _tasks_lock:
                        accept_transport_only = device_host in _transport_only_hosts
                    # RockUSB Loader has no ADB/Fastboot protocol endpoint, so
                    # an attached transport with an unknown protocol is a valid
                    # flash-ready state. Retrying here would detach the active
                    # vhci port and can interrupt upgrade_tool mid-burn.
                    if protocol_mode != "unknown" or accept_transport_only:
                        _record_reconnected_devices(device_host, [], result)
                        logger.info(
                            "[USB/IP Reconnect] transport restored for %s, protocol=%s",
                            device_host,
                            protocol_mode,
                        )
                        return
                    _mark_usbip_reconnecting(
                        device_host,
                        expected_set,
                        f"{reason}; protocol={protocol_mode}",
                    )
                    logger.info(
                        "[USB/IP Reconnect] transport attached but protocol not visible for %s, continue waiting",
                        device_host,
                    )

            logger.info(
                "[USB/IP Reconnect] not ready for %s: success=%s devices=%s error=%s",
                device_host,
                result.get("success"),
                device_list,
                result.get("error") or result.get("message"),
            )

        logger.error("[USB/IP Reconnect] exhausted attempts for %s", device_host)
    finally:
        with _tasks_lock:
            current = _tasks.get(device_host)
            if current is threading.current_thread():
                _tasks.pop(device_host, None)
                _stop_events.pop(device_host, None)
                _transport_only_hosts.discard(device_host)


def _usbip_devices_stable(
    device_host: str,
    device_list: Iterable[str],
    expected_devices: set[str],
    stop_event: threading.Event,
) -> bool:
    """Return True only after USB/IP ADB devices stay visible for consecutive checks."""
    observed = {str(device_id) for device_id in device_list or [] if str(device_id)}
    if expected_devices and not expected_devices.issubset(observed):
        logger.info(
            "[USB/IP Reconnect] expected devices not all returned for %s: expected=%s observed=%s",
            device_host,
            sorted(expected_devices),
            sorted(observed),
        )
        return False

    for check_index in range(USBIP_RECONNECT_STABLE_CHECKS):
        if stop_event.is_set():
            return False
        if check_index and stop_event.wait(USBIP_RECONNECT_STABLE_INTERVAL_SECONDS):
            return False
        if has_blocked_adb_process():
            logger.warning(
                "[USB/IP Reconnect] stable check paused for %s because local adb is blocked",
                device_host,
            )
            return False
        current = set(device_manager.get_connected_devices(force_refresh=True))
        if not observed.issubset(current):
            logger.info(
                "[USB/IP Reconnect] devices not stable for %s: expected_online=%s current=%s",
                device_host,
                sorted(observed),
                sorted(current),
            )
            return False
    return True


def _record_reconnected_devices(
    device_host: str,
    device_list: list[str],
    result: dict[str, Any] | None = None,
):
    now = time.time()
    with runtime.global_state.usbip_states_lock:
        runtime.global_state.usbip_states[device_host] = {
            "connected": True,
            "timestamp": now,
            "transport_connected": bool((result or {}).get("transport_connected", True)),
            "adb_ready": bool(device_list),
            "reconnecting": False,
            "protocol_status": (result or {}).get("protocol_status") or {},
        }

    with runtime.global_state.usbip_devices_source_lock:
        for device_id in device_list:
            runtime.global_state.usbip_devices_source[device_id] = {
                "source": device_host,
                "timestamp": now,
            }

    _invalidate_device_cache()

    try:
        if not update_usbip_source_records(updates={
            device_id: {"source": device_host, "timestamp": now}
            for device_id in device_list
        }):
            logger.warning("[USB/IP Reconnect] failed to persist sources for %s", device_host)
    except Exception as exc:
        logger.warning("[USB/IP Reconnect] failed to persist sources: %s", exc)


def _mark_usbip_reconnecting(
    device_host: str,
    expected_devices: Iterable[str],
    reason: str = "",
) -> None:
    now = time.time()
    with runtime.global_state.usbip_states_lock:
        runtime.global_state.usbip_states[device_host] = {
            "connected": True,
            "timestamp": now,
            "transport_connected": False,
            "adb_ready": False,
            "reconnecting": True,
            "expected_devices": list(dict.fromkeys(
                str(device_id)
                for device_id in expected_devices or []
                if str(device_id)
            )),
            "reason": reason,
            "protocol_status": {"mode": "reconnecting"},
        }


def _mark_usbip_physically_unplugged(
    device_host: str,
    expected_devices: Iterable[str],
    missing_busids: Iterable[str] = (),
    reason: str = "",
) -> None:
    now = time.time()
    expected = list(dict.fromkeys(
        str(device_id)
        for device_id in expected_devices or []
        if str(device_id)
    ))
    busids = list(dict.fromkeys(
        str(busid)
        for busid in missing_busids or []
        if str(busid)
    ))
    detail = "设备在来源主机已物理拔出，已停止自动重连"
    if reason:
        detail = f"{detail}（{reason}）"
    with runtime.global_state.usbip_states_lock:
        runtime.global_state.usbip_states[device_host] = {
            "connected": False,
            "timestamp": now,
            "transport_connected": False,
            "adb_ready": False,
            "reconnecting": False,
            "physically_unplugged": True,
            "expected_devices": expected,
            "missing_busids": busids,
            "reason": detail,
            "protocol_status": {"mode": "physically_unplugged"},
        }
    _invalidate_device_cache()
