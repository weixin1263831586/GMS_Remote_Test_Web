"""Evidence required before coordinate-based, unattended firmware recovery."""
from __future__ import annotations

import copy
import re
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from foundation.observability.timestamps import parse_utc

from .calibration import TouchMapping, complete_context, context_matches, convert_commands
from .profile import parse_profile_commands


# A scene describes the recorded initial UI, not a separate execution engine.
RECOVERY_SCENES = {
    "legacy": "未分类（V1 兼容）",
    "firmware_wizard": "完整固件 / 开机向导",
    "gsi_launcher": "GSI / Launcher",
    "manual_only": "人工调试",
}


def recovery_scene(metadata):
    if not isinstance(metadata, dict):
        raise ValueError("AOA metadata must be an object")
    scene = metadata.get("recovery_scene", "legacy")
    if not isinstance(scene, str) or scene not in RECOVERY_SCENES:
        raise ValueError("Invalid AOA recovery scene")
    group = metadata.get("recovery_group", "")
    if not isinstance(group, str) or len(group) > 120 or any(ord(ch) < 32 for ch in group):
        raise ValueError("Invalid AOA recovery group")
    if "gsi_compatibility" in metadata and scene not in ("legacy", "gsi_launcher"):
        raise ValueError("GSI compatibility belongs to a GSI recovery scene")
    return scene


def recovery_stages(metadata, commands):
    """Eligible selection stages, not a claim of physical compatibility.

    Legacy V1 profiles remain usable in their original base stage, while
    legacy profiles with an explicit GSI declaration remain GSI-only.
    """
    scene = recovery_scene(metadata)
    if scene == "manual_only":
        return []
    if scene == "gsi_launcher" or "gsi_compatibility" in metadata:
        if "gsi_compatibility" in metadata:
            partition_recovery_compatibility(metadata, commands)
        return ["gsi_launcher"]
    return ["firmware_wizard"]


def require_recovery_scene(metadata, commands, stage):
    if stage not in recovery_stages(metadata, commands):
        raise ValueError("AOA profile is not eligible for this recovery scene; select and validate a matching profile")


def has_touch(commands):
    return any(command.kind in {"click", "longClick", "swipe"}
               for command in parse_profile_commands(commands))


def firmware_compatibility(metadata, commands):
    """An explicit, account-owned hardware validation declaration, never inferred.

    This binds one tested firmware image and environment; it is not device-class
    certification and cannot promote a mapping to direct_standard.

    未填写声明时返回 None，Worker 按未验证回放并如实标注；
    一旦填写声明，严格校验全部字段并冻结绑定。
    """
    if not has_touch(commands):
        return None
    raw = metadata.get("firmware_compatibility") if isinstance(metadata, dict) else None
    if raw is None:
        return None
    declaration = raw
    if (not isinstance(declaration, dict) or type(declaration.get("version")) is not int
            or declaration["version"] != 1):
        raise ValueError("AOA firmware compatibility declaration is malformed; "
                         "complete all fields or remove it from the profile")
    digest = declaration.get("sha256")
    if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("AOA firmware compatibility requires the exact firmware SHA-256")
    if not complete_context(declaration.get("context")):
        raise ValueError("AOA firmware compatibility requires a complete target firmware context")
    for key in ("validated_by", "validated_at", "evidence"):
        value = declaration.get(key)
        if not isinstance(value, str) or not value.strip() or len(value) > 1024:
            raise ValueError(f"AOA firmware compatibility requires {key}")
    raw_ts = declaration["validated_at"].strip()
    if not re.search(r"(?:[Zz]|[+-]\d{2}:\d{2})$", raw_ts):
        raise ValueError("AOA firmware validation time must include a timezone")
    try:
        parse_utc(raw_ts)
    except (TypeError, ValueError) as exc:
        raise ValueError("AOA firmware validation time must include a timezone") from exc
    return copy.deepcopy(declaration)


def target_firmware_context(metadata, commands, observed_context):
    declaration = firmware_compatibility(metadata, commands)
    if declaration is None:
        return dict(observed_context or {})
    context = declaration["context"]
    if (not isinstance(observed_context, dict)
            or not observed_context.get("model") or observed_context["model"] != context["model"]):
        raise ValueError("AOA firmware declaration does not match the target device model; collect target inventory first")
    return dict(context)


