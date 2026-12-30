"""Devices router - device management APIs."""

import asyncio
import logging
from typing import Annotated

from fastapi import APIRouter, Body, Query, Request
from fastapi.responses import JSONResponse

from foundation.web.errors import handle_api_errors
from foundation.web.responses import error_response, success_response

from . import reconnect, runtime
from .bootloader_api import (
    check_bootloader_status as check_bootloader_status,
)
from .bootloader_api import (
    get_device_info as get_device_info,
)
from .bootloader_api import (
    lock_bootloader as lock_bootloader,
)
from .bootloader_api import (
    router as bootloader_router,
)
from .bootloader_api import (
    unlock_bootloader as unlock_bootloader,
)
from .debug.api import router as debug_router
from .deployment.api import router as deployment_router
from .inventory.management import local_unresponsive_inventory, local_usb_only_inventory
from .management_api import _prune_inactive_usbip_sources, known_usbip_sources
from .manager import device_manager
from .operations.api import (
    connect_wifi as connect_wifi,
)
from .operations.api import (
    reboot_devices as reboot_devices,
)
from .operations.api import (
    router as operations_router,
)
from .screens_api import show_device_screens as show_device_screens
from .support import AsyncSSHConnection, device_fencing_owner_id, device_lock_manager, get_or_create_user_state
from .ui_control_api import router as ui_control_router


logger = logging.getLogger(__name__)

router = APIRouter()


def _help_or_continue(help: bool, method: str, path: str):
    return runtime.help_or_continue(help, method, path)


def _api_success(data=None, message="操作成功"):
    return success_response(data=data, message=message)


def _api_error(message, status_code=500, **extra_fields):
    return error_response(message, status_code=status_code, **extra_fields)


async def _scan_connected_inventory(force_refresh: bool, cached_inventory: list[dict]) -> list[dict]:
    """Read device protocols without joining account or lease state."""
    adb_devices, fastboot_devices = await asyncio.gather(
        asyncio.to_thread(
            device_manager.get_connected_devices,
            force_refresh,
        ),
        asyncio.to_thread(
            device_manager.get_fastboot_devices,
        ),
    )
    if adb_devices:
        try:
            from foundation.adb.proxy import imported_device_for_serial
        except ImportError:
            imported_device_for_serial = None
        inventory = []
        for device_id in adb_devices:
            proxy_source = (
                imported_device_for_serial(device_id)
                if imported_device_for_serial
                else None
            )
            observed = {
                "device_id": device_id,
                "status": "online",
                "protocol": "adb",
                "transport": "adb_proxy" if proxy_source else "local_usb",
            }
            if proxy_source:
                observed.update({
                    "adb_proxy_source_worker_id": proxy_source[
                        "source_worker_id"
                    ],
                    "adb_proxy_source_address": proxy_source[
                        "source_address"
                    ],
                    "adb_proxy_source_serial": proxy_source["source_serial"],
                })
            inventory.append(observed)
    elif cached_inventory:
        logger.warning("[Device] ADB scan returned no devices; cached devices require confirmation")
        inventory = [{**item, "status": "unknown", "stale": True} for item in cached_inventory]
    else:
        inventory = []

    # 同一序列号从 ADB 切到 Fastboot 时以本次 Fastboot 状态为准。
    inventory_by_id = {item["device_id"]: item for item in inventory}
    for device_id in fastboot_devices:
        inventory_by_id[device_id] = {
            "device_id": device_id,
            "status": "fastboot",
            "protocol": "fastboot",
            "transport": "local_usb",
        }

    # Rockchip Loader/MaskROM 设备：烧写失败后设备停留在烧写模式，
    # 对 adb/fastboot 不可见；并入列表以便重新选中直接烧写。
    try:
        loader_devices = await asyncio.to_thread(
            device_manager.get_rockusb_loader_devices,
            set(inventory_by_id),
        )
    except Exception:
        logger.warning("[Device] rockusb loader scan failed", exc_info=True)
        loader_devices = []
    for device_id in loader_devices:
        if device_id in inventory_by_id:
            continue
        inventory_by_id[device_id] = {
            "device_id": device_id,
            "status": "loader",
            "protocol": "rockusb-loader",
            "transport": "local_usb",
        }

    # 统一 sysfs 烧写态覆盖（Loader / 无序列号 MaskROM）：
    # 硬件按键进入 Loader/MaskROM 时 adb server 可能残留幽灵条目，sysfs 中明确
    # 的 VID 2207 烧写态描述符是更底层的物理真相，优先覆盖旧的 ADB online 状态。
    try:
        sysfs_entries = await asyncio.to_thread(
            device_manager.get_local_usb_sysfs_devices,
            set(),
        )
    except Exception:
        sysfs_entries = []
    for entry in sysfs_entries:
        state = str(entry.get("state") or "").strip().lower()
        if state not in {"rockusb-loader", "rockusb-maskrom"}:
            continue
        device_id = str(entry.get("serial") or "").strip()
        if not device_id:
            continue
        inventory_by_id[device_id] = {
            "device_id": device_id,
            "status": "maskrom" if state == "rockusb-maskrom" else "loader",
            "protocol": state,
            "transport": "local_usb",
        }
    return list(inventory_by_id.values())


