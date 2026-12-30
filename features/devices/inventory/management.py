"""Read the Controller Worker's recent inventory without synchronous device probes."""

from __future__ import annotations

from typing import Any

from foundation.devices.execution_channel import is_local_execution_channel
from foundation.observability.timestamps import elapsed_seconds
from foundation.ports import cluster as cluster_port
from foundation.ports.cluster import worker_devices, worker_record

from .. import runtime
from ..support import devices_display_name_resolver


def aliased_device_claims(device_ids: list[str], worker_id: str = "") -> dict[str, dict[str, Any]]:
    """Claim fenced to each device, including the aliases its acquisition owns.

    A device whose own claim key is free can still be isolated for review
    through the USB-port row or the ADB Proxy source row that the same
    acquisition claimed. The cluster answers with the canonical alias set for
    the whole page in one call, so this never resolves by serial matching and
    never issues one lookup per device. The raw claim row is returned keyed by
    serial; callers project the fields they publish.
    """
    serials = [str(serial or "").strip() for serial in device_ids if str(serial or "").strip()]
    if not serials:
        return {}
    try:
        cluster = cluster_port.get_cluster_service()
        worker_id = worker_id or cluster.config.local_worker_id
        claims = cluster_port.device_claim_aliases(
            cluster, worker_id, [f"{worker_id}:{serial}" for serial in serials],
        )
    except (RuntimeError, AttributeError, TypeError, ValueError):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for serial in serials:
        rows = [row for row in claims.get(f"{worker_id}:{serial}") or [] if isinstance(row, dict)]
        if not rows:
            continue
        # An isolated alias outranks an active one: it needs the reviewer, and
        # it also blocks the next acquisition.
        result[serial] = next(
            (row for row in rows if row.get("status") == "review_required"),
            rows[0],
        )
    return result


def claim_alias_for_review(
    device_id: str, lease_id: str, generation: int,
) -> dict[str, Any] | None:
    """Return the isolated alias claim this device still owns right now.

    The reviewer selected one claim id and generation, as the management page
    listed them. It must still be ``review_required`` and still be a physical
    alias of this device, so a stale record cannot release a successor.
    """
    serial = str(device_id or "").strip().partition(":")[2] or str(device_id or "").strip()
    claim = aliased_device_claims([serial]).get(serial)
    if not claim or claim.get("status") != "review_required":
        return None
    if str(claim.get("id") or "") != str(lease_id):
        return None
    try:
        current_generation = int(claim.get("generation"))
    except (TypeError, ValueError):
        return None
    if current_generation != int(generation):
        return None
    return claim


