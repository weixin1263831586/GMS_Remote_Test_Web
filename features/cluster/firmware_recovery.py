"""Freeze the human-selected recovery profile before firmware is dispatched."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from starlette.exceptions import HTTPException
from starlette.requests import Request

from features.auth import principal_actor_id, principal_owner_id, require_human_principal
from features.devices import profile_store, usbip_source_host_for_device
from foundation.aoa.hid_mode import profile_hid_options
from foundation.aoa.profile import commands_digest, parse_profile_commands
from foundation.aoa.recovery_policy import (
    check_worker_aoa_base_capabilities,
    check_worker_aoa_profile_capabilities,
    extract_device_aoa_context,
    firmware_compatibility,
    require_recovery_scene,
    require_verified_recovery,
    target_firmware_context,
)
from foundation.ports.cluster import (
    ClusterServiceContract,
    FirmwareRecoveryResult,
    FrozenFirmwareRecovery,
    PreparedFirmwareRecovery,
    worker_record,
)
from foundation.web.error_model import ApiError


if TYPE_CHECKING:  # the repository contract stays cluster-internal
    from .repository import ClusterRepository


logger = logging.getLogger(__name__)


def preflight_firmware_recovery(
    request: Request, cluster: ClusterServiceContract, worker_id: str, devices: list[str],
    profile_id: str, boot_wait_seconds: int | str = 60,
) -> dict[str, Any]:
    """Read-only readiness check before any upload, claim or firmware command."""
    worker_id = worker_id or cluster.config.local_worker_id
    if not worker_id:
        raise ApiError.dependency_unavailable("本机 Worker 尚未配置，无法核对 AOA 恢复条件")
    if worker_id != cluster.config.local_worker_id:
        worker = worker_record(cluster, worker_id) or {}
        if worker.get("status") not in {"online", "busy", "draining"}:
            raise ApiError.conflict("目标 Worker 不在线，请刷新设备清单后重试")
    try:
        snapshot = freeze_firmware_recovery(request, cluster.repository, worker_id, devices, profile_id, boot_wait_seconds)
    except ApiError as exc:
        raise ApiError(exc.code, exc.message, details={"stage": "aoa_preflight", "profile_id": profile_id},
            next_actions=({"action": "edit_aoa_profile", "profile_id": profile_id, "page": "devices", "view": "aoa"},
                          {"action": "disable_aoa_recovery", "label": "关闭自动 AOA，仅烧写固件"})) from exc
    return {"success": True, "ready": True, "worker_id": worker_id,
            "profile_id": snapshot["profile_id"], "profile_name": snapshot["profile_name"],
            "profile_revision": snapshot["profile_revision"],
            "expected_firmware_sha256": (snapshot.get("firmware_compatibility") or {}).get("sha256", ""),
            "mapping_policy": snapshot["mapping_options"]["aoa_mapping_policy"]}


def freeze_firmware_recovery(
    request: Request, repository: ClusterRepository, worker_id: str, devices: list[str],
    profile_id: str, boot_wait_seconds: int | str = 60, *, stage: str = "firmware_wizard",
) -> FrozenFirmwareRecovery | None:
    if not profile_id:
        return None
    try:
        require_human_principal(request)
    except HTTPException as exc:
        if exc.status_code != 403:
            raise
        raise ApiError.forbidden("烧写后 AOA 恢复需要人工管理员会话，固件审批不包含 UI 操作") from exc
    if not devices:
        raise ApiError.invalid_semantics("启用烧写后 AOA 恢复时，请至少选择一台设备")
    try:
        wait = int(boot_wait_seconds)
        if (isinstance(boot_wait_seconds, bool) or not isinstance(boot_wait_seconds, (str, int))
                or not 0 <= wait <= 600):
            raise ValueError()
    except (TypeError, ValueError) as exc:
        raise ApiError.invalid_semantics("AOA 启动等待必须是 0..600 秒的整数") from exc
    worker = repository.get_worker(worker_id) or {}
    caps = worker.get("capabilities") or {}
    base_cap_error = check_worker_aoa_base_capabilities(
        caps, require_firmware_recovery=True, locale="zh",
    )
    if base_cap_error:
        raise ApiError.conflict(base_cap_error)
    profile = next((p for p in profile_store().list_profiles(principal_owner_id(request), False)
                    if p["id"] == profile_id), None)
    if not profile:
        raise ApiError.not_found("当前账号中未找到所选 AOA 配置，请刷新后重试")
    commands = list(profile["commands"])
    try:
        parse_profile_commands(commands)
        require_recovery_scene(profile.get("metadata") or {}, commands, stage)
        options = profile_hid_options(profile.get("metadata"))
    except ValueError as exc:
        raise ApiError.invalid_semantics(str(exc)) from exc
    per_cmd_error = check_worker_aoa_profile_capabilities(
        caps, hid_options=(options,), locale="zh",
    )
    if per_cmd_error:
        raise ApiError.conflict(per_cmd_error)
    from features.devices import replay_mapping_options

    def _freeze_one(target_device: str) -> tuple[dict[str, Any], dict[str, Any]]:
        device = repository.resolve_worker_device(worker_id, target_device)
        port = str(((device or {}).get("properties") or {}).get("usb") or "")
        if not device or not port or device.get("transport") == "adb_proxy":
            raise ApiError.conflict(f"AOA 恢复需要目标 Worker 的本地 USB 设备和已确认的物理端口（{target_device}）")
        if usbip_source_host_for_device(device["serial"]):
            raise ApiError.conflict(f"USB/IP 源端烧写暂不支持自动接续 AOA（{device['serial']}）；请取消勾选或使用 Worker 本地 USB")
        context = extract_device_aoa_context(device)
        try:
            context = target_firmware_context(profile.get("metadata") or {}, commands, context)
            mappings = replay_mapping_options(profile.get("metadata") or {}, context,
                principal_owner_id(request), options["aoa_hid_touch_mode"], commands=commands)
            require_verified_recovery(commands, mappings, profile.get("metadata") or {})
        except (ValueError, TypeError) as exc:
            raise ApiError.invalid_semantics(f"[{device['serial']}] {exc}") from exc
        if mappings["aoa_mapping_policy"] == "unsupported":
            raise ApiError.conflict(f"目标设备 {device['serial']} 显示/固件环境未匹配已验证标定，请重新采集目标环境后再烧写")
        mapping_cap_error = check_worker_aoa_profile_capabilities(
            caps, mappings=(mappings,), locale="zh",
        )
        if mapping_cap_error:
            raise ApiError.conflict(mapping_cap_error)
        if mappings.get("aoa_semantic_plan"):
            if len(devices) > 1:
                raise ApiError.conflict(
                    "多设备并行烧写暂不支持语义观测型 AOA 配置，请改用标定坐标型 AOA 配置或单设备执行"
                )
            from foundation.aoa.semantics import require_capture_capability

            try:
                require_capture_capability(mappings, caps, device["serial"], port)
            except ValueError as exc:
                raise ApiError.conflict(str(exc)) from exc
        snap = {
            "profile_id": profile["id"], "profile_name": profile["name"],
            "profile_revision": profile.get("revision", ""),
            "commands": commands,
            "commands_sha256": commands_digest(commands),
            "metadata": profile.get("metadata") or {},
            "wait_adb_seconds": max(1, int(profile.get("wait_adb_seconds") or 60)),
            "boot_wait_seconds": wait, "usb_port_path": port,
            # 标定记录随快照冻结（ADR 0026 流程：userdebug 标定 → 刷 user
            # build → 匹配标定记录 → AOA HID 恢复）：烧写后设备无 ADB,无法
            # 现场查询环境,必须在刷前把已验证 TouchMapping 一并冻结进快照。
            # 无匹配记录时显式标记 unverified,回放结果不得当作已验证坐标。
            "target_context": context,
            "firmware_compatibility": firmware_compatibility(profile.get("metadata") or {}, commands),
            "mapping_options": mappings,
            "touch_mapping": mappings.get("aoa_touch_mapping"),
        }
        return device, snap

    if len(devices) == 1:
        _, single_snapshot = _freeze_one(devices[0])
        return single_snapshot

    per_device: dict[str, dict[str, Any]] = {}
    first_snap: dict[str, Any] | None = None
    for target_device in devices:
        device, snap = _freeze_one(target_device)
        per_device[device["id"]] = snap
        if first_snap is None:
            first_snap = snap
    assert first_snap is not None
    return {
        "batch": True,
        "per_device": per_device,
        "profile_id": first_snap["profile_id"],
        "profile_name": first_snap["profile_name"],
        "profile_revision": first_snap["profile_revision"],
        "commands": first_snap["commands"],
        "commands_sha256": first_snap["commands_sha256"],
        "metadata": first_snap["metadata"],
        "wait_adb_seconds": first_snap["wait_adb_seconds"],
        "boot_wait_seconds": wait,
        "firmware_compatibility": first_snap["firmware_compatibility"],
        "mapping_options": first_snap["mapping_options"],
    }


def _port_claim_conflict(
    aliases: list[dict[str, Any]], conflicts: list[dict[str, Any]],
) -> ApiError:
    """Explain which physical USB port alias blocked the recovery claim.

    An isolated ``review_required`` lease from an earlier operation on the same
    physical port never expires on its own, so the conflict must name the port
    and tell the operator to review-release instead of retrying. Only claim
    state leaves the transaction: never the holder's account id or username.
    """
    ports = sorted({
        key.split("@usb:", 1)[1]
        for key in (str(item.get("device_key") or "") for item in aliases)
        if "@usb:" in key
    })
    held = [row for row in conflicts if isinstance(row, dict)]
    isolated = [
        row for row in held if str(row.get("status") or "") == "review_required"
    ]
    blocked = [
        {
            "device_key": str(row.get("device_key") or ""),
            "status": str(row.get("status") or ""),
            "source_type": str(row.get("source_type") or ""),
        }
        for row in held
    ]
    port_label = "、".join(f"@usb:{port}" for port in ports) or "USB 端口"
    target = f"目标 {port_label}" if ports else port_label
    if isolated:
        message = (
            f"{target} 存在隔离待审核的旧占用，固件无法锁定该端口；"
            "请管理员核对旧操作已退出后审核释放"
        )
        action = "在设备管理中核对旧操作已退出后审核释放隔离租约，再重新烧写"
    else:
        message = f"{target} 已被其他操作占用"
        action = "等待占用该 USB 端口的操作结束或取消后重新烧写"
    logger.warning(
        "[Firmware] recovery port claim conflict ports=%s blocked=%s",
        ports, blocked,
    )
    return ApiError.conflict(
        message,
        details={
            "reason": "firmware_port_claim_conflict",
            "usb_ports": ports,
            "blocked_claims": blocked,
        },
        next_actions=({"action": action},),
    )


def prepare_local_firmware_recovery(
    request: Request, client_id: str, devices: list[str],
    profile_id: str, boot_wait_seconds: int | str = 60, *, source_id: str,
) -> PreparedFirmwareRecovery | None:
    if not profile_id:
        return None
    from foundation.ports.cluster import get_cluster_service as service

    cluster = service()
    repository, worker_id = cluster.repository, cluster.config.local_worker_id
    snapshot = freeze_firmware_recovery(
        request, repository, worker_id, devices, profile_id, boot_wait_seconds)
    from .device_operations.execution import release_current_operation_claim

    single = len(devices) == 1
    device_ids: list[str] = []
    all_tokens: list[dict[str, Any]] = []
    per_device_tokens: dict[str, list[dict[str, Any]]] = {}
    acquired_extras: list[tuple[str, str, list[dict[str, Any]]]] = []
    first_claim_id = ""
    try:
        for target_device in devices:
            device = repository.resolve_worker_device(worker_id, target_device)
            claim = repository.claims.active_claim(device["id"])
            if not claim or claim["source_id"] != source_id or claim["owner_id"] != client_id:
                msg = (
                    "固件设备锁已变化，请刷新设备后重试"
                    if single
                    else f"固件设备锁已变化（{target_device}），请刷新设备后重试"
                )
                raise ApiError.conflict(msg)
            if not first_claim_id:
                first_claim_id = claim["id"]
            # Extend this exact burn's claim to its physical port and aliases. Generic
            # device actions still cannot borrow another operation's firmware claim.
            extra_source = f"firmware-aoa:{claim['id']}"
            aliases = [
                item for item in repository.alias_claim_targets(worker_id, device["id"])
                if item["device_key"] != device["id"]
            ]
            acquired, extra = repository.claims.acquire(
                aliases, owner_id=client_id, username=claim["username"], source_type="firmware",
                source_id=extra_source, ttl_seconds=3600, parent_claim=claim, task_id=claim["task_id"],
            )
            if not acquired:
                raise _port_claim_conflict(aliases, extra)
            records = [claim, *extra]
            tokens = repository.claim_fencing_tokens(records, claim["id"])
            alias_tokens = [t for t in tokens if str(t.get("device_id") or "") != device["id"]]
            acquired_extras.append((device["id"], extra_source, alias_tokens))
            device_ids.append(device["id"])
            per_device_tokens[device["id"]] = tokens
            all_tokens.extend(tokens)
    except Exception:
        for _dev_id, extra_source, alias_tokens in acquired_extras:
            if alias_tokens:
                release_current_operation_claim(
                    repository,
                    {"claim_source_id": extra_source, "release_claim_fences": alias_tokens},
                )
        raise

    if single:
        return {
            "worker_id": worker_id,
            "device_id": device_ids[0],
            "snapshot": snapshot,
            "owner_id": principal_owner_id(request),
            "actor_id": principal_actor_id(request),
            "claim_source_id": source_id,
            "extra_claim_source_id": acquired_extras[0][1],
            "lease_tokens": all_tokens,
            "operation_id": f"firmware-aoa:{first_claim_id}",
        }

    return {
        "batch": True,
        "worker_id": worker_id,
        "device_id": device_ids[0],
        "devices": device_ids,
        "snapshot": snapshot,
        "owner_id": principal_owner_id(request),
        "actor_id": principal_actor_id(request),
        "claim_source_id": source_id,
        "extra_claim_sources": acquired_extras,
        "per_device_lease_tokens": per_device_tokens,
        "lease_tokens": all_tokens,
        "operation_id": f"firmware-aoa-batch:{first_claim_id}",
    }


def release_local_firmware_recovery(
    prepared: PreparedFirmwareRecovery | None,
    *,
    exclude_devices: set[str] | None = None,
) -> None:
    """Release this burn's port aliases only while those leases are still current.

    The original firmware claim stays. A later claim that reused the alias
    source keeps the port. Payloads that never recorded an alias token do
    not fall back to releasing every active row of that source.
    """
    if not prepared:
        return
    from foundation.ports.cluster import get_cluster_service as service

    from .device_operations.execution import release_current_operation_claim

    excluded = {str(dev).split(":", 1)[-1] for dev in (exclude_devices or ()) if dev}
    if prepared.get("batch"):
        for entry in prepared.get("extra_claim_sources") or []:
            if len(entry) == 3:
                dev_id, extra_source, alias_tokens = entry
                if excluded and str(dev_id).split(":", 1)[-1] in excluded:
                    continue
            else:
                extra_source, alias_tokens = entry
            if extra_source and alias_tokens:
                release_current_operation_claim(
                    service().repository,
                    {"claim_source_id": extra_source, "release_claim_fences": alias_tokens},
                )
        return
    device_id = str(prepared.get("device_id") or "")
    if excluded and device_id.split(":", 1)[-1] in excluded:
        return
    source = str(prepared.get("extra_claim_source_id") or "")
    tokens = [
        token for token in (prepared.get("lease_tokens") or [])
        if isinstance(token, dict) and str(token.get("device_id") or "") != device_id
    ]
    if not source or not tokens:
        return
    release_current_operation_claim(
        service().repository,
        {"claim_source_id": source, "release_claim_fences": tokens},
    )


def validate_local_firmware_recovery(prepared: PreparedFirmwareRecovery | None) -> None:
    if prepared:
        from foundation.ports.cluster import get_cluster_service as service

        from .device_operations.api import validate_local_firmware_identity
        from .device_operations.execution import fenced_local_payload

        try:
            fenced_local_payload(service().repository, prepared)
        except RuntimeError as exc:
            raise ApiError.conflict(str(exc)) from exc
        if prepared.get("batch"):
            per_device = (prepared.get("snapshot") or {}).get("per_device") or {}
            for dev_id in prepared.get("devices") or []:
                sub = per_device.get(dev_id) or {}
                validate_local_firmware_identity(dev_id, str(sub.get("usb_port_path") or ""))
            return
        validate_local_firmware_identity(prepared["device_id"], prepared["snapshot"]["usb_port_path"])


def refresh_post_burn_inventory(repository: ClusterRepository, worker_id: str) -> None:
    """烧写恢复完成后立即把本机设备清单写入库存（best-effort）。

    真实 agent 守护进程的下一个周期心跳（默认 15s）之前，库存还停留在
    accessory 窗口的 usb_only；完成触发的设备列表刷新会拿到旧快照。
    本函数让 Controller 主机烧写结束后库存立即可用。探测器经
    local_bridge 同宿主桥；
    刷新失败只告警，绝不影响烧写/恢复结果。
    """
    from . import local_bridge

    try:
        devices = local_bridge._probe_devices()
        repository.refresh_worker_devices(worker_id, devices)
    except Exception:
        logger.warning("post-burn inventory refresh failed", exc_info=True)


async def run_local_firmware_recovery(
    prepared: PreparedFirmwareRecovery,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    *,
    target_devices: list[str] | None = None,
) -> FirmwareRecoveryResult:
    """Continue the frozen burn claim, with a durable receipt before HID input."""
    from foundation.ports.cluster import get_cluster_service as service

    from .device_operations.api import execute_local_firmware_aoa
    from .device_operations.execution import execute_local_operation, fenced_local_payload, request_digest

    repository = service().repository
    snapshot = prepared["snapshot"]
    effective_snapshot = snapshot
    if prepared.get("batch"):
        from foundation.aoa.calibration import mapping_options as _mapping_options

        all_devices = list(prepared.get("devices") or [])
        if target_devices is not None:
            allowed_serials = {str(dev).split(":", 1)[-1] for dev in target_devices if dev}
            selected_devices = [
                dev for dev in all_devices
                if dev in target_devices or str(dev).split(":", 1)[-1] in allowed_serials
            ]
        else:
            selected_devices = all_devices
        if not selected_devices:
            return {
                "success": False,
                "command_id": "",
                "result": {"success": False, "results": {}},
                "error": "无烧写成功设备，跳过 AOA 恢复",
                "replay_completed": False,
                "reconcile_required": False,
                "reconcile_devices": [],
            }
        per_device_opts: dict[str, dict[str, Any]] = {}
        for dev_id, sub in (snapshot.get("per_device") or {}).items():
            if dev_id not in selected_devices:
                continue
            sub_hid = profile_hid_options(sub.get("metadata"))
            sub_map = _mapping_options({**sub_hid, **(sub.get("mapping_options") or {})})
            per_device_opts[dev_id] = {
                "aoa_commands": sub["commands"],
                "usb_port_path": sub["usb_port_path"],
                **sub_hid,
                **sub_map,
                "wait_adb_seconds": sub["wait_adb_seconds"],
                "aoa_metadata": sub.get("metadata") or {},
                "post_flash_recovery": sub,
            }
        per_tokens = prepared.get("per_device_lease_tokens") or {}
        selected_tokens = (
            [tok for dev_id in selected_devices for tok in (per_tokens.get(dev_id) or [])]
            if per_tokens
            else list(prepared.get("lease_tokens") or [])
        ) or list(prepared.get("lease_tokens") or [])
        if len(selected_devices) == 1:
            only_id = selected_devices[0]
            only_sub = (snapshot.get("per_device") or {}).get(only_id) or snapshot
            effective_snapshot = only_sub
            payload = {
                "action": "aoa_sequence",
                "devices": [only_id],
                **profile_hid_options(only_sub.get("metadata")),
                "aoa_commands": only_sub["commands"],
                "usb_port_path": only_sub["usb_port_path"],
                "wait_adb_seconds": only_sub["wait_adb_seconds"],
                "post_flash_recovery": only_sub,
                "lease_tokens": selected_tokens,
                "owner_id": prepared["owner_id"],
                "release_claim_on_terminal": False,
                "claim_source_id": prepared["claim_source_id"],
            }
        else:
            payload = {
                "action": "aoa_sequence",
                "devices": selected_devices,
                **profile_hid_options(snapshot.get("metadata")),
                "aoa_commands": snapshot["commands"],
                "wait_adb_seconds": snapshot["wait_adb_seconds"],
                "post_flash_recovery": snapshot,
                "per_device_options": per_device_opts,
                "lease_tokens": selected_tokens,
                "owner_id": prepared["owner_id"],
                "release_claim_on_terminal": False,
                "claim_source_id": prepared["claim_source_id"],
            }
    else:
        payload = {"action": "aoa_sequence", "devices": [prepared["device_id"]],
                   **profile_hid_options(snapshot.get("metadata")),
                   "aoa_commands": snapshot["commands"], "usb_port_path": snapshot["usb_port_path"],
                   "wait_adb_seconds": snapshot["wait_adb_seconds"],
                   "post_flash_recovery": snapshot, "lease_tokens": prepared["lease_tokens"],
                   "owner_id": prepared["owner_id"], "release_claim_on_terminal": False,
                   "claim_source_id": prepared["claim_source_id"]}
    # 冻结在快照里的标定记录（可能为 None）：Worker 端 None → 按 unverified
    # 估算执行并在结果里如实标记；记录存在 → 坐标经映射动态转换。
    from foundation.aoa.calibration import mapping_options

    payload.update(mapping_options({**payload, **(effective_snapshot.get("mapping_options") or {})}))
    from features.devices import validate_owned_semantic

    validate_owned_semantic(payload, prepared["owner_id"])
    fenced_local_payload(repository, payload)
    payload["request_sha256"] = request_digest(
        prepared["worker_id"], payload["devices"], payload, prepared["owner_id"])
    command = repository.create_command({
        "worker_id": prepared["worker_id"], "command_type": "device_action",
        "operation_id": prepared["operation_id"], "initial_status": "accepted",
        "actor_id": prepared["actor_id"], "payload": payload})
    try:
        started = repository.start_local_command(command["id"])
    except Exception:
        # SQLite busy 等：UPDATE 未生效，命令无人认领，走下方兜底。
        started = False
    if started:
        def execute(*args, **kwargs):
            original = kwargs.get("progress_event_callback")

            def report(event):
                if original:
                    original(event)
                if on_event:
                    on_event(event)

            return execute_local_firmware_aoa(*args, **{**kwargs, "progress_event_callback": report})

        await asyncio.to_thread(execute_local_operation, repository, command, execute)
    elif (repository.get_command(command["id"]) or {}).get("status") == "accepted":
        # 仍停留 accepted 且本进程未认领 = 派发失败（无人会执行它）：
        # 烧写已完成，显式置 failed 供 reconcile，不得让请求卡在 accepted。
        # burn claim 归烧写请求的 finally 管，此处不释放。
        repository.ack_command(prepared["worker_id"], command["id"], {
            "status": "failed",
            "result": {"success": False, "reconcile_required": True},
            "error": "local AOA recovery dispatch failed; firmware already flashed, "
                     "replay the AOA recovery separately (reconcile required)",
        })
    current = repository.get_command(command["id"]) or {}
    result = current.get("result") or {}
    success = (current.get("status") == "completed" and result.get("success") is True
               and result.get("adb_recovered") is True)
    from foundation.aoa.recovery_policy import recovery_failure_reason
    from foundation.net.remote_execution import device_result_unconfirmed

    await asyncio.to_thread(
        refresh_post_burn_inventory, repository, prepared["worker_id"])
    reconcile_required = (not success) and (
        device_result_unconfirmed(result) or result.get("native_mode_restored") is False
    )
    return {"success": success, "command_id": command["id"], "result": result,
            "error": "" if success else recovery_failure_reason(result, current.get("error") or ""),
            "replay_completed": result.get("replay_completed") is True,
            "reconcile_required": reconcile_required,
            "reconcile_devices": list(result.get("reconcile_devices") or [])}


def freeze_manual_gsi_recovery(request, repository, worker_id, device_id, profile_id, boot_wait_seconds, gki):
    """Bind manual GSI recovery to a preceding full-image Worker receipt."""
    if not profile_id:
        return None
    if (repository.get_worker(worker_id) or {}).get("capabilities", {}).get("manual_gsi_aoa_v1") is not True:
        raise ApiError.conflict("目标 Worker 尚不支持 GSI 自动恢复，请升级 Worker")
    snapshot = freeze_firmware_recovery(
        request, repository, worker_id, [device_id], profile_id, boot_wait_seconds, stage="gsi_launcher",
    )
    from foundation.aoa.recovery_policy import partition_recovery_compatibility

    declaration = partition_recovery_compatibility(snapshot["metadata"], snapshot["commands"])
    if not declaration:
        return {**snapshot, "gsi_compatibility": None}
    command = repository.latest_image_command(worker_id, device_id) or {}
    evidence = (command.get("result") or {}).get("base_image_evidence") or {}
    if (command.get("command_type") != "flash_firmware" or command.get("status") != "completed"
            or repository.command_owner(command["id"]) != principal_owner_id(request)
            or (command.get("result") or {}).get("success") is not True
            or evidence.get("sha256") != declaration["base_sha256"]
            or evidence.get("usb_port_path") != snapshot["usb_port_path"]
            or evidence.get("serial") != device_id.split(":", 1)[-1]
            or not evidence.get("fingerprint") or declaration["gki"] != gki
            or (command.get("payload") or {}).get("sha256") != evidence["sha256"]):
        raise ApiError.conflict("缺少同设备、同账号且匹配的基础固件烧写回执；请先通过 Worker 完整烧写并恢复 ADB，或使用 ATS")
    return {**snapshot, "gsi_compatibility": declaration,
            "base_image_evidence": evidence, "base_command_id": command["id"]}