@router.get("/api/devices/list")
@handle_api_errors
async def get_connected_devices(
    request: Request,
    help: Annotated[bool, Query()] = False,
    force_refresh: Annotated[bool, Query()] = False,
    source: Annotated[str, Query()] = "auto",
):
    """Get all connected device list (same as adb devices)."""
    resp = _help_or_continue(help, "GET", "/api/devices/list")
    if resp:
        return resp

    if force_refresh:
        logger.info("设备列表刷新: source=%s, force_refresh=%s", source, force_refresh)

    # Track user access
    client_id = runtime.get_client_id_from_request(request)
    get_or_create_user_state(client_id)

    cache = runtime.global_state.device_cache
    await cache.get_or_load_async(
        None,
        lambda: _scan_connected_inventory(force_refresh, cache.get(None, allow_expired=True) or []),
        refresh=force_refresh,
    )
    usb_only_inventory, unresponsive_inventory = await asyncio.gather(
        asyncio.to_thread(local_usb_only_inventory),
        asyncio.to_thread(local_unresponsive_inventory),
    )
    snapshot = cache.get(None, allow_expired=True)
    inventory = snapshot or []

    # A fresh owning-Worker USB-only observation must supersede an old ADB
    # label. Fastboot/Loader remain explicit modes rather than HID candidates.
    from foundation.devices.usb_classification import (
        PROTOCOL_STATE_FASTBOOT,
        PROTOCOL_STATE_ROCKUSB_LOADER,
        PROTOCOL_STATE_ROCKUSB_MASKROM,
        normalize_protocol_state,
    )

    explicit_boot_modes = {
        PROTOCOL_STATE_FASTBOOT,
        PROTOCOL_STATE_ROCKUSB_LOADER,
        PROTOCOL_STATE_ROCKUSB_MASKROM,
    }
    by_id = {item['device_id']: item for item in inventory}
    for serial, observed in usb_only_inventory.items():
        previous = by_id.get(serial, {})
        if normalize_protocol_state(previous.get('status')) not in explicit_boot_modes:
            by_id[serial] = dict(observed)
    # 心跳权威的 unresponsive（adb 幽灵传输）同样覆盖本机字面扫描：
    # 烧写后停 loader 的设备 adb server 里残留 device 态条目，本机扫描
    # 会标 online → 测试页「ADB 已连接」误导选机（66df75a34ebde4a4）。
    for serial, observed in unresponsive_inventory.items():
        previous = by_id.get(serial, {})
        if normalize_protocol_state(previous.get('status')) not in explicit_boot_modes:
            by_id[serial] = dict(observed)
    inventory = list(by_id.values())
    if snapshot is not None and any(item.get("stale") or item.get("protocol") == "usb_only" for item in inventory):
        cache.replace(None, snapshot, inventory, ttl_seconds=0)

    adb_devices = [
        item["device_id"]
        for item in inventory
        if item.get("protocol") == "adb" and item.get("status") == "online"
    ]
    await asyncio.to_thread(reconnect.reconcile_observed_usbip_devices, adb_devices)
    visible_ids = reconnect.filter_suppressed_usbip_devices(
        item["device_id"] for item in inventory
    )
    inventory_by_id = {item["device_id"]: item for item in inventory}
    devices = [device_id for device_id in visible_ids if device_id in inventory_by_id]

    # 保留断线设备来源，供 USB/IP 自动重连使用。
    devices_with_status = []

    # 设备 -> 所属分组 id 列表（按当前用户读取其 per-user 分组）
    from features.users import (
        build_device_group_map,
        current_username_for_request,
        load_device_groups,
    )
    group_map = build_device_group_map(
        load_device_groups(current_username_for_request(request))
    )

    usbip_sources = await asyncio.to_thread(
        _prune_inactive_usbip_sources,
        devices,
        known_usbip_sources(),
        runtime.config_manager.load_config()
        if hasattr(runtime.config_manager, "load_config")
        else {},
    )

    for device_id in devices:
        observed = inventory_by_id[device_id]
        device_info = {
            "device_id": device_id,
            "status": observed.get("status") or "online",
            "protocol": observed.get("protocol") or "adb",
            "transport": observed.get("transport") or "local_usb",
            "locked": False,
        }
        if observed.get("stale"):
            device_info["stale"] = True
        for key in (
            "adb_proxy_source_worker_id",
            "adb_proxy_source_address",
            "adb_proxy_source_serial",
        ):
            if observed.get(key):
                device_info[key] = observed[key]

        # 所属分组（仅内存查表，不增加网络往返）
        device_info["groups"] = group_map.get(device_id, [])

        lock_status = device_lock_manager.get_lock_status(device_id)

        if lock_status:
            device_info["locked"] = True
            device_info["locked_by"] = lock_status["locked_by"]
            device_info["locked_username"] = lock_status.get("username", "")
            device_info["locked_client_id"] = lock_status.get("client_id", "")
            device_info["locked_by_self"] = (
                lock_status.get("client_id") == device_fencing_owner_id(request)
            )
            device_info["locked_at"] = lock_status["locked_at"]
        else:
            device_info["locked_by"] = ""
            device_info["locked_username"] = ""
            device_info["locked_client_id"] = ""
            device_info["locked_by_self"] = False

        if device_id in usbip_sources:
            source = usbip_sources[device_id]
            device_info["source"] = source.get("source", "")
            device_info["is_usbip"] = True

        devices_with_status.append(device_info)

    return JSONResponse(content=devices_with_status)


