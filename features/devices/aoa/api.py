"""AOA 工作台 API：Profile CRUD + probe/run-profile/recover-adb。

挂载在 devices 路由（features/cluster/api.py 聚合注册）：
- ``POST /api/devices/aoa/profiles``             创建 Profile
- ``GET  /api/devices/aoa/profiles``             列出当前账号 Profile
- ``PUT  /api/devices/aoa/profiles/{id}``        更新
- ``DELETE /api/devices/aoa/profiles/{id}``      删除
- ``POST /api/devices/aoa/probe``                检测设备 AOAv2 能力
- ``POST /api/devices/aoa/recover``              执行 Profile 并等待 ADB 恢复

执行统一走既有 device_action 通道（aoa_probe/aoa_sequence 已在
DeviceActionSpec 登记）：复用设备租约/claim/审计，不新建执行通道
（ADR 0022：继续使用已有设备租约）。
"""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect

from features.auth import (
    principal_actor_id,
    principal_owner_id,
    require_elevated_admin,
    require_human_principal,
    validate_websocket_request,
)
from foundation.aoa import profile as aoa_profile
from foundation.aoa.calibration import TouchMapping
from foundation.aoa.hid_mode import profile_hid_options
from foundation.config.private import atomic_write_json
from foundation.ports import cluster as cluster_port
from foundation.ports.cluster import device_claims, get_local_worker_id
from foundation.web.error_model import ApiError

from .. import scrcpy_stream
from ..operations.claims import acquire_device_operation_claim, release_device_operation_claim
from .calibrations import calibration_store
from .certifications import certification_store
from .mapping_service import replay_mapping_options, semantic_options, trusted_target_context
from .service import profile_store


logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/devices/aoa")

_EXAMPLES_DIR = Path(__file__).resolve().parents[3] / "configs" / "examples" / "aoa"
_SAFE_EXAMPLE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _export_profile_to_examples(profile: dict[str, Any]) -> str:
    """Export an AOA profile JSON into configs/examples/aoa/<name>.json."""
    raw_name = str(profile.get("name") or "").strip()
    safe_stem = _SAFE_EXAMPLE_NAME_RE.sub("_", raw_name).strip("._-")
    if not safe_stem:
        raise ApiError.malformed_request("配置名称不包含可用于文件名的字符")
    _EXAMPLES_DIR.mkdir(parents=True, exist_ok=True)
    target = (_EXAMPLES_DIR / f"{safe_stem}.json").resolve()
    if target.parent != _EXAMPLES_DIR.resolve():
        raise ApiError.malformed_request("无效的配置名称")
    wait_adb = profile.get("wait_adb_seconds")
    payload = {
        "version": 1,
        "name": raw_name,
        "wait_adb_seconds": 60 if wait_adb is None else int(wait_adb),
        "commands": list(profile.get("commands") or []),
        "metadata": profile.get("metadata") or {},
    }
    atomic_write_json(target, payload)
    return f"configs/examples/aoa/{target.name}"


@router.post("/certifications/verify")
async def verify_reference(request: Request, body: dict):
    require_human_principal(request)
    if not body.get("worker_id") or not body.get("device"):
        raise ApiError.malformed_request("worker_id and device are required")
    return await cluster_port.submit_device_action(request, {
        "worker_id": str(body["worker_id"]), "devices": [str(body["device"])],
        "action": "aoa_record_input", "aoa_record": {"action": "verify_direct", "hid_touch_mode": "direct",
                                                       "display_id": body.get("display_id", 0)}})


@router.post("/certifications")
def issue_certificate(request: Request, body: dict):
    require_human_principal(request)
    try:
        cluster = cluster_port.get_cluster_service()
    except RuntimeError as exc:
        raise ApiError.dependency_unavailable("类别认证回执服务不可用") from exc
    certificate = certification_store().issue(
        principal_owner_id(request), body.get("label"), body.get("command_ids"),
        lambda command_id: cluster_port.command_record(cluster, command_id),
    )
    return {"success": True, "certificate": certificate}