def require_verified_recovery(commands, options, metadata):
    """Validate both mappings and every requested point before USB or flashing.

    An affine transform maps a swipe segment to a segment. The HID region is
    convex, so checking both endpoints also checks coverage of the whole swipe.

    无固件声明时不强制已验证标定，按未验证映射回放；
    声明存在时严格校验冻结环境。语义计划始终校验源命令，
    并在有固件声明时额外绑定固件环境。
    """
    if not has_touch(commands):
        return
    declaration = firmware_compatibility(metadata, commands)
    if options.get("aoa_semantic_plan") is not None:
        from .semantics import has_visual_page, validate_plan

        plan = validate_plan(options["aoa_semantic_plan"], options.get("aoa_direct_certificate"))
        first_input = next((step for command, step in zip(parse_profile_commands(commands), plan["template"]["steps"])
                            if command.kind != "sleep"), None)
        if first_input and not has_visual_page(first_input.get("before")):
            raise ValueError("无 ADB 固件恢复的首个输入必须包含可用外部画面前置条件")
        if plan["source_commands"] != list(commands):
            raise ValueError("semantic source commands differ from the recovery command list")
        if declaration is not None:
            if (not context_matches(plan["context"], declaration["context"])
                    or any(plan["context"].get(key) != declaration["context"].get(key)
                           for key in ("board", "hardware", "locale", "display_id"))):
                raise ValueError("semantic recovery plan does not match the frozen firmware environment")
            options["aoa_firmware_sha256"] = declaration["sha256"]
        return
    if declaration is None:
        return
    if options.get("aoa_mapping_policy") not in {"pointer_calibrated", "direct_calibrated"}:
        raise ValueError("AOA 自动恢复缺少已验证的目标触摸映射（verified target mapping）。"
                         "请在对应目标固件上完成触摸标定并保存实测结果，估算坐标仅用于人工调试。")
    if not options.get("aoa_touch_mapping") or not options.get("aoa_source_touch_mapping"):
        raise ValueError("unattended AOA touch recovery requires verified source and target mappings")
    target = TouchMapping.from_dict(options.get("aoa_touch_mapping"))
    source = TouchMapping.from_dict(options.get("aoa_source_touch_mapping"))
    if (not target.verified or not source.verified
            or source.effective_policy not in {"pointer_calibrated", "direct_calibrated"}
            or target.effective_policy != options["aoa_mapping_policy"]
            or source.hid_touch_mode != target.hid_touch_mode or not complete_context(source.context)
            or not context_matches(target.context, declaration["context"])):
        raise ValueError("AOA recovery mappings do not match the validated target firmware environment")
    convert_commands(commands, source, target)


def require_firmware_digest(declaration, actual_sha256):
    if declaration and declaration["sha256"] != actual_sha256:
        raise ValueError("AOA compatibility firmware SHA-256 differs from the actual image; validate this firmware before flashing")


def _format_cleanup_errors(cleanup_errors: Any) -> str:
    if not isinstance(cleanup_errors, list) or not cleanup_errors:
        return ""
    parts: list[str] = []
    for item in cleanup_errors:
        if isinstance(item, dict):
            step = str(item.get("step") or "").strip()
            err = str(item.get("error") or "").strip()
            if step and err:
                parts.append(f"{step}: {err}")
            elif err or step:
                parts.append(err or step)
        elif item:
            text = str(item).strip()
            if text:
                parts.append(text)
    return "; ".join(parts)


def recovery_failure_reason(result: dict, error: str = "") -> str:
    if error:
        return error
    cleanup_detail = _format_cleanup_errors(result.get("cleanup_errors"))
    if result.get("adb_recovered") is True:
        if result.get("native_mode_restored") is False:
            return "ADB 已连接，但原生 USB 模式恢复未确认；请检查 USB 状态"
        if result.get("cleanup_errors"):
            if cleanup_detail:
                return f"ADB 已连接，但 AOA USB 清理仍有异常（{cleanup_detail}）；请检查清理诊断"
            return "ADB 已连接，但 AOA USB 清理仍有异常；请检查清理诊断"
        return result.get("adb_hint") or "ADB 已连接，但 AOA 执行结果未通过验证；请检查回放结果"
    base = result.get("adb_hint") or {
        "unauthorized": "ADB 尚未授权，请在设备上确认允许 USB 调试",
        "offline": "ADB 处于 offline，请检查 USB 连接",
        "absent": "尚未检测到 ADB，请检查 USB 调试开关及连接",
        "identity_mismatch": "ADB USB 物理端口与回放目标不一致，请核对目标设备",
        "ambiguous": "ADB 目标设备不唯一，请核对 USB 设备身份",
        "io_dead": "ADB 显示 device 但 I/O 无响应（adbd 半死）；请重启设备后再验证",
    }.get(result.get("adb_state"), "ADB 尚未恢复或尚未授权")
    if cleanup_detail:
        return f"{base}（清理异常: {cleanup_detail}）"
    return base


