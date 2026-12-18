"""AOA recovery configuration snapshots, durable dispatch and post-flash verification."""
from __future__ import annotations

import json
from typing import Any

from foundation import aoa_profile, cluster_port
from foundation.aoa_calibration import mapping_options
from foundation.aoa_hid_mode import profile_hid_options
from foundation.aoa_profile import MAX_AOA_OPERATION_SECONDS, commands_digest
from foundation.aoa_recovery_policy import (
    firmware_compatibility,
    partition_recovery_compatibility,
    recovery_correlation,
    require_partition_recovery_identity,
    require_recovery_scene,
    require_verified_recovery,
    target_firmware_context,
)
from foundation.cluster_port import worker_record
from foundation.error_model import ApiError
from foundation.remote_execution import device_result_unconfirmed
from foundation.timestamps import parse_utc, utc_now


def freeze_recovery(plan: dict, owner_id: str, *, stage: str = "firmware_wizard") -> None:
    recovery = plan.get("aoa")
    if recovery is None:
        return
    if not isinstance(recovery, dict):
        raise ValueError("AOA recovery configuration must be an object")
    if recovery.get("mode") in (None, "", "off"):
        return
    if recovery.get("mode") != "user_build_recovery":
        raise ValueError("unsupported AOA recovery mode")
    required = recovery.get("run_when_adb_online", False)
    if type(required) is not bool:
        raise ValueError("AOA run_when_adb_online must be boolean")
    if required and ((plan.get("flash") or {}).get("mode") == "skip" or not recovery.get("profile")):
        raise ValueError("必须回放 AOA 需要烧写固件并选择已保存的 AOA 配置")
    commands = recovery.get("commands") or []
    if not isinstance(commands, list) or any(not isinstance(item, str) for item in commands):
        raise ValueError("AOA recovery commands must be an array of strings")
    profile = {}
    if recovery.get("profile"):
        from features.devices import profile_store

        profile = next((p for p in profile_store().list_profiles(owner_id, include_all=False)
                        if p["name"] == recovery["profile"] or p["id"] == recovery["profile"]), {})
        if not profile:
            raise ValueError("AOA profile not found in the creating account")
        commands = profile["commands"]
    commands = [str(item).strip() for item in commands if str(item).strip()]
    if not commands:
        raise ValueError("请为 AOA 恢复选择含回放指令的配置")
    aoa_profile.parse_profile_commands(commands)
    profile_hid_options(profile.get("metadata", recovery.get("metadata") or {}))
    metadata = profile.get("metadata", recovery.get("metadata") or {})
    require_recovery_scene(metadata, commands, stage)
    firmware_compatibility(metadata, commands)
    raw_wait = recovery.get("wait_adb_seconds", profile.get("wait_adb_seconds", 60))
    if isinstance(raw_wait, bool) or not isinstance(raw_wait, (str, int)):
        raise ValueError("AOA recovery wait_adb_seconds must be an integer")
    wait = int(raw_wait)
    if not 1 <= wait <= 600:
        raise ValueError("AOA recovery wait_adb_seconds must be 1..600")
    recovery.update({
        "commands": commands, "commands_sha256": commands_digest(commands),
        "wait_adb_seconds": wait,
        "profile_id": profile.get("id", ""),
        "profile_revision": profile.get("revision", ""),
        "metadata": profile.get("metadata", recovery.get("metadata") or {}),
    })


def freeze_gsi_recovery(plan: dict, owner_id: str) -> None:
    """Never accept a caller-provided partition recovery snapshot."""
    gsi = plan.get("gsi")
    if not gsi:
        return
    gsi.pop("recovery", None)
    profile = gsi.get("recovery_profile")
    if not profile:
        return
    stage_plan = {"aoa": {"mode": "user_build_recovery", "profile": profile}}
    freeze_recovery(stage_plan, owner_id, stage="gsi_launcher")
    recovery = stage_plan["aoa"]
    declaration = partition_recovery_compatibility(recovery["metadata"], recovery["commands"])
    if not declaration:
        raise ValueError("Choose an owned AOA profile with a GSI compatibility declaration")
    known = gsi.get("sha256") or {}
    expected_kinds = set(known) | ({"vendor"} if gsi.get("vendor_from_build") else set())
    if (set(declaration["sha256"]) != expected_kinds
            or any(declaration["sha256"].get(key) != value for key, value in known.items())
            or declaration["gki"] != gsi.get("gki", True)
            or declaration["system_fingerprint"] != gsi.get("system_fingerprint", "")):
        raise ValueError("GSI recovery profile does not match the selected partition images")
    gsi["recovery"] = recovery


