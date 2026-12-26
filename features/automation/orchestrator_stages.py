"""Stage handlers extracted from AutomationOrchestrator._advance_run.

Each handler advances one active run status and delegates state transitions,
retries, and failure recording back to the owning ``AutomationOrchestrator``
instance so execution authority, lease heartbeats, and persistence remain
centralized in ``orchestrator.py``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from features.automation.artifacts import artifact_progress_callback
from features.automation.build_inputs import has_build_config
from features.automation.models import (
    RESUME_DEVICE_TARGET_STAGES,
    RUN_STATUS_ANALYSIS_FAILED,
    RUN_STATUS_ANALYZING,
    RUN_STATUS_AOA_FAILED,
    RUN_STATUS_AOA_RECOVERING,
    RUN_STATUS_ARTIFACT_FETCHING,
    RUN_STATUS_ARTIFACT_MISSING,
    RUN_STATUS_ARTIFACT_READY,
    RUN_STATUS_BOOTLOADER_PREPARING,
    RUN_STATUS_BOOTLOADER_VERIFYING,
    RUN_STATUS_COMPLETED,
    RUN_STATUS_DEVICE_LOCKED,
    RUN_STATUS_FAILED,
    RUN_STATUS_FLASH_COMPLETED,
    RUN_STATUS_FLASH_FAILED,
    RUN_STATUS_FLASH_VERIFIED,
    RUN_STATUS_FLASHING,
    RUN_STATUS_GSI_FLASHING,
    RUN_STATUS_GSI_VERIFYING,
    RUN_STATUS_JENKINS_BUILDING,
    RUN_STATUS_JENKINS_FAILED,
    RUN_STATUS_JENKINS_QUEUED,
    RUN_STATUS_POST_FLASH_VERIFYING,
    RUN_STATUS_QUEUED,
    RUN_STATUS_REPORT_COLLECTING,
    RUN_STATUS_REPORTING,
    RUN_STATUS_REPORTING_FAILED,
    RUN_STATUS_TEST_FAILED,
    RUN_STATUS_TEST_RUNNING,
    RUN_STATUS_TESTING,
    RUN_STATUS_WAITING_DEVICE,
    RUN_STATUS_WIFI_CONNECTING,
    RUN_STATUS_WIFI_FAILED,
    utc_now_iso,
)
from foundation.net.remote_execution import device_result_unconfirmed
from foundation.observability.timestamps import utc_iso, utc_now


def _run_has_build(run: dict[str, Any]) -> bool:
    try:
        plan = json.loads(run.get("test_plan_json") or "{}")
    except json.JSONDecodeError:
        return False
    return has_build_config(plan.get("build") if isinstance(plan, dict) else None)


def _run_flash_plan(run: dict[str, Any]) -> dict[str, Any]:
    try:
        plan = json.loads(run.get("test_plan_json") or "{}")
    except json.JSONDecodeError:
        return {}
    flash = plan.get("flash") if isinstance(plan, dict) else None
    return flash if isinstance(flash, dict) else {}


def _handle_queued(orch: Any, run: dict[str, Any]) -> dict[str, Any]:
    if run.get("jenkins_job") or _run_has_build(run):
        return orch._transition(run, RUN_STATUS_JENKINS_QUEUED, "Run is queued for firmware build")
    flash_plan = _run_flash_plan(run)
    if str(flash_plan.get("firmware_share_id") or "").strip():
        return orch._transition(
            run, RUN_STATUS_ARTIFACT_FETCHING, "Downloading firmware share to Controller",
        )
    return orch._transition(run, RUN_STATUS_WAITING_DEVICE, "Run is waiting for device selection")


def _handle_artifact_fetching(orch: Any, run: dict[str, Any]) -> dict[str, Any]:
    status = run["status"]
    claim_owner = run["lease_owner"]
    flash_plan = _run_flash_plan(run)
    share_id = str(flash_plan.get("firmware_share_id") or "").strip()
    progress_cb = artifact_progress_callback(orch.store, run["id"], claim_owner)
    if share_id:
        result = orch.executor.resolve_firmware_share(run, on_progress=progress_cb)
    else:
        stage_fn = getattr(orch.executor, "stage_build_artifact", None)
        if not callable(stage_fn):
            return orch._fail(
                run,
                RUN_STATUS_ARTIFACT_MISSING,
                "executor does not support controller artifact staging",
            )
        result = stage_fn(run, on_progress=progress_cb)
    # Callbacks may update counters or observe cancellation/claim loss.
    # Reload before merging results so the final snapshot survives.
    run = orch.store.get_run(run["id"]) or run
    if run["status"] != status or run.get("lease_owner") != claim_owner:
        return run
    if not result.get("success"):
        if result.get("retry") is True:
            return orch._retry_stage(run, result, RUN_STATUS_ARTIFACT_MISSING)
        return orch._fail(
            run, RUN_STATUS_ARTIFACT_MISSING,
            result.get("error", "firmware artifact staging failed"), result,
        )
    transition_kwargs: dict[str, Any] = {
        "result_json": orch._merged_result_json(run, result),
    }
    if share_id:
        transition_kwargs["artifact_url"] = result.get("artifact_url", "")
        transition_kwargs["artifact_path"] = result.get("artifact_path", "")
    stage_label = (
        "Firmware share staged on Controller"
        if share_id
        else "Build artifact staged on Controller"
    )
    return orch._transition(
        run, RUN_STATUS_WAITING_DEVICE,
        stage_label, result,
        **transition_kwargs,
    )


def _handle_jenkins_queued(orch: Any, run: dict[str, Any]) -> dict[str, Any]:
    status = run["status"]
    plan = json.loads(run.get("test_plan_json") or "{}")
    build = plan.get("build") if isinstance(plan.get("build"), dict) else {}
    ssh_build = build.get("provider") == "ssh" or bool(build.get("server_id"))
    if not ssh_build:
        # A Jenkins POST has no server-side idempotency key. Persist
        # intent before dispatch; a recovered claim must not send it again.
        if run.get("jenkins_queue_url") or run.get("jenkins_build_number"):
            return orch._transition(
                run, RUN_STATUS_JENKINS_BUILDING, "Recovered existing build receipt",
            )
        if orch._result_object(run).get("build_dispatch"):
            return orch._fail(
                run, RUN_STATUS_JENKINS_FAILED,
                "Jenkins dispatch receipt missing; reconcile before rerunning",
                {"reconcile_required": True},
            )
        current, applied = orch.store.update_run_if_status(
            run["id"], status, expected_lease_owner=run["lease_owner"],
            result_json=orch._merged_result_json(run, {"build_dispatch": {
                "provider": "jenkins", "requested_at": utc_now_iso(),
            }}),
        )
        if not applied or not orch._authority_confirmed(current):
            return current
        run = current
    try:
        result = orch.executor.trigger_build(run)
    except Exception:
        if ssh_build:
            raise
        return orch._fail(
            run, RUN_STATUS_JENKINS_FAILED,
            "Jenkins dispatch outcome is unknown; reconcile before rerunning",
            {"reconcile_required": True},
        )
    if not result.get("success"):
        return orch._fail(
            run, RUN_STATUS_JENKINS_FAILED, result.get("error", "Jenkins trigger failed"),
            {**result, **({} if ssh_build else {"reconcile_required": True})},
        )
    if not result.get("jenkins_queue_url") and not result.get("jenkins_build_number"):
        return orch._fail(
            run, RUN_STATUS_JENKINS_FAILED, "Build dispatch returned no durable receipt",
            {"reconcile_required": True},
        )
    return orch._transition(
        run,
        RUN_STATUS_JENKINS_BUILDING,
        "Firmware build triggered",
        result,
        jenkins_queue_url=result.get("jenkins_queue_url", ""),
        jenkins_build_number=result.get("jenkins_build_number", ""),
        jenkins_build_url=result.get("jenkins_build_url", ""),
    )


def _handle_jenkins_building(orch: Any, run: dict[str, Any]) -> dict[str, Any]:
    result = orch.executor.poll_build(run)
    if not result.get("success"):
        if result.get("retry") is True:
            return orch._retry_stage(run, result, RUN_STATUS_JENKINS_FAILED)
        return orch._fail(run, RUN_STATUS_JENKINS_FAILED, result.get("error", "Firmware build failed"), result)
    if result.get("building"):
        return orch._stay(
            run, "Firmware build is still running", result,
            jenkins_build_number=result.get("jenkins_build_number", run.get("jenkins_build_number", "")),
            jenkins_queue_url=result.get("jenkins_queue_url", run.get("jenkins_queue_url", "")),
        )
    if result.get("result") and result.get("result") != "SUCCESS":
        return orch._fail(run, RUN_STATUS_JENKINS_FAILED, f"Jenkins build result: {result.get('result')}", result)
    return orch._transition(
        run,
        RUN_STATUS_ARTIFACT_READY,
        "Firmware build completed",
        result,
        jenkins_queue_url=result.get("jenkins_queue_url", run.get("jenkins_queue_url", "")),
        jenkins_build_number=result.get("jenkins_build_number", run.get("jenkins_build_number", "")),
        jenkins_build_url=result.get("jenkins_build_url", run.get("jenkins_build_url", "")),
        artifact_url=result.get("artifact_url", run.get("artifact_url", "")),
        artifact_path=result.get("artifact_path", run.get("artifact_path", "")),
        result_json=orch._merged_result_json(run, {"build_receipt": {
            "job_id": result.get("jenkins_build_number", ""),
            "artifact_id": (result.get("artifact") or {}).get("artifact_id")
            or (result.get("artifact") or {}).get("id", ""),
            "artifact_sha256": (result.get("artifact") or {}).get("sha256", ""),
            "artifact_error": result.get("artifact_error", ""),
            **({"vendor_artifact": result["vendor_artifact"]} if result.get("vendor_artifact") else {}),
            "applied_gerrit_patch": (
                ((result.get("build") or {}).get("manifest") or {}).get("applied_gerrit_patch")
            ),
            "applied_gerrit_patches": (
                ((result.get("build") or {}).get("manifest") or {}).get("applied_gerrit_patches") or []
            ),
        }}),
        build_artifact_id=(
            (result.get("artifact") or {}).get("artifact_id")
            or (result.get("artifact") or {}).get("id", "")
            or (
                f"{result.get('jenkins_build_number', '')}:"
                f"{result.get('artifact_path') or result.get('artifact_url') or ''}"
            ).strip(":")
        ),
    )


def _handle_artifact_ready(orch: Any, run: dict[str, Any]) -> dict[str, Any]:
    result = orch.executor.select_artifact(run)
    if not result.get("success"):
        return orch._fail(run, RUN_STATUS_ARTIFACT_MISSING, result.get("error", "artifact missing"), result)
    staged_run = {
        **run,
        "artifact_url": result.get("artifact_url", run.get("artifact_url", "")),
        "artifact_path": result.get("artifact_path", run.get("artifact_path", "")),
    }
    needs_staging = getattr(orch.executor, "needs_controller_artifact_staging", None)
    if callable(needs_staging) and needs_staging(staged_run):
        return orch._transition(
            run,
            RUN_STATUS_ARTIFACT_FETCHING,
            "Staging build artifact on Controller",
            result,
            artifact_url=staged_run["artifact_url"],
            artifact_path=staged_run["artifact_path"],
        )
    return orch._transition(
        run,
        RUN_STATUS_WAITING_DEVICE,
        "Build artifact selected",
        result,
        artifact_url=result.get("artifact_url", ""),
        artifact_path=result.get("artifact_path", run.get("artifact_path", "")),
    )


def _handle_waiting_device(orch: Any, run: dict[str, Any]) -> dict[str, Any]:
    result = orch.executor.select_devices(run)
    if not result.get("success"):
        if result.get("retry"):
            # No idle devices yet — stay in waiting_device and let the
            # worker retry next tick. Worker enforces a timeout.
            return orch._stay(
                run, f"Waiting for devices: {result.get('error', '')}", result,
            )
        return orch._fail(run, RUN_STATUS_FAILED, result.get("error", "device selection failed"), result)
    devices = [dict(item) for item in result.get("devices") or []]
    return orch._transition(
        run,
        RUN_STATUS_DEVICE_LOCKED,
        "Devices selected and locked",
        result,
        devices_json=json.dumps(devices, ensure_ascii=False, separators=(",", ":")),
        worker_id=result.get("worker_id", run.get("worker_id", "")),
        device_reservation_id=result.get("reservation_id", ""),
    )


def _handle_device_locked(orch: Any, run: dict[str, Any]) -> dict[str, Any]:
    resume_target = str(orch._result_object(run).get("resume_target_stage") or "").strip()
    if resume_target in RESUME_DEVICE_TARGET_STAGES and resume_target != RUN_STATUS_FLASHING:
        return orch._transition(
            run,
            resume_target,
            f"Resuming from stage {resume_target}",
            result_json=orch._merged_result_json(run, {}, drop=("resume_target_stage",)),
        )
    return orch._transition(run, RUN_STATUS_FLASHING, "Starting firmware flash")


def _handle_flashing(orch: Any, run: dict[str, Any]) -> dict[str, Any]:
    result = orch.executor.flash(run)
    # Staging the firmware reports progress under the same run lease;
    # reload so the final transition merges the current counters.
    run = orch.store.get_run(run["id"]) or run
    if not result.get("success"):
        return orch._fail(run, RUN_STATUS_FLASH_FAILED, result.get("error", "flash failed"), result)
    flash_updates = {
        "flash_stage_id": result.get("stage_id", run.get("flash_stage_id", "")),
        "flash_command_id": result.get("command_id", run.get("flash_command_id", "")),
    }
    if result.get("running"):
        if result.get("firmware_sha256"):
            flash_updates["result_json"] = orch._merged_result_json(run, {"flash_staging": {
                "command_id": flash_updates["flash_command_id"],
                "stage_id": flash_updates["flash_stage_id"],
                "firmware_sha256": result["firmware_sha256"],
            }})
        return orch._stay(run, "Firmware flash is still running", result, **flash_updates)
    return orch._transition(
        run, RUN_STATUS_FLASH_COMPLETED, "Firmware flash completed", result,
        result_json=orch._merged_result_json(run, {"flash_receipt": {
            "command_id": flash_updates["flash_command_id"],
            "stage_id": flash_updates["flash_stage_id"],
            "firmware_sha256": result.get("firmware_sha256", ""),
            "skipped": result.get("skipped", False),
        }}),
        **flash_updates,
    )


def _handle_flash_completed_or_verified(orch: Any, run: dict[str, Any]) -> dict[str, Any]:
    status = run["status"]
    previous = json.loads(run.get("result_json") or "{}")
    if status == RUN_STATUS_FLASH_VERIFIED and previous.get("post_flash", {}).get("verified") is True:
        plan = json.loads(run.get("test_plan_json") or "{}")
        from features.automation.plan_models import workflow_wifi_ssid

        if plan.get("gsi") and previous.get("gsi_verified", {}).get("verified") is not True:
            gsi_cfg = plan.get("gsi") or {}
            has_debug_boot = bool(gsi_cfg.get("vendor_path") or gsi_cfg.get("vendor_from_build"))
            aoa_required = (plan.get("aoa") or {}).get("mode") == "user_build_recovery" or not has_debug_boot
            if aoa_required and (previous.get("aoa_result", {}).get("adb_recovered") is not True
                    or previous.get("aoa_result", {}).get("adb_state") != "device"):
                return orch._fail(run, RUN_STATUS_FLASH_FAILED, "GSI requires confirmed AOA USB debugging")
            return orch._transition(run, RUN_STATUS_GSI_FLASHING, "Applying GSI partition images")
        if (plan.get("bootloader", "keep") != "keep"
                and previous.get("bootloader_verified", {}).get("verified") is not True):
            return orch._transition(run, RUN_STATUS_BOOTLOADER_PREPARING, "Preparing Bootloader state")
        if workflow_wifi_ssid(plan):
            return orch._transition(run, RUN_STATUS_WIFI_CONNECTING, "Connecting and verifying Wi-Fi")
        if str(plan.get("test_mode") or "").strip().lower() == "skip":
            # 纯烧写/纯 AOA 工作流：固件身份校验通过即完成，不进测试。
            return orch._transition(
                run, RUN_STATUS_COMPLETED, "Flash-only run completed (test skipped)",
            )
        return orch._transition(run, RUN_STATUS_TESTING, "Starting GMS test")
    aoa_enabled = getattr(orch.executor, "aoa_enabled", None)
    if callable(aoa_enabled) and aoa_enabled(run):
        return orch._transition(run, RUN_STATUS_AOA_RECOVERING, "Starting AOA recovery")
    return orch._transition(run, RUN_STATUS_POST_FLASH_VERIFYING, "Verifying flashed firmware")


def _handle_post_flash_verifying(orch: Any, run: dict[str, Any]) -> dict[str, Any]:
    result = orch.executor.verify_post_flash(run)
    if result.get("running"):
        if result.get("retry") is True:
            verify = _run_flash_plan(run).get("verify") or {}
            retry_delay = max(1, int(verify.get("retry_delay") or 10))
            return orch._retry_stage(
                run, result, RUN_STATUS_FLASH_FAILED,
                max_attempts=max(1, int(verify.get("retries") or 30)),
                delay=retry_delay,
                initial_delay=min(2, retry_delay),
            )
        return orch._stay(run, "Waiting for post-flash verification", result)
    if result.get("success") is not True or result.get("verified") is not True:
        return orch._fail(
            run, RUN_STATUS_FLASH_FAILED,
            result.get("error", "post-flash verification failed"), result,
        )
    return orch._transition(
        run, RUN_STATUS_FLASH_VERIFIED, "Firmware identity verified", result,
        result_json=orch._merged_result_json(run, {"post_flash": result}),
    )


def _handle_aoa_recovering(orch: Any, run: dict[str, Any]) -> dict[str, Any]:
    result = orch.executor.aoa_recover(run)
    if not result.get("success"):
        return orch._fail(
            run, RUN_STATUS_AOA_FAILED,
            result.get("error", "AOA recovery failed"), result,
        )
    if result.get("running"):
        return orch._stay(
            run, "AOA recovery is still running", result,
            aoa_command_id=result.get("command_id", run.get("aoa_command_id", "")),
        )
    aoa_result = result.get("aoa_result")
    if not isinstance(aoa_result, dict):
        aoa_result = {}
    if (aoa_result.get("success") is not True
            or aoa_result.get("adb_recovered") is not True
            or aoa_result.get("adb_state") != "device"):
        # 命令已退出且确认时可直接释放设备；只有退出未确认才需要对账。
        return orch._fail(
            run, RUN_STATUS_AOA_FAILED,
            "AOA recovery did not verify ADB online",
            {**result, "reconcile_required":
             device_result_unconfirmed(result) or device_result_unconfirmed(aoa_result)},
        )
    skipped = aoa_result.get("skipped") is True
    if skipped and (json.loads(run["test_plan_json"]).get("aoa") or {}).get("run_when_adb_online"):
        return orch._fail(run, RUN_STATUS_AOA_FAILED, "Required AOA sequence was not played", result)
    return orch._transition(
        run, RUN_STATUS_POST_FLASH_VERIFYING,
        "ADB is already online, verifying firmware" if skipped
        else "AOA sequence completed, verifying firmware", result,
        result_json=orch._merged_result_json(run, {"aoa_result": aoa_result}),
        aoa_command_id=result.get("command_id", run.get("aoa_command_id", "")),
    )


def _handle_gsi_or_bootloader_preparing(orch: Any, run: dict[str, Any]) -> dict[str, Any]:
    gsi = run["status"] == RUN_STATUS_GSI_FLASHING
    execute = orch.executor.flash_partitions if gsi else orch.executor.prepare_bootloader
    result = execute(run)
    receipt_key = "gsi_receipt" if gsi else "bootloader_receipt"
    if result.get("success") is not True:
        return orch._fail(
            run, RUN_STATUS_FLASH_FAILED, result.get("error", "Device preparation failed"),
            {**result, "reconcile_required": device_result_unconfirmed(result)},
        )
    updates: dict[str, Any] = {"result_json": orch._merged_result_json(run, {receipt_key: result})}
    if result.get("running"):
        if result.get("dispatch_pending"):
            prev_receipt = orch._result_object(run).get(receipt_key) or {}
            poll_attempts = int(prev_receipt.get("dispatch_poll_attempts") or 0) + 1
            backoff_seconds = min(10, 2 * (2 ** (poll_attempts - 1)))
            updates["result_json"] = orch._merged_result_json(
                run, {receipt_key: {**result, "dispatch_poll_attempts": poll_attempts}},
            )
            updates["not_before"] = utc_iso(utc_now() + timedelta(seconds=backoff_seconds))
        return orch._stay(run, "Waiting for device preparation command", result, **updates)
    return orch._transition(
        run, RUN_STATUS_GSI_VERIFYING if gsi else RUN_STATUS_BOOTLOADER_VERIFYING,
        "Device preparation command completed", result, **updates,
    )


def _handle_gsi_or_bootloader_verifying(orch: Any, run: dict[str, Any]) -> dict[str, Any]:
    status = run["status"]
    recovery_key = "gsi_recovery" if status == RUN_STATUS_GSI_VERIFYING else "bootloader_recovery"
    previous = orch._result_object(run)
    aoa_enabled = getattr(orch.executor, "aoa_enabled", None)
    if callable(aoa_enabled) and aoa_enabled(run) and not (previous.get(recovery_key) or {}).get("verified"):
        result = orch.executor.aoa_recover(run, stage=recovery_key)
        if result.get("success") is not True:
            return orch._fail(
                run, RUN_STATUS_FLASH_FAILED, result.get("error", "Device recovery failed"),
                {**result, "reconcile_required": device_result_unconfirmed(result)},
            )
        checkpoint = {**(previous.get(recovery_key) or {}), **result}
        if result.get("running"):
            return orch._stay(
                run, "Waiting for post-mutation AOA recovery", result,
                result_json=orch._merged_result_json(run, {recovery_key: checkpoint}),
            )
        receipt = result.get("aoa_result") or {}
        if (receipt.get("success") is not True or receipt.get("adb_recovered") is not True
                or receipt.get("adb_state") != "device"):
            return orch._fail(
                run, RUN_STATUS_FLASH_FAILED, "Post-mutation ADB recovery not verified",
                {**result, "reconcile_required":
                 device_result_unconfirmed(result) or device_result_unconfirmed(receipt)},
            )
        return orch._stay(
            run, "Post-mutation device recovery verified", result,
            result_json=orch._merged_result_json(run, {
                recovery_key: {**checkpoint, "verified": True},
            }),
        )
    result = orch.executor.verify_partition_environment(run)
    if result.get("retry") is True:
        return orch._retry_stage(
            run, result, RUN_STATUS_FLASH_FAILED,
            max_attempts=30, delay=10, initial_delay=2,
            reconcile_on_exhaustion=False,
        )
    if result.get("success") is not True or result.get("verified") is not True:
        return orch._fail(
            run, RUN_STATUS_FLASH_FAILED, result.get("error", "Device identity not verified"),
            {**result, "reconcile_required": device_result_unconfirmed(result)},
        )
    key = "gsi_verified" if status == RUN_STATUS_GSI_VERIFYING else "bootloader_verified"
    return orch._transition(
        run, RUN_STATUS_FLASH_VERIFIED, "Device preparation verified", result,
        result_json=orch._merged_result_json(run, {key: result}),
    )


def _handle_wifi_connecting(orch: Any, run: dict[str, Any]) -> dict[str, Any]:
    result = orch.executor.connect_wifi(run)
    if result.get("retry") is True:
        return orch._retry_stage(run, result, RUN_STATUS_WIFI_FAILED)
    if result.get("running") and result.get("success") is True:
        return orch._stay(
            run, "Waiting for verified Wi-Fi connection", result,
            result_json=orch._merged_result_json(run, {"wifi_connection": result}),
        )
    if result.get("success") is not True or result.get("verified") is not True:
        return orch._fail(
            run, RUN_STATUS_WIFI_FAILED,
            result.get("error", "Wi-Fi connection was not verified"), result,
        )
    plan = json.loads(run.get("test_plan_json") or "{}")
    target = RUN_STATUS_COMPLETED if plan.get("test_mode") == "skip" else RUN_STATUS_TESTING
    return orch._transition(
        run, target, "Wi-Fi connection verified", result,
        result_json=orch._merged_result_json(run, {"wifi_connection": result}),
    )


def _handle_testing(orch: Any, run: dict[str, Any]) -> dict[str, Any]:
    result = orch.executor.start_test(run)
    if not result.get("success"):
        if result.get("retry") is True:
            return orch._retry_stage(
                run, result, RUN_STATUS_TEST_FAILED,
                max_attempts=3, delay=10, initial_delay=5,
                reconcile_on_exhaustion=True,
            )
        return orch._fail(run, RUN_STATUS_TEST_FAILED, result.get("error", "test failed"), result)
    return orch._transition(
        run, RUN_STATUS_TEST_RUNNING, "GMS test accepted and running", result,
        result_json=orch._merged_result_json(run, {"test_start": result}),
        cluster_job_id=result.get("cluster_job_id", ""),
        attempt_id=result.get("attempt_id", ""),
    )


def _handle_test_running(orch: Any, run: dict[str, Any]) -> dict[str, Any]:
    result = orch.executor.poll_test(run)
    if not result.get("success"):
        if result.get("retry") is True:
            return orch._retry_stage(
                run, result, RUN_STATUS_TEST_FAILED,
                max_attempts=6, delay=15, initial_delay=5,
                reconcile_on_exhaustion=True,
            )
        return orch._fail(run, RUN_STATUS_TEST_FAILED, result.get("error", "test failed"), result)
    if result.get("running"):
        if result.get("report_pending"):
            # The job is already completed; only its report index
            # is pending. Move to the dedicated read-only stage.
            return orch._transition(
                run, RUN_STATUS_REPORT_COLLECTING,
                "Test completed, waiting for report indexing", result,
                attempt_id=result.get("attempt_id", run.get("attempt_id", "")),
            )
        return orch._stay(
            run, "GMS test is still running", result,
            attempt_id=result.get("attempt_id", run.get("attempt_id", "")),
        )
    pending_report = result.pop("report", None)
    transition_kwargs: dict[str, Any] = {
        "report_timestamp": result.get("report_timestamp", ""),
        "report_id": result.get("report_id", ""),
        "attempt_id": result.get("attempt_id", run.get("attempt_id", "")),
    }
    if isinstance(pending_report, dict):
        transition_kwargs["result_json"] = orch._merged_result_json(
            run, {"_pending_report": pending_report},
        )
    return orch._transition(
        run,
        RUN_STATUS_REPORT_COLLECTING,
        "Test completed, collecting report",
        result,
        **transition_kwargs,
    )


def _handle_report_collecting(orch: Any, run: dict[str, Any]) -> dict[str, Any]:
    result = orch.executor.collect_report(run)
    if not result.get("success"):
        if result.get("retry") is True:
            return orch._retry_stage(run, result, RUN_STATUS_TEST_FAILED)
        return orch._fail(run, RUN_STATUS_TEST_FAILED, result.get("error", "report collection failed"), result)
    return orch._transition(
        run,
        RUN_STATUS_ANALYZING,
        "Report collected",
        result,
        report_timestamp=result.get("report_timestamp", ""),
        report_id=result.get("report_id", run.get("report_id", "")),
        test_summary_json=orch._report_snapshot(run, result.get("report") or {}, collected=True),
        result_json=orch._merged_result_json(
            run,
            {"report_receipt": result.get("provenance") or {}},
            drop=("_pending_report",),
        ),
    )


def _handle_analyzing(orch: Any, run: dict[str, Any]) -> dict[str, Any]:
    result = orch.executor.analyze_report(run)
    if not result.get("success"):
        if result.get("retry") is True:
            return orch._retry_stage(
                run, result, RUN_STATUS_ANALYSIS_FAILED,
                max_attempts=3, delay=15, initial_delay=5,
            )
        return orch._fail(
            run,
            RUN_STATUS_ANALYSIS_FAILED,
            result.get("error", "analysis failed"),
            result,
        )
    return orch._transition(
        run,
        RUN_STATUS_REPORTING,
        "Report analysis completed",
        result,
        result_json=orch._merged_result_json(run, {"analysis": result}),
        test_summary_json=orch._report_snapshot(run, result),
    )


def _handle_reporting(orch: Any, run: dict[str, Any]) -> dict[str, Any]:
    result = orch.executor.report_result(run)
    if not result.get("success"):
        return orch._fail(run, RUN_STATUS_REPORTING_FAILED, result.get("error", "result reporting failed"), result)
    return orch._transition(
        run,
        RUN_STATUS_COMPLETED,
        "Automation run completed",
        result,
        finished_at=utc_now_iso(),
    )


StageHandler = Callable[[Any, dict[str, Any]], dict[str, Any]]

STAGE_HANDLERS: dict[str, StageHandler] = {
    RUN_STATUS_QUEUED: _handle_queued,
    RUN_STATUS_ARTIFACT_FETCHING: _handle_artifact_fetching,
    RUN_STATUS_JENKINS_QUEUED: _handle_jenkins_queued,
    RUN_STATUS_JENKINS_BUILDING: _handle_jenkins_building,
    RUN_STATUS_ARTIFACT_READY: _handle_artifact_ready,
    RUN_STATUS_WAITING_DEVICE: _handle_waiting_device,
    RUN_STATUS_DEVICE_LOCKED: _handle_device_locked,
    RUN_STATUS_FLASHING: _handle_flashing,
    RUN_STATUS_FLASH_COMPLETED: _handle_flash_completed_or_verified,
    RUN_STATUS_FLASH_VERIFIED: _handle_flash_completed_or_verified,
    RUN_STATUS_POST_FLASH_VERIFYING: _handle_post_flash_verifying,
    RUN_STATUS_AOA_RECOVERING: _handle_aoa_recovering,
    RUN_STATUS_GSI_FLASHING: _handle_gsi_or_bootloader_preparing,
    RUN_STATUS_BOOTLOADER_PREPARING: _handle_gsi_or_bootloader_preparing,
    RUN_STATUS_GSI_VERIFYING: _handle_gsi_or_bootloader_verifying,
    RUN_STATUS_BOOTLOADER_VERIFYING: _handle_gsi_or_bootloader_verifying,
    RUN_STATUS_WIFI_CONNECTING: _handle_wifi_connecting,
    RUN_STATUS_TESTING: _handle_testing,
    RUN_STATUS_TEST_RUNNING: _handle_test_running,
    RUN_STATUS_REPORT_COLLECTING: _handle_report_collecting,
    RUN_STATUS_ANALYZING: _handle_analyzing,
    RUN_STATUS_REPORTING: _handle_reporting,
}


def dispatch_stage(orch: Any, run: dict[str, Any]) -> dict[str, Any]:
    """Dispatch one active run status to its dedicated stage handler."""
    status = run["status"]
    handler = STAGE_HANDLERS.get(status)
    if handler is None:
        return orch._fail(run, RUN_STATUS_FAILED, f"unsupported status: {status}", {})
    return handler(orch, run)