@router.get("/certifications")
def list_certificates(request: Request):
    require_human_principal(request)
    return {"success": True, "certificates": certification_store().list(principal_owner_id(request))}


@router.delete("/certifications/{certificate_id}")
def revoke_certificate(request: Request, certificate_id: str):
    require_human_principal(request)
    certification_store().revoke(certificate_id, principal_owner_id(request))
    return {"success": True}


@router.post("/templates/resolve")
def resolve_template(request: Request, body: dict):
    require_human_principal(request)
    if body.get("display_id") is not None and (type(body["display_id"]) is not int or not 0 <= body["display_id"] <= 255):
        raise ApiError.invalid_semantics("目标显示器 ID 必须是 0..255 的整数")
    worker, device = str(body.get("worker_id") or ""), str(body.get("device") or "")
    if not worker or not device:
        raise ApiError.malformed_request("worker_id and device are required")
    owner = principal_owner_id(request)
    context = trusted_target_context(worker, device)
    profiles = profile_store().list_profiles(owner)
    matches = []
    for profile in profiles:
        if body.get("profile_id") and profile["id"] != body["profile_id"]:
            continue
        metadata = profile.get("metadata") or {}
        if body.get("display_id") is not None:
            metadata = {**metadata, "target_display_id": body["display_id"]}
        if not metadata.get("semantic_template"):
            continue
        try:
            options = semantic_options(metadata, context, owner, profile["commands"])
        except (ValueError, ApiError):
            continue
        matches.append({"profile_id": profile["id"], "profile_name": profile["name"],
                        "layout_id": options["aoa_semantic_plan"]["layout_id"],
                        "certificate_id": options["aoa_semantic_plan"]["certificate_id"],
                        "display_id": options["aoa_semantic_plan"]["context"]["display_id"],
                        "commands": options["aoa_semantic_plan"]["commands"]})
    if len(matches) != 1:
        raise ApiError.conflict("没有唯一匹配的已认证语义模板，请核对固件、语言和显示配置")
    return {"success": True, "match": matches[0]}


def _validate_commands_or_422(commands: list[str]) -> None:
    try:
        aoa_profile.parse_profile_commands(commands)
    except ValueError as exc:
        raise ApiError.invalid_semantics(str(exc)) from exc


def _int_or_422(body: dict[str, Any], key: str, *, default: int = 0) -> int:
    value = body.get(key)
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ApiError.malformed_request(f"{key} must be an integer") from exc


def _payload(body: dict[str, Any], *required: str) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise ApiError.malformed_request("request body must be a JSON object")
    missing = [key for key in required if not str(body.get(key) or "").strip()]
    if missing:
        raise ApiError.malformed_request(f"missing required fields: {', '.join(missing)}")
    return body


def _store_for(request: Request):
    user = require_human_principal(request)
    return user, profile_store()


@router.post("/profiles")
def create_profile(request: Request, body: dict[str, Any]):
    _user, store = _store_for(request)
    _payload(body, "name", "commands")
    commands = body.get("commands")
    if not isinstance(commands, list) or not commands:
        raise ApiError.malformed_request("commands must be a non-empty list of AOA actions")
    if len(commands) > aoa_profile.MAX_PROFILE_COMMANDS:
        raise ApiError.malformed_request(
            f"commands exceeds {aoa_profile.MAX_PROFILE_COMMANDS} actions")
    _validate_commands_or_422([str(item) for item in commands])
    profile = store.create_profile(
        principal_owner_id(request), str(body["name"]).strip(),
        str(body.get("description") or ""), [str(item) for item in commands],
        _int_or_422(body, "wait_adb_seconds"), metadata=body.get("metadata"))
    return {"success": True, "profile": profile}