# The base AOA operation retains its original identity for existing runs.
PostMutationRecoveryStage = Literal["", "gsi_recovery", "bootloader_recovery"]
POST_MUTATION_RECOVERY_STAGES = ("gsi_recovery", "bootloader_recovery")


def recovery_correlation(run_id: str, stage: str) -> str:
    if not run_id or stage not in POST_MUTATION_RECOVERY_STAGES:
        raise ValueError("Invalid post-mutation recovery identity")
    return f"{run_id}:{stage}"


def confirmed_firmware_replay(
    command: dict, *, run_id: str, worker_id: str, device: str, reservation_id: str,
) -> bool:
    """Prove a same-run flash success, not certification of screen coordinates."""
    from foundation.net.remote_execution import device_result_unconfirmed

    payload = command.get("payload") or {}
    result = command.get("result") or {}
    return bool(
        run_id and reservation_id and device and worker_id
        and command.get("command_type") == "flash_firmware"
        and command.get("worker_id") == worker_id
        and command.get("actor_id") == f"automation:{run_id}"
        and command.get("status") == "completed"
        and payload.get("automation_run_id") == run_id
        and payload.get("reservation_id") == reservation_id
        and payload.get("devices") == [device]
        and re.fullmatch(r"[a-f0-9]{64}", str(payload.get("sha256") or ""))
        and result.get("success") is True
        and not device_result_unconfirmed(result)
    )


def confirmed_bootloader_application(command: dict, device: str) -> bool:
    """Distinguish confirmed mutation from Android readiness and unknown exit."""
    from foundation.net.remote_execution import device_result_unconfirmed

    result = command.get("result") or {}
    if command.get("status") not in {"completed", "failed"} or device_result_unconfirmed(result):
        return False
    items = result.get("results")
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        return command.get("status") == "completed" and result.get("success") is True
    item = items[0]
    if str(item.get("device") or "").split(":", 1)[-1] != device.split(":", 1)[-1]:
        return False
    if device_result_unconfirmed(item) or item.get("retain_lock"):
        return False
    if command.get("status") == "completed" and item.get("success") is True:
        return True
    return (item.get("applied_pending_boot") is True
            and result.get("remote_confirmation") in {"completed", "failed"})


def partition_recovery_compatibility(metadata, commands):
    """An account-owned compatibility declaration for a particular partition set."""
    raw = (metadata or {}).get("gsi_compatibility")
    if raw is None:
        return None
    required = {"version", "base_sha256", "sha256", "gki", "system_fingerprint",
                "validated_by", "validated_at", "evidence"}
    if not isinstance(raw, dict) or set(raw) != required or type(raw.get("version")) is not int or raw["version"] != 1:
        raise ValueError("Invalid GSI recovery compatibility declaration")
    if not isinstance(raw["base_sha256"], str) or not re.fullmatch(r"[a-f0-9]{64}", raw["base_sha256"]):
        raise ValueError("GSI recovery requires the exact base image SHA-256")
    from foundation.devices.firmware_flash_policy import gsi_partition_targets

    if not isinstance(raw["sha256"], dict):
        raise ValueError("GSI recovery requires the partition image digests")
    gsi_partition_targets(raw["sha256"], raw["gki"])
    for key in ("validated_by", "validated_at", "evidence"):
        if not isinstance(raw[key], str) or not raw[key].strip() or len(raw[key]) > 1024:
            raise ValueError(f"GSI recovery requires {key}")
    if (not isinstance(raw["system_fingerprint"], str) or len(raw["system_fingerprint"]) > 512
            or ("system" in raw["sha256"] and not raw["system_fingerprint"].strip())):
        raise ValueError("GSI recovery requires the expected System fingerprint")
    raw_ts = raw["validated_at"].strip()
    if not re.search(r"(?:[Zz]|[+-]\d{2}:\d{2})$", raw_ts):
        raise ValueError("GSI recovery validation time must include a timezone")
    try:
        parse_utc(raw_ts)
    except (TypeError, ValueError) as exc:
        raise ValueError("GSI recovery validation time must include a timezone") from exc
    if has_touch(commands):
        declaration = firmware_compatibility(metadata, commands)
        if declaration is None or declaration["sha256"] != raw["base_sha256"]:
            raise ValueError("GSI touch recovery requires verified target firmware context and base image binding")
        if raw["system_fingerprint"] and declaration["context"].get("fingerprint") != raw["system_fingerprint"]:
            raise ValueError("GSI touch recovery context does not match the declared System fingerprint")
    return copy.deepcopy(raw)


