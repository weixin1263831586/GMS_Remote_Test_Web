"""USB/IP cluster assignment 状态存储层。

从 ``integrations_api.py`` 抽出的第一块 service(模块拆分债务收敛):
围绕 ``runtime_config["usbip_cluster_assignments"]`` 的读写原语——
加载/保存/清理 stale unknown/serial 回填/detach 标记/generation 分配。

路由(``integrations_api``)只编排;assignment 一致性规则集中在这里,
后续 transport 状态机(DISCOVERED→BOUND→ATTACHED→ADB_ONLINE)演进时
以本模块为唯一存储入口。
"""

from __future__ import annotations

import contextlib
import time

from foundation.ports.cluster import get_local_worker_id

from .. import runtime
from ..transport import store as transport_store
from .manager import usbip_manager
from .persistence import (
    persist_local_usbip_sources,
    usbip_assignment_lock,
)


def load_usbip_assignments() -> dict[str, dict]:
    """读取当前集群 assignment 快照(浅拷贝,调用方修改不影响存储)。"""
    return transport_store.load_usbip_assignments(runtime.config_manager)


def save_usbip_assignments(assignments: dict[str, dict]) -> bool:
    """持久化 assignment 快照并联动失效受影响来源主机的枚举缓存。"""
    saved = transport_store.save_usbip_assignments(runtime.config_manager, assignments)
    if saved:
        with contextlib.suppress(Exception):
            from ..inventory.host import invalidate_host_inventory_cache

            hosts = {
                str(item.get("device_host") or "").strip()
                for item in (assignments or {}).values()
                if isinstance(item, dict) and str(item.get("device_host") or "").strip()
            }
            if hosts:
                for host in hosts:
                    invalidate_host_inventory_cache(host)
            else:
                invalidate_host_inventory_cache()
    return saved


def usbip_assignment_key(device_host: str, busid: str) -> str:
    return f"{device_host}|{busid}"


def next_transport_generation(assignments: dict[str, dict]) -> int:
    """generation 单调递增:毫秒时间戳与现有最大值+1 的较大者。"""
    return transport_store.next_transport_generation(assignments)


def prune_stale_legacy_usbip_sources() -> list[str]:
    """Prune legacy ``usbip_devices_source`` entries absent from active assignments.

    Also reconciles in-memory caches against canonical assignments so local
    device routing immediately reflects removed or detached entries even after
    ``save_usbip_assignments`` has already cleaned persisted legacy keys.
    """
    local_worker_id = get_local_worker_id()
    pruned = transport_store.prune_legacy_usbip_sources(
        runtime.config_manager,
        local_worker_id=local_worker_id,
    )
    canonical = transport_store.derive_local_usbip_sources(
        load_usbip_assignments(),
        local_worker_id=local_worker_id,
    )
    evicted = set(pruned)
    global_state = getattr(runtime, "global_state", None)
    if global_state is not None:
        with global_state.usbip_devices_source_lock:
            stale_mem = [
                serial
                for serial in list(global_state.usbip_devices_source)
                if serial not in canonical
            ]
            for serial in stale_mem:
                global_state.usbip_devices_source.pop(serial, None)
            evicted.update(stale_mem)
    device_sources = getattr(usbip_manager, "device_sources", None)
    if isinstance(device_sources, dict):
        for serial in list(device_sources):
            if serial not in canonical or serial in evicted:
                with contextlib.suppress(Exception):
                    device_sources.pop(serial, None)
    return sorted(evicted)


def prune_stale_unknown_usbip_assignments(
    device_host: str,
    current_busids: set[str],
) -> list[str]:
    """Remove degraded assignments whose Windows BUSID no longer exists."""
    with usbip_assignment_lock:
        assignments = load_usbip_assignments()
        stale_keys = [
            key
            for key, item in assignments.items()
            if str(item.get("device_host") or "") == device_host
            and str(item.get("status") or "") == "unknown"
            and str(item.get("busid") or "") not in current_busids
        ]
        if stale_keys:
            for key in stale_keys:
                assignments.pop(key, None)
            save_usbip_assignments(assignments)
    if stale_keys:
        prune_stale_legacy_usbip_sources()
    return stale_keys


def reconcile_usbip_assignment_serials(
    device_host: str,
    source_devices: list[dict],
    source_os: str = "",
) -> bool:
    """Backfill assignment serials from the authoritative source busid list."""
    serial_by_busid = {
        str(item.get("busid") or ""): str(item.get("serial") or "").strip()
        for item in source_devices
        if str(item.get("busid") or "") and str(item.get("serial") or "").strip()
    }
    if not serial_by_busid:
        return False

    resolved_os = str(source_os or "").strip()
    local_serials: list[str] = []
    changed = False
    with usbip_assignment_lock:
        assignments = load_usbip_assignments()
        for key, assignment in assignments.items():
            if str(assignment.get("device_host") or "") != device_host:
                continue
            serial = serial_by_busid.get(str(assignment.get("busid") or ""))
            if not serial:
                continue
            updated = {**assignment, "device_serials": [serial]}
            if resolved_os and not str(assignment.get("source_os") or "").strip():
                updated["source_os"] = resolved_os
            if updated != assignment:
                assignments[key] = updated
                changed = True
            if str(assignment.get("worker_id") or "") == get_local_worker_id():
                local_serials.append(serial)
        if changed:
            save_usbip_assignments(assignments)
    persist_local_usbip_sources(device_host, local_serials, source_os=resolved_os)
    return changed


def mark_usbip_detach_unknown(
    device_host: str,
    busids: list[str],
    worker_id: str,
    generation: int,
) -> None:
    """Detach 中途失败:把对应 assignment 标记为 unknown 等待 reconcile。

    以 (worker_id, generation) 做 CAS——旧 worker 的迟到 detach 失败
    不得覆盖新一代 assignment 状态。
    """
    with usbip_assignment_lock:
        assignments = load_usbip_assignments()
        for busid in busids:
            key = usbip_assignment_key(device_host, busid)
            current = assignments.get(key) or {}
            if (
                current.get("worker_id") == worker_id
                and int(current.get("generation") or 0) == generation
            ):
                current.update({"status": "unknown", "timestamp": time.time()})
                assignments[key] = current
        save_usbip_assignments(assignments)