@router.get("/profiles")
def list_profiles(request: Request):
    user, store = _store_for(request)
    include_all = user.role == "admin" and request.query_params.get("all") == "1"
    from foundation.aoa.recovery_policy import RECOVERY_SCENES, recovery_scene, recovery_stages

    profiles = store.list_profiles(principal_owner_id(request), include_all)
    stage = request.query_params.get("stage")
    if stage not in (None, "firmware_wizard", "gsi_launcher"):
        raise ApiError.invalid_semantics("Invalid AOA recovery stage")
    items = []
    for profile in profiles:
        metadata = profile.get("metadata") or {}
        try:
            scene = recovery_scene(metadata)
            stages = recovery_stages(metadata, profile.get("commands"))
        except ValueError:
            # Retain malformed historical records for manual repair, not automation.
            scene, stages = "legacy", []
        if stage is None or stage in stages:
            items.append({**profile, "recovery_scene": scene, "recovery_stages": stages})
    return {"success": True, "profiles": items, "recovery_scenes": RECOVERY_SCENES}


@router.get("/profiles/{profile_id}")
def get_profile(request: Request, profile_id: str):
    user, store = _store_for(request)
    include_all = user.role == "admin"
    return {"success": True,
            "profile": store.get_profile(profile_id, principal_owner_id(request), include_all)}


@router.put("/profiles/{profile_id}")
def update_profile(request: Request, profile_id: str, body: dict[str, Any]):
    _user, store = _store_for(request)
    commands = body.get("commands")
    if commands is not None and (
            not isinstance(commands, list)
            or len(commands) > aoa_profile.MAX_PROFILE_COMMANDS):
        raise ApiError.malformed_request(
            f"commands must be a list of at most {aoa_profile.MAX_PROFILE_COMMANDS} actions")
    if commands is not None:
        _validate_commands_or_422([str(item) for item in commands])
    profile = store.update_profile(
        profile_id, principal_owner_id(request),
        name=str(body["name"]).strip() if body.get("name") else None,
        description=str(body["description"]) if body.get("description") is not None else None,
        commands=[str(item) for item in commands] if commands is not None else None,
        wait_adb_seconds=(
            _int_or_422(body, "wait_adb_seconds")
            if body.get("wait_adb_seconds") is not None else None),
        metadata=body.get("metadata"))
    return {"success": True, "profile": profile}


@router.delete("/profiles/{profile_id}")
def delete_profile(request: Request, profile_id: str):
    _store_for(request)
    profile_store().delete_profile(profile_id, principal_owner_id(request))
    return {"success": True}


# ==================== 触摸标定记录（ADR 0026：持久化 + 复用匹配） ====================


@router.post("/calibrations")
def save_calibration(request: Request, body: dict[str, Any]):
    """保存一次触摸标定（Worker 标定结果的 mapping 持久化到 aoa_calibrations）。"""
    require_human_principal(request)
    mapping = body.get("mapping")
    if not isinstance(mapping, dict):
        raise ApiError.malformed_request("mapping is required")
    try:
        parsed = TouchMapping.from_dict(mapping)
    except ValueError as exc:
        raise ApiError.invalid_semantics(str(exc)) from exc
    label = str(body.get("label") or "")[:256]
    record = calibration_store().save_calibration(
        principal_owner_id(request), parsed, label)
    return {"success": True, "calibration": record}


@router.get("/calibrations")
def list_calibrations(request: Request):
    user = require_human_principal(request)
    include_all = user.role == "admin" and request.query_params.get("all") == "1"
    return {"success": True,
            "calibrations": calibration_store().list_calibrations(
                principal_owner_id(request), include_all)}


@router.delete("/calibrations/{calibration_id}")
def delete_calibration(request: Request, calibration_id: str):
    require_human_principal(request)
    calibration_store().delete_calibration(calibration_id, principal_owner_id(request))
    return {"success": True}