def require_partition_recovery_identity(declaration, *, base_sha256, hashes, gki, system_fingerprint):
    if (not declaration or declaration["base_sha256"] != base_sha256
            or declaration["sha256"] != hashes or declaration["gki"] != gki
            or declaration["system_fingerprint"] != system_fingerprint):
        raise ValueError("GSI recovery declaration does not match the actual base and partition image set")


def format_aoa_recovery_log_line(event) -> str | None:
    """Format one AOA recovery log line while suppressing per-step running duplicates.

    Completion, diagnostic, waiting and failure phases (`completed`, `checking`,
    `verifying`, `waiting_boot`, `reconnecting`, `paused`, `resumed`,
    `skipped`, `failed`, `cancelled`) emit so operators see confirmed step
    progress or where execution stalled, while `running` echoes are skipped to
    avoid two near-identical lines per step.
    """
    if not isinstance(event, dict):
        return None
    phase = str(event.get("phase") or "").strip()
    if phase == "running":
        return None
    index = event.get("index", 0)
    total = event.get("total", 0)
    command = str(event.get("command") or "").strip()
    prefix = f"AOA {phase}" if phase else "AOA"
    return f"{prefix} {index}/{total} {command}".rstrip()


_AOA_CONTEXT_BACKFILL_KEYS = (
    "model",
    "release",
    "display",
    "rotation",
    "fingerprint",
    "density",
    "kernel",
    "display_route",
)


def extract_device_aoa_context(device: Mapping[str, Any] | None) -> dict[str, Any]:
    """Build normalized AOA target context from a Worker inventory device entry.

    Shared by manual firmware recovery and Automation Studio so both paths
    backfill ``model``/``release``/``display``/``fingerprint`` consistently.
    """
    dev = device if isinstance(device, Mapping) else {}
    properties = dev.get("properties") if isinstance(dev.get("properties"), Mapping) else {}
    raw_ctx = properties.get("aoa_context")
    context: dict[str, Any] = dict(raw_ctx) if isinstance(raw_ctx, Mapping) else {}
    for key in _AOA_CONTEXT_BACKFILL_KEYS:
        if key not in context:
            context[key] = properties.get(key, dev.get(key))
    context["release"] = context.get("release") or properties.get("android_version")
    return context


def classify_post_burn_aoa_stage(recovery: Mapping[str, Any]) -> tuple[str, bool]:
    """Classify post-burn AOA recovery outcome into canonical stage and replay flag."""
    result = recovery.get("result") if isinstance(recovery.get("result"), Mapping) else {}
    replayed = bool(recovery.get("replay_completed") or result.get("replay_completed"))
    if recovery.get("success"):
        return "ADB_READY", replayed
    return ("REPLAY_DONE_ADB_UNAVAILABLE" if replayed else "AOA_RECOVERY_FAILED"), replayed


def format_post_burn_aoa_failure(error: str, *, replay_completed: bool) -> str:
    """Format actionable user-facing failure text for post-burn AOA recovery."""
    if replay_completed:
        return (
            f"固件烧写与 AOA 回放均已完成，但 ADB 恢复未确认：{error}。"
            "输入已生效，无需重新烧写或回放；请重启设备或人工确认 USB 调试后重新验证 ADB"
        )
    return (
        f"固件烧写已完成，AOA 恢复失败：{error}。"
        "请检查设备并单独调试 AOA，无需重新烧写；若显示 unauthorized，请在设备上确认允许 USB 调试"
    )


AOA_CORE_WORKER_CAPABILITIES = (
    "aoa_identity_fencing_v1",
    "aoa_usb_hid_v1",
    "aoa_record_input_v1",
    "aoa_hid_modes_v1",
)