def merged_lock_view(
    direct: dict[str, Any] | None, claim: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Combine a device's own lock with the claim covering its physical aliases.

    An isolated lock always wins because it is the state that blocks the next
    acquisition and needs the reviewer: the device's own row first, then an
    isolated alias. Otherwise the device's own lock is authoritative, and only a
    device without one falls back to its alias claim.
    """
    if direct is not None and direct.get("status") == "review_required":
        return direct
    if claim is not None and claim.get("status") == "review_required":
        return management_lock_view(claim)
    if direct is not None:
        return direct
    return management_lock_view(claim) if claim else None


def management_lock_view(claim: dict[str, Any]) -> dict[str, Any]:
    """Project one claim into the lock fields the device management page shows."""
    owner_id = str(claim.get("owner_id") or "")
    username = devices_display_name_resolver(owner_id, str(claim.get("username") or ""))
    return {
        "device_id": str(claim.get("device_key") or "").partition(":")[2],
        "client_id": owner_id,
        "username": username,
        "locked_by": username,
        "timestamp": str(claim.get("acquired_at") or ""),
        "source_id": str(claim.get("source_id") or ""),
        "source_type": str(claim.get("source_type") or ""),
        "lease_id": str(claim.get("id") or ""),
        "generation": claim.get("generation") or 0,
        "status": str(claim.get("status") or ""),
    }


def local_management_inventory() -> tuple[list[str], dict, dict, str] | None:
    """None means unavailable or empty; callers fall back to live probes.

    非空且新鲜的心跳清单是权威快照（跳过本机探针）；空清单不可当
    权威——Worker 侧 adb 抖动或清单尚未上报会误报“无设备”，此时
    返回 None 让调用方回退本机实时探针。
    """
    try:
        cluster = cluster_port.get_cluster_service()
        worker_id = cluster.config.local_worker_id
        worker = worker_record(cluster, worker_id)
        if not worker or worker.get('status') not in {'online', 'busy', 'draining'}:
            return None
        observed_at = worker.get('last_heartbeat_at') or ''
        age = elapsed_seconds(observed_at)
        if age is None or not 0 <= age <= cluster.offline_seconds:
            return None
        inventory = worker_devices(cluster, worker_id)
    except (RuntimeError, AttributeError, TypeError, ValueError):
        return None

    devices, properties, protocols = [], {}, {}
    for item in inventory:
        serial = str(item.get('serial') or '')
        if (not serial or item.get('worker_id') != worker_id
                or item.get('state') in {'offline', 'unknown', 'unauthorized'}):
            continue
        devices.append(serial)
        props = item.get('properties') or {}
        properties[serial] = {key: props.get(key) or '' for key in (
            'model', 'android_version', 'battery_level', 'soc_model',
        )}
        properties[serial]['serial_no'] = serial
        if props.get('aoa_context'):
            properties[serial]['aoa_context'] = props['aoa_context']
        state = str(item.get('state') or '').lower()
        # 保留 fastboot/loader/maskrom/usb_only/unresponsive 状态，避免误报为 ADB 在线。
        if state in {'rockusb-maskrom', 'maskrom'}:
            protocols[serial] = 'rockusb-maskrom'
        elif state in {'loader', 'rockusb-loader', 'rockusb'}:
            protocols[serial] = 'rockusb-loader'
        elif state in {'fastboot', 'usb_only', 'unresponsive'}:
            protocols[serial] = state
        else:
            protocols[serial] = 'adb'
    if not devices:
        return None
    return devices, properties, protocols, observed_at


def local_usb_only_inventory() -> dict[str, dict]:
    """Use the owning Worker's USB-only facts, never another execution host's USB.

    配置读取走 devices runtime 注入的 ``config_manager``，按能力降级：
    ``get_ubuntu_host``（生产 ConfigManager，含兜底）→ ``load_config``
    → ``get_runtime_config``。任何配置异常都按 "非 owning Worker" 处理
    返回空：本函数位于设备列表主路径（api.get_connected_devices），
    不得让辅助 inventory 拖垮整条接口。
    """
    config_manager = runtime.get_runtime().config_manager
    if config_manager is None:
        return {}
    try:
        host_reader = getattr(config_manager, "get_ubuntu_host", None)
        if callable(host_reader):
            ubuntu_host = host_reader()
        elif hasattr(config_manager, "load_config"):
            ubuntu_host = str((config_manager.load_config() or {}).get("ubuntu_host", "") or "")
        else:
            ubuntu_host = str((config_manager.get_runtime_config() or {}).get("ubuntu_host", "") or "")
        if not is_local_execution_channel(host=ubuntu_host):
            return {}
    except Exception:
        return {}
    snapshot = local_management_inventory()
    if snapshot is None:
        return {}
    devices, _properties, protocols, _observed = snapshot
    return {serial: {'device_id': serial, 'status': 'usb_only', 'protocol': 'usb_only',
                     'transport': 'local_usb'}
            for serial in devices if protocols.get(serial) == 'usb_only'}


def local_unresponsive_inventory() -> dict[str, dict]:
    """Owning Worker 的 adb 幽灵传输清单（心跳权威，替代本机字面 adb）。

    本机 ``adb devices`` 的 device 态来自 server 缓存：设备烧写后重枚举进
    loader 时条目残留但 I/O 全死，本机扫描会照字面把它标成 online，
    测试页随之显示「ADB 已连接」。Worker 的 liveness 探测已把它标为
    unresponsive——这里把该权威事实交给设备列表主路径做覆盖。
    """
    snapshot = local_management_inventory()
    if snapshot is None:
        return {}
    devices, _properties, protocols, _observed = snapshot
    return {serial: {'device_id': serial, 'status': 'unresponsive',
                     'protocol': 'unresponsive', 'transport': 'local_usb'}
            for serial in devices if protocols.get(serial) == 'unresponsive'}