@router.post("/calibrations/match")
def match_calibration(request: Request, body: dict[str, Any]):
    """按设备环境键查询可复用的已验证标定（无匹配返回 matched=false）。"""
    require_human_principal(request)
    context = body.get("context")
    if not isinstance(context, dict):
        raise ApiError.malformed_request("context is required")
    record = calibration_store().find_matching(principal_owner_id(request), context)
    if record is None:
        return {"success": True, "matched": False,
                "fallback": {"mapping_policy": "direct_unverified",
                             "detail": "no verified calibration for this device "
                                       "environment; per-axis estimate applies"}}
    return {"success": True, "matched": True, "calibration": record}


@router.post("/probe")
async def probe(request: Request, body: dict[str, Any]):
    require_human_principal(request)
    _payload(body, "worker_id", "device")
    return await cluster_port.submit_device_action(request, {
        "worker_id": str(body["worker_id"]),
        "devices": [str(body["device"])],
        "action": "aoa_probe",
    })


@router.post("/recover")
async def recover(request: Request, body: dict[str, Any]):
    """执行 Profile（或内联 commands）并等待 ADB 恢复；支持单设备或多设备并行派发。"""
    require_human_principal(request)
    worker_id = str(body.get("worker_id") or "").strip()
    if not worker_id:
        raise ApiError.malformed_request("worker_id is required")
    raw_devices = body.get("devices")
    if raw_devices is not None:
        if not isinstance(raw_devices, list):
            raise ApiError.malformed_request("devices must be a list")
        devices = list(dict.fromkeys(str(item).strip() for item in raw_devices if str(item).strip()))
    else:
        single = str(body.get("device") or "").strip()
        devices = [single] if single else []
    if not devices:
        raise ApiError.malformed_request("device or devices is required")
    commands = body.get("commands")
    explicit_wait = body.get("wait_adb_seconds") is not None
    wait_adb_seconds = _int_or_422(body, "wait_adb_seconds")
    metadata = body.get("metadata") or {}
    if body.get("profile_id"):
        profile = profile_store().get_profile(
            str(body["profile_id"]), principal_owner_id(request))
        commands = profile["commands"]
        metadata = profile.get("metadata") or {}
        if not explicit_wait:
            wait_adb_seconds = int(profile["wait_adb_seconds"] or 0)
    if not commands:
        raise ApiError.malformed_request("profile_id or commands is required")
    commands = [str(item) for item in commands]
    # 执行前校验语法与上限，避免长等待后 Worker 端才失败。
    _validate_commands_or_422(commands)
    try:
        hid_options = profile_hid_options(metadata)
    except (ValueError, TypeError, AttributeError) as exc:
        raise ApiError.invalid_semantics(str(exc)) from exc
    semantic = bool(isinstance(metadata, dict) and metadata.get("semantic_template"))
    has_pointer_commands = any(
        c.kind in {"click", "longClick", "swipe"}
        for c in aoa_profile.parse_profile_commands(commands)
    )
    owner_id = principal_owner_id(request)
    base_control_id = str(body.get("playback_control_id") or "").strip()
    base_payload = {
        "worker_id": worker_id,
        "action": "aoa_sequence",
        "aoa_commands": commands,
        **hid_options,
        # 语义单步调试显式允许 wait_adb_seconds=0：步骤成功只由 before/
        # after 画面断言与 USB 清理决定，不再以 ADB 恢复为前置验收；
        # 普通回放保持"至少等待 1 秒 ADB 恢复"的原有最终验收。
        "wait_adb_seconds": wait_adb_seconds if semantic else max(wait_adb_seconds, 1),
    }
    prepared: list[tuple[str, dict[str, Any]]] = []
    unverified: list[str] = []
    for idx, device in enumerate(devices):
        control_id = (
            f"{base_control_id[:56]}-{idx + 1}"
            if (base_control_id and len(devices) > 1)
            else base_control_id
        )
        device_payload = {
            **base_payload,
            "devices": [device],
            "playback_control_id": control_id,
        }
        try:
            device_payload.update(replay_mapping_options(
                metadata,
                trusted_target_context(worker_id, device),
                owner_id,
                hid_options["aoa_hid_touch_mode"],
                commands=commands,
            ))
        except (ValueError, TypeError) as exc:
            raise ApiError.invalid_semantics(str(exc)) from exc
        if device_payload.get("aoa_mapping_policy") == "unsupported" and has_pointer_commands:
            unverified.append(device)
        prepared.append((device, device_payload))
    if unverified:
        message = (
            "目标环境未匹配已验证映射，请采集目标设备环境并重新标定"
            if len(devices) == 1
            else f"设备 {', '.join(unverified)} 未匹配已验证映射，请采集目标设备环境并重新标定"
        )
        raise ApiError.conflict(
            message,
            details={"reason": "aoa_mapping_not_verified", "devices": unverified},
            next_actions=({"action": "在目标设备上重新采集环境并完成触摸标定"},),
        )
    if len(prepared) == 1:
        return await cluster_port.submit_device_action(request, prepared[0][1])

    results: list[dict[str, Any]] = []
    first_error: ApiError | None = None
    for device, device_payload in prepared:
        try:
            submitted = await cluster_port.submit_device_action(request, device_payload)
            entry = submitted if isinstance(submitted, dict) else {"accepted": True}
            results.append({"device": device, **entry})
        except ApiError as exc:
            if first_error is None:
                first_error = exc
            results.append({
                "device": device,
                "accepted": False,
                "success": False,
                "error": exc.message,
                "details": exc.details,
            })
    if not any(item.get("accepted") or item.get("success") for item in results) and first_error is not None:
        raise first_error
    return {
        "success": True,
        "accepted": any(bool(item.get("accepted")) for item in results),
        "results": results,
    }