_AOA_CAPABILITY_ERRORS: dict[str, dict[str, str]] = {
    "zh": {
        "base": "请更新目标 Worker 并确认 AOA、ADB 依赖可用后再烧写",
        "aoa_identity_fencing_v1": "请更新目标 Worker 并确认 AOA、ADB 依赖可用后再烧写",
        "aoa_hid_modes_v1": "请更新目标 Worker 并确认 AOA、ADB 依赖可用后再烧写",
        "firmware_aoa_recovery_v1": "请更新目标 Worker 并确认 AOA、ADB 依赖可用后再烧写",
        "aoa_usb_hid_v1": "请更新目标 Worker 并确认 AOA、ADB 依赖可用后再烧写",
        "aoa_stage_recovery_v1": "目标 Worker 不支持分阶段 AOA 恢复，请更新 Worker 后再执行",
        "gsi_execution_evidence_v1": "目标 Worker 不支持 GSI 执行证据回执，请更新 Worker 后再烧写",
        "aoa_semantic_v1": "Worker 不支持认证语义回放，请更新 Worker 后再烧写",
        "aoa_affine_mapping_v2": "Worker 标定映射协议过旧，请更新 Worker 后再烧写",
        "aoa_per_command_v1": "Worker 不支持按单条方式回放，请更新 Worker 后再烧写",
    },
    "en": {
        "aoa_identity_fencing_v1": "Worker AOA safety contract is outdated; update the Worker before flashing",
        "aoa_hid_modes_v1": "Worker does not support explicit AOA HID modes; update it before flashing",
        "firmware_aoa_recovery_v1": "Worker does not support firmware AOA recovery; update it before flashing",
        "aoa_usb_hid_v1": "Worker AOA recovery requires pyusb and ADB before flashing",
        "aoa_stage_recovery_v1": "Worker does not support staged AOA recovery; update Worker before mutation",
        "gsi_execution_evidence_v1": "Worker does not support GSI execution evidence; update Worker before flashing",
        "aoa_semantic_v1": "Worker does not support certified semantic recovery; update it before flashing",
        "aoa_affine_mapping_v2": "Worker AOA mapping protocol is outdated; update it before flashing",
        "aoa_per_command_v1": "Worker does not support per-command AOA playback; update it before flashing",
    },
}


def check_worker_aoa_base_capabilities(
    capabilities: Mapping[str, Any] | None,
    *,
    require_firmware_recovery: bool = False,
    require_staged_recovery: bool = False,
    require_gsi_evidence: bool = False,
    locale: Literal["zh", "en"] = "zh",
) -> str | None:
    """Validate base Worker AOA capabilities shared by manual burn and Automation Studio."""
    caps = capabilities if isinstance(capabilities, Mapping) else {}
    messages = _AOA_CAPABILITY_ERRORS[locale]
    if caps.get("aoa_identity_fencing_v1") is not True:
        return messages["aoa_identity_fencing_v1"]
    if caps.get("aoa_hid_modes_v1") is not True:
        return messages["aoa_hid_modes_v1"]
    if require_firmware_recovery and caps.get("firmware_aoa_recovery_v1") is not True:
        return messages["firmware_aoa_recovery_v1"]
    if require_staged_recovery and caps.get("aoa_stage_recovery_v1") is not True:
        return messages["aoa_stage_recovery_v1"]
    if require_gsi_evidence and caps.get("gsi_execution_evidence_v1") is not True:
        return messages["gsi_execution_evidence_v1"]
    if caps.get("aoa_usb_hid_v1") is not True or caps.get("aoa_record_input_v1") is not True:
        return messages["aoa_usb_hid_v1"]
    return None


def check_worker_aoa_profile_capabilities(
    capabilities: Mapping[str, Any] | None,
    *,
    hid_options: Sequence[Mapping[str, Any]] = (),
    mappings: Sequence[Mapping[str, Any]] = (),
    locale: Literal["zh", "en"] = "zh",
) -> str | None:
    """Validate profile-dependent Worker AOA capabilities (semantic, affine mapping, per-command)."""
    caps = capabilities if isinstance(capabilities, Mapping) else {}
    messages = _AOA_CAPABILITY_ERRORS[locale]
    if any(item.get("aoa_semantic_plan") for item in mappings) and caps.get("aoa_semantic_v1") is not True:
        return messages["aoa_semantic_v1"]
    if (
        any(item.get("aoa_touch_mapping") or item.get("aoa_source_touch_mapping") for item in mappings)
        and caps.get("aoa_affine_mapping_v2") is not True
    ):
        return messages["aoa_affine_mapping_v2"]
    if (
        any(option.get("aoa_hid_session_mode") == "per_command" for option in hid_options)
        and caps.get("aoa_per_command_v1") is not True
    ):
        return messages["aoa_per_command_v1"]
    return None