router.include_router(bootloader_router)
router.include_router(operations_router)
router.include_router(ui_control_router)
router.include_router(deployment_router)
router.include_router(debug_router)

# AOA 工作台（user build 烧写后重新打开 USB 调试，ADR 0022）。
from .aoa.api import router as aoa_router  # noqa: E402


router.include_router(aoa_router)


# 自动分组可用的属性维度 -> get_device_info 返回的 base_info 键
_AUTO_GROUP_KEYS = {
    "model": "model",
    "android_version": "android_version",
    "soc": "soc_model",
    "worker": "worker_id",
}


@router.post("/api/device-groups/auto")
@handle_api_errors
async def auto_group_devices(request: Request, req: dict = Body(default={})):
    """按设备属性（model / android_version / soc / worker）一键生成分组定义（per-user）。

    结果写回当前用户的 device_groups（变成可再手动微调的持久分组），并返回新分组列表。
    分组名称由公共工厂生成，自动归组规则单独存储，ID 保持原格式。
    """
    from features.auth import require_human_principal_when_auth_required
    from features.users import (
        build_automatic_device_group,
        cluster_device_properties,
        current_username_for_request,
        enforce_exclusive_device_group,
        load_device_groups,
        normalize_device_groups,
        save_device_groups,
        soc_series,
    )

    require_human_principal_when_auth_required(request)

    dim = (req.get("by") or "").strip()
    info_key = _AUTO_GROUP_KEYS.get(dim)
    if dim != "worker" and not info_key:
        return _api_error(
            "by 必须是 model/android_version/soc/worker", status_code=400
        )

    # worker 维度：用集群设备池确定每台设备归属的主机，不需要 SSH 读属性
    if dim == "worker":
        value_to_devices: dict[str, list[str]] = {}
        from foundation.ports.cluster import get_local_worker_id

        local_worker_id = get_local_worker_id()
        # 本地设备：用裸 serial（与 /api/devices/management 返回的 device_id 一致）
        local_devices = await asyncio.to_thread(device_manager.get_connected_devices)
        for device_id in local_devices:
            value_to_devices.setdefault(local_worker_id, []).append(device_id)
        # 远端 Worker 设备：用集群命名空间 ID（worker-id:serial）及友好主机名
        for device_id, properties in cluster_device_properties().items():
            source_host = properties.get("source_host") or "unknown"
            value_to_devices.setdefault(source_host, []).append(device_id)
        worker_names: dict[str, str] = {}
        # Worker 友好名称来自集群服务，不可用时退回 worker ID。
        from foundation.ports.cluster import get_cluster_service

        try:
            for worker in get_cluster_service().list_workers():
                worker_names[worker["id"]] = worker.get("name") or worker["id"]
        except (RuntimeError, AttributeError, KeyError):
            pass
        # Controller 使用统一 Worker ID，避免设备分组继续显示 user@host 旧名称。
        worker_names[local_worker_id] = local_worker_id
        # 重写本地 Worker 的 key；远端项已经使用友好主机名。
        _named = {}
        for wid, devs in value_to_devices.items():
            _named.setdefault(worker_names.get(wid, wid), []).extend(devs)
        value_to_devices = _named
        if not value_to_devices:
            return _api_success({"groups": []}, "当前无在线设备")
    else:
        # 当前在线设备（实时查询设备管理器，非缓存）
        raw_devices = await asyncio.to_thread(device_manager.get_connected_devices)
        # 收集每台设备的属性值
        value_to_devices = {}
        if raw_devices:
            # 在事件循环外获取池化的 SSH 连接。
            # See docs/architecture/adr/0004-ssh-execution-boundary.md.
            async with AsyncSSHConnection() as ssh:
                for device_id in raw_devices:
                    base_info = await asyncio.to_thread(
                        device_manager.get_device_info, device_id, ssh
                    )
                    value = str(base_info.get(info_key) or "未知").strip() or "未知"
                    if dim == "soc":
                        value = soc_series(value)
                    value_to_devices.setdefault(value, []).append(device_id)

        # 集群设备属性由 Worker 心跳上报，无需从 Controller SSH 到远端主机。
        for device_id, properties in cluster_device_properties().items():
            value = str(properties.get(info_key) or "未知").strip() or "未知"
            if dim == "soc":
                value = soc_series(value)
            value_to_devices.setdefault(value, []).append(device_id)
        if not value_to_devices:
            return _api_success({"groups": []}, "当前无在线设备")

    username = current_username_for_request(request)
    existing_groups = load_device_groups(username)
    # 去掉所有旧的自动分组（不限维度），保留用户手建分组
    kept = [
        g for g in existing_groups
        if not str(g.get("id", "")).startswith("auto_")
    ]

    new_groups = list(kept)
    for value, devs in value_to_devices.items():
        group = build_automatic_device_group(dim, value, devs)
        gid = group["id"]
        # 保留原有 ID 冲突处理，不改变设备归属。
        if any(g["id"] == gid for g in new_groups):
            group["id"] = f"{gid}_{devs[0][:4]}"
        new_groups.append(group)

    # 规整一次（补 color、去重 device_ids、followed 默认 False）
    new_groups = normalize_device_groups(new_groups)
    # 互斥语义：自动分出的组之间互斥（同一设备只进一个 auto 组），也从手建组抢回设备
    for g in new_groups:
        if g["id"].startswith(f"auto_{dim}_"):
            enforce_exclusive_device_group(new_groups, g["id"], g["device_ids"])
    if not save_device_groups(username, new_groups):
        return _api_error("保存设备分组失败", status_code=503)

    return _api_success({"groups": new_groups}, f"已自动生成 {len(value_to_devices)} 个分组")