@router.get("/record/presets")
def record_presets(request: Request):
    """下发录制预设旅程（Web 端下拉的单一真值来源）。"""
    require_human_principal(request)
    return {"success": True, "presets": aoa_profile.PRESET_JOURNEYS}


@router.post("/record")
async def record(request: Request, body: dict[str, Any]):
    """在 userdebug 设备上录制 AOA 恢复旅程（ADR 0022）。

    流程：录制机（userdebug，ADB 可用）按 steps 导航——uiautomator 定位
    真实元素（多语言匹配）、实测标定触摸映射后换算 AOA 逻辑坐标
    （360×640）、逐点执行并记录等价 AOA 命令（含 sleep pacing）；可选先
    写 settings 跳过开机向导。返回的 ``commands`` 即可直接存为 Profile，
    供同机型 user 固件回放。
    """
    require_human_principal(request)
    _payload(body, "worker_id", "device")
    steps = body.get("steps")
    preset = str(body.get("preset") or "").strip()
    if preset:
        if steps:
            raise ApiError.malformed_request("provide either preset or steps, not both")
        journeys = aoa_profile.PRESET_JOURNEYS
        if preset not in journeys:
            raise ApiError.invalid_semantics(
                f"unknown preset {preset!r}; available: {', '.join(sorted(journeys))}")
        steps = journeys[preset]
    if not isinstance(steps, list) or not steps:
        raise ApiError.malformed_request("preset or steps is required")
    try:
        aoa_profile.parse_record_steps(steps)
    except ValueError as exc:
        raise ApiError.invalid_semantics(str(exc)) from exc
    calibration = body.get("calibrate_touch", False)
    if calibration not in (False, True, "after"):
        raise ApiError.invalid_semantics("calibrate_touch must be boolean or after")
    hid_extra: dict[str, Any] = {}
    if body.get("metadata"):
        try:
            hid_extra["hid_touch_mode"] = profile_hid_options(body["metadata"])["aoa_hid_touch_mode"]
        except (ValueError, TypeError, AttributeError) as exc:
            raise ApiError.invalid_semantics(str(exc)) from exc
    return await cluster_port.submit_device_action(request, {
        "worker_id": str(body["worker_id"]),
        "devices": [str(body["device"])],
        "action": "aoa_record",
        "aoa_record": {
            "steps": steps,
            "setup_wizard": bool(body.get("setup_wizard")),
            "tv": bool(body.get("tv")),
            "calibrate_touch": calibration,
            **hid_extra,
        },
    })