def validate_gsi_recovery_for_run(run: dict) -> None:
    from .executors import _run_result, _run_test_plan
    from .plan_models import partition_expected_hashes

    plan, state = _run_test_plan(run), _run_result(run)
    gsi = plan.get("gsi") or {}
    recovery = gsi.get("recovery") or {}
    if not recovery:
        raise ValueError("Post-GSI AOA requires an explicitly selected compatible recovery profile")
    declaration = partition_recovery_compatibility(recovery.get("metadata") or {}, recovery.get("commands") or [])
    require_partition_recovery_identity(declaration,
        base_sha256=(state.get("flash_receipt") or {}).get("firmware_sha256"),
        hashes=partition_expected_hashes(plan, state), gki=gsi.get("gki", True),
        system_fingerprint=gsi.get("system_fingerprint", ""))


class RecoveryExecutorMixin:
    def snapshot_devices(self, list_devices, worker_id: str, devices: list[dict], run: dict) -> list[dict]:
        """Freeze per-device USB/AOA identity; ``list_devices(worker_id)`` is the inventory read."""
        inventory = {item["id"]: item for item in list_devices(worker_id)}
        snapshots = [{"serial": item["id"], "usb_port_path": str(
            (inventory.get(item["id"], {}).get("properties") or {}).get("usb") or "")}
            for item in devices]
        from .executors import _run_test_plan

        requires_port = self.aoa_enabled(run) or _run_test_plan(run).get("bootloader", "keep") != "keep"
        if requires_port and any(not d["usb_port_path"] for d in snapshots):
            missing = ", ".join(d["serial"] for d in snapshots if not d["usb_port_path"])
            raise ValueError(
                "AOA recovery requires a frozen physical USB port before flashing; "
                f"devices without a port binding: {missing}"
            )
        if self.aoa_enabled(run):
            from features.devices import replay_mapping_options

            plan = _run_test_plan(run)
            profiles = [("", plan["aoa"])]
            gsi_recovery = (plan.get("gsi") or {}).get("recovery")
            if gsi_recovery:
                profiles.append(("gsi_", gsi_recovery))
            owner = str(run.get("created_by") or run.get("owner") or "")
            for prefix, recovery in profiles:
                commands = recovery.get("commands") or []
                metadata = recovery.get("metadata") or {}
                mode = profile_hid_options(metadata)["aoa_hid_touch_mode"]
                for snapshot in snapshots:
                    properties = inventory.get(snapshot["serial"], {}).get("properties") or {}
                    context = target_firmware_context(metadata, commands, properties.get("aoa_context") or {})
                    mappings = replay_mapping_options(metadata, context, owner, mode, commands=commands)
                    require_verified_recovery(commands, mappings, metadata)
                    snapshot[prefix + "aoa_mapping_options"] = mappings
                    snapshot[prefix + "aoa_firmware_compatibility"] = firmware_compatibility(metadata, commands)
        return snapshots

    @staticmethod
    def recovery_mapping_options(recovery: dict, identity: dict, *, prefix: str = "") -> dict:
        metadata = recovery.get("metadata") or {}
        commands = recovery.get("commands") or []
        frozen = identity.get(prefix + "aoa_mapping_options") or {}
        calibration = metadata.get("calibration") or {}
        if calibration.get("mapping") and not frozen.get("aoa_source_touch_mapping") and not frozen.get("aoa_semantic_plan"):
            raise ValueError("AOA mapping snapshot is missing; create a new run before flashing")
        mappings = mapping_options({**profile_hid_options(metadata), **frozen})
        # Forced playback changes the ADB skip behavior, not certification.
        # Apply ADR 0028 Revision 1 consistently to legacy coordinate profiles.
        # Dispatch separately requires confirmed same-run firmware evidence.
        require_verified_recovery(commands, mappings, metadata)
        if identity.get(prefix + "aoa_firmware_compatibility") != firmware_compatibility(metadata, commands):
            raise ValueError("AOA firmware compatibility snapshot changed; create a new run")
        return mappings

    def recovery_preflash_error(self, cluster, worker_id: str, run: dict) -> str:
        if not self.aoa_enabled(run):
            return ""
        devices = json.loads(run.get("devices_json") or "[]")
        if not devices or any(not item.get("usb_port_path") for item in devices):
            return "AOA recovery requires a frozen physical USB identity before flashing"
        worker = worker_record(cluster, worker_id) or {}
        capabilities = worker.get("capabilities") or {}
        if capabilities.get("aoa_identity_fencing_v1") is not True:
            return "Worker AOA safety contract is outdated; update the Worker before flashing"
        if capabilities.get("aoa_hid_modes_v1") is not True:
            return "Worker does not support explicit AOA HID modes; update it before flashing"
        from .executors import _run_test_plan

        plan = _run_test_plan(run)
        if ((plan.get("gsi") or plan.get("bootloader", "keep") != "keep")
                and worker_id != cluster.config.local_worker_id
                and capabilities.get("aoa_stage_recovery_v1") is not True):
            return "Worker does not support staged AOA recovery; update Worker before mutation"
        if plan.get("gsi") and worker_id != cluster.config.local_worker_id and capabilities.get("gsi_execution_evidence_v1") is not True:
            return "Worker does not support GSI execution evidence; update Worker before flashing"
        recovery = plan.get("aoa") or {}
        profiles = [("", recovery)]
        if (plan.get("gsi") or {}).get("recovery"):
            profiles.append(("gsi_", plan["gsi"]["recovery"]))
        options = [profile_hid_options(item.get("metadata")) for _, item in profiles]
        try:
            pairs = [(self.recovery_mapping_options(profile, item, prefix=prefix), item)
                     for prefix, profile in profiles for item in devices]
            mappings = [mapping for mapping, _ in pairs]
            from features.devices import validate_owned_semantic

            for mapping in mappings:
                validate_owned_semantic(mapping, str(run.get("created_by") or run.get("owner") or ""))
            from foundation.aoa_semantics import require_capture_capability

            for mapping, identity in pairs:
                if mapping.get("aoa_semantic_plan"):
                    require_capture_capability(mapping, capabilities, identity["serial"], identity["usb_port_path"])
        except (ValueError, ApiError) as exc:
            return str(exc)
        if any(item.get("aoa_semantic_plan") for item in mappings) and capabilities.get("aoa_semantic_v1") is not True:
            return "Worker does not support certified semantic recovery; update it before flashing"
        if (any(item.get("aoa_touch_mapping") or item.get("aoa_source_touch_mapping") for item in mappings)
                and capabilities.get("aoa_affine_mapping_v2") is not True):
            return "Worker AOA mapping protocol is outdated; update it before flashing"
        if any(option["aoa_hid_session_mode"] == "per_command" for option in options) and capabilities.get("aoa_per_command_v1") is not True:
            return "Worker does not support per-command AOA playback; update it before flashing"
        if (capabilities.get("aoa_usb_hid_v1") is not True
                or capabilities.get("aoa_record_input_v1") is not True):
            return "Worker AOA recovery requires pyusb and ADB before flashing"
        return ""

    def aoa_enabled(self, run: dict[str, Any]) -> bool:
        """AOA 恢复阶段开关：plan.aoa.mode == user_build_recovery 时启用。"""
        try:
            from .executors import _run_test_plan

            plan = _run_test_plan(run)
        except Exception:
            return False
        recovery = plan.get("aoa") if isinstance(plan.get("aoa"), dict) else {}
        return recovery.get("mode") == "user_build_recovery"

    def aoa_recover(self, run: dict[str, Any], *, stage: str = "") -> dict[str, Any]:
        """AOA 恢复阶段（ADR 0022）：user build 烧写后模拟 UI 打开 USB 调试。

        通过既有 device_action 通道派发 ``aoa_sequence``，payload 携带
        ``automation_run_id``：远程 Worker 路径由 Controller 按
        ``automation:{run_id}:aoa_sequence`` 派生 operation_id 做数据库层
        去重，派发成功但响应丢失后的重试收敛到同一条命令，不会重放
        USB 调试开关点击（run 侧仍以 ``aoa_command_id`` 持久化为准）。
        命令序列来自运行创建时冻结的 ``aoa.commands`` 快照，
        语法与摘要在 Controller 侧复核。
        """
        from .executors import _run_test_plan

        state = json.loads(run.get("result_json") or "{}")
        if state.get("stage_started_at"):
            started = parse_utc(state["stage_started_at"])
            if (utc_now() - started).total_seconds() > MAX_AOA_OPERATION_SECONDS:
                return {"success": False, "reconcile_required": True,
                        "error": "AOA recovery budget exceeded; inspect the operation before retrying"}
        plan = _run_test_plan(run)
        recovery = plan.get("aoa") if isinstance(plan.get("aoa"), dict) else {}
        if not recovery or recovery.get("mode") in {None, "", "off"}:
            return {"success": True, "skipped": True}
        from .executors import _run_devices

        devices = _run_devices(run)
        if len(devices) != 1:
            return {"success": False, "error": "AOA recovery requires exactly one device"}
        worker_id = str(run.get("worker_id") or "")
        identity = json.loads(run.get("devices_json") or "[]")[0]
        if not identity.get("usb_port_path"):
            return {"success": False, "error": "AOA run has no frozen physical USB identity"}

        command_id = str(run.get("aoa_command_id") or "")
        if stage:
            command_id = str((state.get(stage) or {}).get("command_id") or "")
            try:
                cluster = cluster_port.get_cluster_service()
                if not cluster_port.renew_reservation(cluster, str(run.get("device_reservation_id") or "")):
                    return {"success": False, "reconcile_required": True, "error": "Recovery reservation expired"}
                correlated = cluster_port.correlated_command(
                    cluster, worker_id, "device_action", "automation_recovery_id",
                    recovery_correlation(str(run["id"]), stage))
                if correlated:
                    if command_id and command_id != correlated.get("id"):
                        return {"success": False, "reconcile_required": True,
                                "error": "Recovery command identity mismatch"}
                    command_id = str(correlated.get("id") or "")
                elif command_id:
                    return {"success": False, "reconcile_required": True,
                            "error": "Recorded recovery command is missing"}
                if not command_id:
                    observed = self._verify_cluster_post_flash(run, worker_id, devices, {})
                    if observed.get("success") and observed.get("verified"):
                        return {"success": True, "aoa_result": {
                            "success": True, "adb_recovered": True, "adb_state": "device",
                            "skipped": True, "verification_source": "adb_getprop",
                            "observation": observed}}
                    inventory = {item["id"]: item for item in cluster_port.worker_devices(cluster, worker_id)}
                    target = inventory.get(devices[0]) or {}
                    port = str((target.get("properties") or {}).get("usb") or "")
                    if port and port != identity["usb_port_path"]:
                        return {"success": False, "reconcile_required": True,
                                "error": "Physical USB identity changed before recovery"}
                    if not target or not port or target.get("state") in {"fastboot", "loader", "maskrom", "unknown"}:
                        return {"success": True, "running": True, "error": "Waiting for the original Android device"}
            except Exception as exc:
                return {"success": True, "running": True, "poll_error": str(exc)}

        prefix = ""
        if stage and plan.get("gsi"):
            try:
                validate_gsi_recovery_for_run(run)
            except ValueError as exc:
                return {"success": False, "reconcile_required": True, "error": str(exc)}
            recovery = plan["gsi"]["recovery"]
            prefix = "gsi_"
        commands = [str(item) for item in recovery.get("commands") or []]
        if recovery.get("commands_sha256") != commands_digest(commands):
            return {"success": False, "error": "AOA snapshot missing or changed; create a new run"}
        if not commands:
            return {"success": False, "error": "AOA recovery has no commands configured"}
        try:
            from foundation import aoa_profile

            aoa_profile.parse_profile_commands(commands)
            mappings = self.recovery_mapping_options(recovery, identity, prefix=prefix)
            from features.devices import validate_owned_semantic

            validate_owned_semantic(mappings, str(run.get("created_by") or run.get("owner") or ""))
        except (ValueError, ApiError) as exc:
            return {"success": False, "error": str(exc)}
        wait_adb_seconds = int(recovery.get("wait_adb_seconds") or 0)

        if command_id:
            try:
                polled = self._json_response(self.session.get(
                    self._url(f"/api/cluster/commands/{command_id}"),
                    headers=self._auth_headers(run), timeout=30
                ))
            except Exception as exc:
                return {"success": True, "running": True, "command_id": command_id,
                        "poll_error": str(exc)}
            command = polled.get("response", {}).get("command") or polled.get("command") or {}
            status = str(command.get("status") or "")
            if status in {"queued", "delivered", "accepted", "running"}:
                stamp = command.get("created_at")
                if stamp:
                    created = parse_utc(str(stamp))
                    if (utc_now() - created).total_seconds() > MAX_AOA_OPERATION_SECONDS:
                        return {"success": False, "reconcile_required": True,
                                "error": "AOA operation exceeded its budget; inspect device before retrying",
                                "command_id": command_id}
                return {"success": True, "running": True, "command_id": command_id,
                        "command_status": status}
            if status != "completed":
                # 终态失败只有退出未确认时才需人工对账；已确认的失败必须能自动
                # 释放设备锁与预约，否则设备会因一次普通失败被持久占用。
                aoa_result = command.get("result") if isinstance(command.get("result"), dict) else {}
                unconfirmed = bool(
                    status not in {"failed", "cancelled"} or device_result_unconfirmed(aoa_result)
                )
                return {"success": False, "reconcile_required": unconfirmed,
                        "command_id": command_id, "aoa_result": aoa_result,
                        "error": command.get("error") or f"AOA recovery {status or 'unknown'}"}
            aoa_result = command.get("result")
            if not isinstance(aoa_result, dict):
                aoa_result = {}
            unconfirmed = device_result_unconfirmed(aoa_result)
            if aoa_result.get("success") is False or unconfirmed:
                return {
                    "success": False,
                    "command_id": command_id,
                    "error": aoa_result.get("error") or "AOA recovery result failed",
                    "aoa_result": aoa_result,
                    "reconcile_required": unconfirmed,
                }
            return {"success": True, "running": False, "command_id": command_id,
                    "aoa_result": aoa_result}

        response = None
        try:
            # /api/cluster/devices/actions 是 ClusterDeviceAction JSON 端点：
            # machine principal（ADR 0012）只能操作本 run 预约内的设备，
            # 设备租约由端点内的 claim 流程保证。
            response = self.session.post(
                self._url("/api/cluster/devices/actions"),
                json={
                    "worker_id": worker_id,
                    "devices": list(devices),
                    "action": "aoa_sequence",
                    "aoa_commands": commands,
                    **profile_hid_options(recovery.get("metadata")),
                    **mappings,
                    "wait_adb_seconds": max(wait_adb_seconds, 1),
                    "usb_port_path": str((json.loads(run.get("devices_json") or "[]")[0]).get("usb_port_path") or ""),
                    # 幂等重放键：远程路径按 run+action 派生确定性
                    # operation_id，响应丢失后的重试不再整段重放点击序列。
                    "automation_run_id": str(run.get("id") or ""),
                    **({"automation_recovery_stage": stage} if stage else {}),
                    **({"aoa_run_when_adb_online": True} if not stage and recovery.get("run_when_adb_online") else {}),
                },
                headers=self._auth_headers(run),
                timeout=30,
            )
            result = self._json_response(response)
        except Exception as exc:
            response_status = getattr(getattr(exc, "response", None), "status_code", 0) or getattr(response, "status_code", 0)
            if 400 <= response_status < 500:
                return {"success": False, "reconcile_required": True,
                        "error": f"AOA recovery request rejected (HTTP {response_status}): {exc}"}
            # The Controller may already have persisted and started the operation.
            # Follow the same operation key on the next tick; retain the reservation.
            return {"success": True, "running": True, "dispatch_error": str(exc)}
        command_id = str(
            result.get("response", {}).get("command_id") or result.get("command_id") or "")
        if not result.get("success"):
            return result
        if not command_id:
            return {"success": False, "reconcile_required": True, "error": "AOA recovery did not return a durable command id"}
        return {"success": True, "running": True, "command_id": command_id,
                "deduplicated": bool(result.get("response", {}).get("deduplicated"))}

    def verify_post_flash(self, run: dict[str, Any]) -> dict[str, Any]:
        from .executors import _run_devices, _run_test_plan

        flash = _run_test_plan(run).get("flash") or {}
        plan = _run_test_plan(run)
        expected = str(plan.get("retry_fingerprint") or "").strip()
        verify = {**(flash.get("verify") or {})}
        configured = str(verify.get("fingerprint") or "").strip()
        if expected and configured and expected != configured:
            return {"success": False, "retry": False,
                    "error": "Retry fingerprint conflicts with configured firmware identity"}
        environment = plan.get("retry_environment") or {}
        if (flash.get("mode") == "skip" and not expected and not environment
                and plan.get("bootloader", "keep") == "keep"):
            return {"success": True, "verified": True, "skipped": True}
        if expected:
            verify["fingerprint"] = expected
        checked = self._verify_cluster_post_flash(
            run, str(run.get("worker_id") or ""), _run_devices(run), verify)
        if checked.get("success") and environment and any(checked.get(key) != value for key, value in environment.items()):
            return {"success": False, "retry": False, "error": "Retry System/Vendor/Bootloader identity changed"}
        if checked.get("success") or not checked.get("retry"):
            return checked
        budget = max(60, int(verify.get("retries") or 30) * int(verify.get("retry_delay") or 10))
        state = json.loads(run.get("result_json") or "{}")
        started = parse_utc(str(state.get("stage_started_at") or run["updated_at"]))
        if (utc_now() - started).total_seconds() < budget:
            return {**checked, "success": True, "running": True}
        return checked