@router.post("/record/input")
async def record_input(request: Request, body: dict[str, Any]):
    """Execute one interactive recorder input and return its AOA command."""
    require_human_principal(request)
    _payload(body, "worker_id", "device", "input")
    raw_input = body.get("input")
    try:
        normalized = aoa_profile.parse_record_input_action(raw_input)
    except ValueError as exc:
        raise ApiError.invalid_semantics(str(exc)) from exc
    return await cluster_port.submit_device_action(request, {
        "worker_id": str(body["worker_id"]),
        "devices": [str(body["device"])],
        "action": "aoa_record_input",
        "aoa_record": normalized,
    })


@router.post("/profiles/from-recording")
def create_profile_from_recording(request: Request, body: dict[str, Any]):
    """把录制结果保存为 Profile（同机型 user 固件回放用）。"""
    require_human_principal(request)
    _payload(body, "name", "commands")
    commands = body.get("commands")
    if not isinstance(commands, list) or not commands:
        raise ApiError.malformed_request("commands must be a non-empty list of AOA actions")
    if len(commands) > aoa_profile.MAX_PROFILE_COMMANDS:
        raise ApiError.malformed_request(
            f"commands exceeds {aoa_profile.MAX_PROFILE_COMMANDS} actions")
    _validate_commands_or_422([str(item) for item in commands])
    profile = profile_store().create_profile(
        principal_owner_id(request), str(body["name"]).strip(),
        str(body.get("description")
            or f"recorded from {body.get('model') or 'device'} "
               f"(Android {body.get('release') or '?'})"),
        [str(item) for item in commands],
        _int_or_422(body, "wait_adb_seconds"), metadata=body.get("metadata"))
    return {"success": True, "profile": profile}


@router.post("/profiles/export-example")
def export_profile_example(request: Request, body: dict[str, Any]):
    """单独将当前 AOA 配置导出为 configs/examples/aoa/<name>.json。"""
    require_elevated_admin(request)
    _payload(body, "name", "commands")
    commands = body.get("commands")
    if not isinstance(commands, list) or not commands:
        raise ApiError.malformed_request("commands must be a non-empty list of AOA actions")
    if len(commands) > aoa_profile.MAX_PROFILE_COMMANDS:
        raise ApiError.malformed_request(
            f"commands exceeds {aoa_profile.MAX_PROFILE_COMMANDS} actions")
    _validate_commands_or_422([str(item) for item in commands])
    metadata = body.get("metadata")
    if metadata is not None and not isinstance(metadata, dict):
        raise ApiError.malformed_request("metadata must be an object")
    profile = {
        "name": str(body["name"]).strip(),
        "commands": [str(item) for item in commands],
        "wait_adb_seconds": _int_or_422(body, "wait_adb_seconds"),
        "metadata": metadata or {},
    }
    example_path = _export_profile_to_examples(profile)
    return {"success": True, "example_path": example_path}


# 投屏保持期间的租约核对间隔。list_active 会打开写连接并提交过期更新，
# 不能在每一秒的保活醒来时跑在事件循环上。
_STREAM_ACCESS_RECHECK_SECONDS = 2.0


# ==================== scrcpy 实时投屏（AOA 录制器显示通道） ====================
#
# 录制器投屏只做显示器：输入必须走 /record/input 生成 AOA 命令，scrcpy
# 以 control=false 纯显示模式启动（features/devices/scrcpy_stream.py）。
# 仅 Controller 本地 Worker（adb 在本机）可用；远程 Worker 返回 422。


def _stream_target(request: Request, body: dict[str, Any], serial: str) -> str:
    require_human_principal(request)
    if not str(serial or "").strip() or "/" in serial or ".." in serial:
        raise ApiError.malformed_request("invalid serial")
    worker_id = str(body.get("worker_id") or get_local_worker_id())
    if worker_id != get_local_worker_id():
        raise ApiError.invalid_semantics(
            "scrcpy 投屏仅在 Controller 本地 Worker 支持；远程设备请用截图通道")
    return worker_id


def _stream_access(request, serial):
    """Check session ownership and current device claims.

    The stream socket calls this at handshake and then at
    ``_STREAM_ACCESS_RECHECK_SECONDS``, from a worker thread.
    """
    cluster = cluster_port.get_cluster_service()
    user = require_human_principal(request)
    session = scrcpy_stream.get_stream(serial)
    if session is not None and getattr(session, "owner_id", "") != user.resource_owner_id:
        raise ApiError.forbidden("投屏会话属于其他账号")
    claims = device_claims(cluster).list_active(
        worker_id=get_local_worker_id())
    key = f"{get_local_worker_id()}:{serial}"
    if any(c["device_key"] == key and (
            c["owner_id"] != user.resource_owner_id
            or c.get("source_type") == "cluster-job") for c in claims):
        raise ApiError.conflict("设备正被其他操作占用")
    return user.resource_owner_id


@router.post("/record/stream/{serial}/start")
def start_record_stream(request: Request, serial: str, body: dict[str, Any]):
    """启动录制机实时投屏会话（复用已有会话）。"""
    _stream_target(request, body, serial)
    owner_id = _stream_access(request, serial)
    hello = scrcpy_stream.retire_inactive_stream(serial, owner_id)
    if hello is not None:
        return {"success": True, "serial": serial, **hello}
    source, records, error = acquire_device_operation_claim(
        request, [serial], "aoa-stream-start")
    if error is not None:
        return error
    try:
        info = scrcpy_stream.start_stream(
            serial, owner_id=owner_id, claim_source_id=source, claim_records=records,
        )
    except Exception:
        release_device_operation_claim(source, records)
        raise
    session = scrcpy_stream.get_stream(serial)
    if session is None or getattr(session, "claim_source_id", "") != source:
        release_device_operation_claim(source, records)
    return {"success": True, "serial": serial, **info}


@router.post("/record/stream/{serial}/stop")
def stop_record_stream(request: Request, serial: str, body: dict[str, Any]):
    """停止该设备的投屏会话（前端关闭投屏时调用）。"""
    _stream_target(request, body, serial)
    _stream_access(request, serial)
    return {"success": True, **scrcpy_stream.stop_stream(serial)}


@router.websocket("/record/stream/{serial}")
async def record_stream_ws(websocket: WebSocket, serial: str):
    """投屏数据通道：hello JSON + 原始 [12B 帧头+H.264] 二进制流。"""
    _user, close_code = await asyncio.to_thread(validate_websocket_request, websocket)
    if close_code is not None:
        await websocket.close(code=close_code)
        return
    websocket.state.current_user = _user
    try:
        await asyncio.to_thread(_stream_access, websocket, serial)
    except (ApiError, HTTPException):
        await websocket.close(code=4403)
        return
    session = scrcpy_stream.get_stream(serial)
    await websocket.accept()
    if session is None:
        await websocket.send_json({"type": "error", "error": "投屏会话不存在或已停止"})
        await websocket.close()
        return
    # 订阅返回队列订阅者 + 重放关键帧已入队；**先发 hello 再启动 pump**：
    # 否则 pump 与 hello 并发在同一条 WS 上 send（ASGI 并发 send 抛错），
    # pump 被 except 吞掉后数据永不上线（实机复现 8 秒未出画面）。
    sub = session.subscribe(websocket)
    pump_task = None
    close_code_on_exit: int | None = None
    try:
        await websocket.send_json({"type": "hello", **session.hello()})
        pump_task = asyncio.create_task(session.pump(sub))
        checked_at = asyncio.get_running_loop().time()
        while True:
            # 客户端仅发 ping 保活；输入一律走 /record/input REST 通道。
            # 握手时已核对过租约。保活醒来不重复查库，满间隔再在线程里核对。
            now = asyncio.get_running_loop().time()
            if now - checked_at >= _STREAM_ACCESS_RECHECK_SECONDS:
                try:
                    await asyncio.to_thread(_stream_access, websocket, serial)
                except (ApiError, HTTPException) as access_error:
                    logger.warning(
                        "stream ws access denied for %s: %s", serial, access_error)
                    close_code_on_exit = 4403
                    break
                checked_at = asyncio.get_running_loop().time()
            try:
                message = await asyncio.wait_for(websocket.receive_text(), timeout=1)
            except asyncio.TimeoutError:
                continue
            if message == "ping":
                # pong 并入 pump 的唯一 sender：与 send_bytes 并发 send 会
                # 触发 ASGI RuntimeError 断链（实机：建连约 7 秒静默关闭）。
                sub.request_pong()
    except WebSocketDisconnect as disconnect:
        logger.info("stream ws disconnected for %s (code=%s)", serial,
                    disconnect.code)
    finally:
        # 先摘订阅再等 pump 退出。handler 被取消时，finally 里的第一个
        # await 会立刻抛 CancelledError，摘订阅若放在 await 之后就不会执行。
        sub.alive = False
        session.unsubscribe(sub)
        if pump_task is not None:
            pump_task.cancel()
            try:
                await asyncio.gather(pump_task, return_exceptions=True)
            except asyncio.CancelledError:
                pass
        if close_code_on_exit is not None:
            try:
                await websocket.close(code=close_code_on_exit)
            except Exception:
                pass


@router.post("/playback/{control_id}/control")
async def playback_control(request: Request, control_id: str, body: dict[str, Any]):
    """Control only the caller's persisted playback through its target Worker."""
    require_human_principal(request)
    action = str(body.get("action") or "").strip()
    if action not in {"pause", "resume", "cancel"}:
        raise ApiError.invalid_semantics("action must be pause, resume or cancel")
    if not control_id or len(control_id) > 64:
        raise ApiError.not_found("playback control handle not found")
    worker_id = str(body.get("worker_id") or "").strip()
    if not worker_id:
        raise ApiError.malformed_request("worker_id is required")
    return await cluster_port.control_aoa_playback(
        control_id, worker_id, principal_owner_id(request), principal_actor_id(request), action,
    )


@router.post("/calibration-app/deploy")
async def deploy_calibration_app(request: Request, body: dict[str, Any]):
    """为缺失的 AOA 标定应用发起一次人工审批部署（从 Controller dist/ 取 APK）。

    设备重置/重刷会清掉 /data 上的 com.gms.remote.aoacalibration；工作台
    检测到 ``calibration_app_missing`` 后引导用户走这里：APK 由服务端
    固定路径提供（不接受客户端上传路径），安装仍需人工审批。
    """
    from pathlib import Path

    from ..deployment import service as deployment

    require_human_principal(request)
    if not isinstance(body, dict):
        raise ApiError.malformed_request("request body must be a JSON object")
    worker_id = str(body.get("worker_id") or "").strip()
    device = str(body.get("device") or "").strip()
    if not worker_id or not device:
        raise ApiError.malformed_request("worker_id and device are required")
    def _read_apk() -> tuple[str, bytes] | None:
        apk_path = Path(__file__).resolve().parents[3] / "dist" / "aoa-calibration-debug.apk"
        if not apk_path.is_file():
            return None
        return apk_path.name, apk_path.read_bytes()

    apk_info = await asyncio.to_thread(_read_apk)
    if apk_info is None:
        raise ApiError.not_found(
            "dist/aoa-calibration-debug.apk 不存在；请先运行 "
            "tools/scripts/utilities/build_aoa_calibration.py 构建标定应用")
    apk_name, apk_bytes = apk_info

    class _Upload:
        filename = apk_name
        content_type = "application/vnd.android.package-archive"

        async def read(self):
            return apk_bytes

    payload = await deployment.prepare(request, worker_id, device, True, _Upload())
    return {"success": True, "deployment": payload}
