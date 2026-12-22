"""State machine for automation runs."""

from __future__ import annotations

import json
import logging
import os
import socket
import sqlite3
import threading
import uuid
from typing import Any

from features.automation.artifacts import artifact_progress_callback
from features.automation.build_inputs import has_build_config
from features.automation.execution_fence import fence_is_current, fence_task_id, issue_fence
from features.automation.executors import AutomationExecutor
from features.automation.models import (
    RUN_STATUS_ANALYSIS_FAILED,
    RUN_STATUS_ANALYZING,
    RUN_STATUS_AOA_FAILED,
    RUN_STATUS_AOA_RECOVERING,
    RUN_STATUS_ARTIFACT_FETCHING,
    RUN_STATUS_ARTIFACT_MISSING,
    RUN_STATUS_ARTIFACT_READY,
    RUN_STATUS_BOOTLOADER_PREPARING,
    RUN_STATUS_BOOTLOADER_VERIFYING,
    RUN_STATUS_CANCELLED,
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
    TERMINAL_STATUSES,
    utc_now_iso,
)
from features.automation.repository import AutomationStore
from features.automation.run_history import report_snapshot
from features.automation.stage_retry import BoundedStageRetryPolicy, retry_policy_for
from foundation.error_model import ApiError
from foundation.remote_execution import device_result_unconfirmed
from foundation.task_mirror import bound_task_registry
from foundation.task_registry import TaskRegistryError
from foundation.timestamps import utc_iso, utc_now


logger = logging.getLogger(__name__)

# The domain lease lives 120s; renewing three times per window keeps a single
# transient failure from letting another attempt reclaim a live run.
HEARTBEAT_INTERVAL_SECONDS = 20
HEARTBEAT_FAILURE_LIMIT = 3

# Pure zero-I/O dispatch states: landing on one of these can immediately chain
# into the next active stage under the same lease when `chain_instant=True`.
_INSTANT_TRANSITION_STAGES = frozenset({
    RUN_STATUS_ARTIFACT_READY,
    RUN_STATUS_DEVICE_LOCKED,
    RUN_STATUS_FLASH_COMPLETED,
    RUN_STATUS_FLASH_VERIFIED,
})
_MAX_INSTANT_CHAIN_STEPS = 5
_STAGE_EXCEPTION_LIMIT = 3
_DEVICE_MUTATING_STAGES = frozenset({
    RUN_STATUS_FLASHING,
    RUN_STATUS_AOA_RECOVERING,
    RUN_STATUS_GSI_FLASHING,
    RUN_STATUS_GSI_VERIFYING,
    RUN_STATUS_BOOTLOADER_PREPARING,
    RUN_STATUS_BOOTLOADER_VERIFYING,
    RUN_STATUS_WIFI_CONNECTING,
    RUN_STATUS_TESTING,
    RUN_STATUS_TEST_RUNNING,
})


def _stage_failure_status(stage: str) -> str:
    if stage in {RUN_STATUS_JENKINS_QUEUED, RUN_STATUS_JENKINS_BUILDING}:
        return RUN_STATUS_JENKINS_FAILED
    if stage in {RUN_STATUS_ARTIFACT_READY, RUN_STATUS_ARTIFACT_FETCHING}:
        return RUN_STATUS_ARTIFACT_MISSING
    if stage == RUN_STATUS_AOA_RECOVERING:
        return RUN_STATUS_AOA_FAILED
    if stage == RUN_STATUS_WIFI_CONNECTING:
        return RUN_STATUS_WIFI_FAILED
    if stage in {
        RUN_STATUS_FLASHING,
        RUN_STATUS_FLASH_COMPLETED,
        RUN_STATUS_POST_FLASH_VERIFYING,
        RUN_STATUS_FLASH_VERIFIED,
        RUN_STATUS_GSI_FLASHING,
        RUN_STATUS_GSI_VERIFYING,
        RUN_STATUS_BOOTLOADER_PREPARING,
        RUN_STATUS_BOOTLOADER_VERIFYING,
    }:
        return RUN_STATUS_FLASH_FAILED
    if stage in {RUN_STATUS_TESTING, RUN_STATUS_TEST_RUNNING, RUN_STATUS_REPORT_COLLECTING}:
        return RUN_STATUS_TEST_FAILED
    if stage == RUN_STATUS_ANALYZING:
        return RUN_STATUS_ANALYSIS_FAILED
    if stage == RUN_STATUS_REPORTING:
        return RUN_STATUS_REPORTING_FAILED
    return RUN_STATUS_FAILED


def _run_has_build(run: dict[str, Any]) -> bool:
    try:
        plan = json.loads(run.get("test_plan_json") or "{}")
    except json.JSONDecodeError:
        return False
    build = plan.get("build") if isinstance(plan.get("build"), dict) else {}
    return has_build_config(build)


def _run_flash_plan(run: dict[str, Any]) -> dict[str, Any]:
    try:
        plan = json.loads(run.get("test_plan_json") or "{}")
    except json.JSONDecodeError:
        return {}
    flash = plan.get("flash") if isinstance(plan.get("flash"), dict) else {}
    return flash


class AutomationOrchestrator:
    def __init__(self, store: AutomationStore, executor: AutomationExecutor):
        self.store = store
        self.executor = executor
        # Diagnostic label only: the execution authority is the fence token the
        # shared registry issues for each attempt.
        self.claim_owner = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        self.last_advance_transitioned = False

    def advance_next(
        self,
        *,
        exclude_ids: set[str] | list[str] | tuple[str, ...] | None = None,
        chain_instant: bool = False,
    ) -> dict[str, Any] | None:
        run = (
            self.store.claim_next_active(issue_fence, exclude_ids=exclude_ids)
            if exclude_ids
            else self.store.claim_next_active(issue_fence)
        )
        if not run:
            self.last_advance_transitioned = False
            return None
        before_status = run.get("status")
        before_version = int(run.get("state_version") or 0)
        try:
            updated = self._advance_with_heartbeat(run, chain_instant=chain_instant)
            self.last_advance_transitioned = bool(
                updated
                and (
                    updated.get("status") != before_status
                    or int(updated.get("state_version") or 0) != before_version
                    or updated.get("status") in TERMINAL_STATUSES
                )
            )
            return updated
        finally:
            self.store.release_claim(run["id"], run["lease_owner"])

    def advance_run(self, run_id: str) -> dict[str, Any]:
        run = self.store.get_run(run_id)
        if not run:
            raise ValueError(f"automation run not found: {run_id}")
        if run["status"] in TERMINAL_STATUSES:
            return run

        claimed = self.store.claim_run(run_id, issue_fence)
        if claimed is None:
            return self.store.get_run(run_id) or run
        try:
            return self._advance_with_heartbeat(claimed)
        finally:
            self.store.release_claim(run_id, claimed.get("lease_owner") or "")

    def _record_heartbeat_event(
        self, run: dict[str, Any], *, message: str, payload: dict[str, Any],
    ) -> None:
        """Surface lease-renewal trouble in the run's system stream, best effort."""
        try:
            self.store.record_system_event(
                run_id=str(run["id"]),
                component='controller',
                stage=str(run.get("status") or ''),
                level='warning',
                source='lease',
                message=message,
                payload=payload,
                trace_id=str(run.get("trace_id") or run["id"]),
                dedup_key=(
                    f"heartbeat:{run['id']}:{int(run.get('execution_generation') or 0)}:"
                    f"{payload.get('failures') or 'lost'}"
                ),
            )
        except Exception:
            logger.warning(
                "Failed to record automation lease event for %s", run.get("id"), exc_info=True,
            )

    def _advance_with_heartbeat(
        self, run: dict[str, Any], *, chain_instant: bool = False,
    ) -> dict[str, Any]:
        """Keep the run claim alive during long build, upload and analysis calls.

        A heartbeat observes a lost claim or stops after repeated renewal
        failures: either way the attempt is marked dead, its side effects must
        stop and the current row owner stays authoritative. Failed renewals are
        recorded in the run's system log so a silent lease loss is explainable.
        """
        stopped = threading.Event()
        fence_token = run["lease_owner"]
        claim_lost = threading.Event()

        def renew() -> None:
            failures = 0
            while not stopped.wait(HEARTBEAT_INTERVAL_SECONDS):
                try:
                    renewed = self.store.renew_claim(run["id"], fence_token)
                except Exception as exc:
                    failures += 1
                    logger.warning(
                        "Failed to renew automation claim for %s", run["id"],
                        exc_info=True,
                    )
                    if failures < HEARTBEAT_FAILURE_LIMIT:
                        continue
                    claim_lost.set()
                    self._record_heartbeat_event(
                        run,
                        message='自动化执行租约续期连续失败，本次推进停止',
                        payload={'failures': failures, 'error': str(exc)[:200]},
                    )
                    return
                failures = 0
                if not renewed:
                    claim_lost.set()
                    self._record_heartbeat_event(
                        run,
                        message='自动化执行租约已失效或被其他执行者接管',
                        payload={
                            'generation': int(run.get('execution_generation') or 0),
                            'status': str(run.get('status') or ''),
                        },
                    )
                    return

        heartbeat = threading.Thread(
            target=renew,
            name=f"AutomationClaim-{run['id']}",
            daemon=True,
        )
        heartbeat.start()
        try:
            current_run = run
            try:
                result = self._advance_run(current_run)
            except Exception as exc:
                result = self._handle_stage_exception(current_run, exc)
            steps = 1
            while (
                chain_instant
                and steps < _MAX_INSTANT_CHAIN_STEPS
                and not claim_lost.is_set()
                and isinstance(result, dict)
                and result.get("status") != current_run.get("status")
                and result.get("status") in _INSTANT_TRANSITION_STAGES
                and not result.get("not_before")
                and result.get("lease_owner") == fence_token
            ):
                current_run = result
                try:
                    result = self._advance_run(current_run)
                except Exception as exc:
                    result = self._handle_stage_exception(current_run, exc)
                    break
                steps += 1
            if claim_lost.is_set():
                # The lease was lost while a stage was in flight; the current
                # row (owned by whoever holds it now) is the authoritative view.
                current = self.store.get_run(run["id"])
                if current is not None and current.get("lease_owner") != fence_token:
                    logger.warning(
                        "Automation run %s was reclaimed after its claim was lost", run["id"],
                    )
                    return current
            return result
        finally:
            stopped.set()
            heartbeat.join(timeout=1)

    def _domain_lease_live(self, run: dict[str, Any]) -> bool:
        """True when the current domain row still grants this attempt its lease.

        Re-reads the row instead of trusting the caller's snapshot: a stale
        snapshot can carry a lease that another attempt has already replaced.
        """
        current = self.store.get_run(str(run.get("id") or ""))
        if current is None or not run.get("lease_owner"):
            return False
        if any(current.get(key) != run.get(key) for key in (
            "lease_owner", "execution_generation", "created_by", "actor_id", "status",
        )):
            return False
        return not AutomationStore.lease_expired(str(current.get("lease_expires_at") or ""))

    def _authority_confirmed(self, run: dict[str, Any]) -> bool:
        """Both witnesses agree this attempt may act: the domain lease and the registry.

        The registry alone is not enough (it cannot see a domain lease that
        was already handed to a successor within the same generation window),
        and the row alone is not enough (its copy can outlive the registry's
        issuance). Side effects, cancellation and resource release require both.
        """
        return fence_is_current(run) and self._domain_lease_live(run)

    def release_orphaned_claims(self, *, limit: int = 50) -> list[str]:
        """Retire expired claims the registry proves are superseded.

        Superseded means the registry answers with a different fence or
        generation for this task. An *unavailable* registry (locked database,
        I/O failure) is not evidence: those rows are skipped and retried on a
        later pass, so a transient error never deletes a claim. Pages advance
        by the sort key, so one undecided row cannot starve the scan.
        """
        released: list[str] = []
        after: tuple[str, str] | None = None
        limit = min(500, max(1, limit))
        while True:
            rows = self.store.stale_claim_candidates(after=after, limit=limit)
            if not rows:
                break
            for row in rows:
                after = (str(row.get("lease_expires_at") or ""), str(row.get("id") or ""))
                token = str(row.get("lease_owner") or "")
                if not token:
                    continue
                registry = bound_task_registry()
                if registry is None:
                    continue
                owner_id = str(row.get("created_by") or "")
                generation = int(row.get("execution_generation") or 0)
                task_id = fence_task_id(str(row["id"]), owner_id) if owner_id else ""
                if not task_id:
                    continue
                try:
                    projection = registry.domain_projection_state(task_id, owner_id=owner_id)
                except (TaskRegistryError, OSError, sqlite3.Error):
                    # Unavailable: not evidence of supersession.
                    logger.warning(
                        "Skipping orphan scan for %s: registry unreadable", row["id"],
                    )
                    continue
                if projection is None:
                    # Missing projection: the registry never knew this run (or
                    # the mirror is still pending). Without a witness there is
                    # no supersession proof, so the row keeps its claim.
                    continue
                superseded = (
                    int(projection["generation"]) > generation
                    or (int(projection["generation"]) == generation
                        and bool(projection["fence_token"]) and projection["fence_token"] != token)
                )
                if not superseded:
                    continue
                if self.store.release_stale_claim(
                    str(row["id"]), token=token, reason="superseded_registry_fence",
                ):
                    released.append(str(row["id"]))
            if len(rows) < limit:
                break
        return released

    def _advance_run(self, run: dict[str, Any]) -> dict[str, Any]:
        if run["status"] in TERMINAL_STATUSES:
            return run
        if not self._authority_confirmed(run):
            # Every branch below performs a side effect (remote stop
            # confirmation included). Reaching one requires both witnesses —
            # the registry fence and a live domain lease on the current row —
            # so a stale or superseded attempt never enters them.
            logger.warning(
                "Refusing to advance automation run %s: execution authority is not current", run["id"],
            )
            return self.store.get_run(run["id"]) or run
        if self._remote_stop_pending(run):
            return self._confirm_pending_stop(run)

        status = run["status"]
        if status == RUN_STATUS_QUEUED:
            if run.get("jenkins_job") or _run_has_build(run):
                return self._transition(run, RUN_STATUS_JENKINS_QUEUED, "Run is queued for firmware build")
            flash_plan = _run_flash_plan(run)
            if str(flash_plan.get("firmware_share_id") or "").strip():
                return self._transition(
                    run, RUN_STATUS_ARTIFACT_FETCHING, "Downloading firmware share to Controller",
                )
            return self._transition(run, RUN_STATUS_WAITING_DEVICE, "Run is waiting for device selection")
        if status == RUN_STATUS_ARTIFACT_FETCHING:
            claim_owner = run["lease_owner"]
            flash_plan = _run_flash_plan(run)
            share_id = str(flash_plan.get("firmware_share_id") or "").strip()
            progress_cb = artifact_progress_callback(self.store, run["id"], claim_owner)
            if share_id:
                result = self.executor.resolve_firmware_share(run, on_progress=progress_cb)
            else:
                stage_fn = getattr(self.executor, "stage_build_artifact", None)
                if not callable(stage_fn):
                    return self._fail(
                        run,
                        RUN_STATUS_ARTIFACT_MISSING,
                        "executor does not support controller artifact staging",
                    )
                result = stage_fn(run, on_progress=progress_cb)
            # Callbacks may update counters or observe cancellation/claim loss.
            # Reload before merging results so the final snapshot survives.
            run = self.store.get_run(run["id"]) or run
            if run["status"] != status or run.get("lease_owner") != claim_owner:
                return run
            if not result.get("success"):
                if result.get("retry") is True:
                    return self._retry_stage(
                        run, result, RUN_STATUS_ARTIFACT_MISSING,
                    )
                return self._fail(
                    run, RUN_STATUS_ARTIFACT_MISSING,
                    result.get("error", "firmware artifact staging failed"), result,
                )
            transition_kwargs: dict[str, Any] = {
                "result_json": self._merged_result_json(run, result),
            }
            if share_id:
                transition_kwargs["artifact_url"] = result.get("artifact_url", "")
                transition_kwargs["artifact_path"] = result.get("artifact_path", "")
            stage_label = (
                "Firmware share staged on Controller"
                if share_id
                else "Build artifact staged on Controller"
            )
            return self._transition(
                run, RUN_STATUS_WAITING_DEVICE,
                stage_label, result,
                **transition_kwargs,
            )
        if status == RUN_STATUS_JENKINS_QUEUED:
            plan = json.loads(run.get("test_plan_json") or "{}")
            build = plan.get("build") if isinstance(plan.get("build"), dict) else {}
            ssh_build = build.get("provider") == "ssh" or bool(build.get("server_id"))
            if not ssh_build:
                # A Jenkins POST has no server-side idempotency key. Persist
                # intent before dispatch; a recovered claim must not send it again.
                if run.get("jenkins_queue_url") or run.get("jenkins_build_number"):
                    return self._transition(
                        run, RUN_STATUS_JENKINS_BUILDING, "Recovered existing build receipt",
                    )
                if self._result_object(run).get("build_dispatch"):
                    return self._fail(
                        run, RUN_STATUS_JENKINS_FAILED,
                        "Jenkins dispatch receipt missing; reconcile before rerunning",
                        {"reconcile_required": True},
                    )
                current, applied = self.store.update_run_if_status(
                    run["id"], status, expected_lease_owner=run["lease_owner"],
                    result_json=self._merged_result_json(run, {"build_dispatch": {
                        "provider": "jenkins", "requested_at": utc_now_iso(),
                    }}),
                )
                if not applied or not self._authority_confirmed(current):
                    return current
                run = current
            try:
                result = self.executor.trigger_build(run)
            except Exception:
                if ssh_build:
                    raise
                return self._fail(
                    run, RUN_STATUS_JENKINS_FAILED,
                    "Jenkins dispatch outcome is unknown; reconcile before rerunning",
                    {"reconcile_required": True},
                )
            if not result.get("success"):
                return self._fail(run, RUN_STATUS_JENKINS_FAILED, result.get("error", "Jenkins trigger failed"),
                                  {**result, **({} if ssh_build else {"reconcile_required": True})})
            if not result.get("jenkins_queue_url") and not result.get("jenkins_build_number"):
                return self._fail(
                    run, RUN_STATUS_JENKINS_FAILED, "Build dispatch returned no durable receipt",
                    {"reconcile_required": True},
                )
            return self._transition(
                run,
                RUN_STATUS_JENKINS_BUILDING,
                "Firmware build triggered",
                result,
                jenkins_queue_url=result.get("jenkins_queue_url", ""),
                jenkins_build_number=result.get("jenkins_build_number", ""),
                jenkins_build_url=result.get("jenkins_build_url", ""),
            )
        if status == RUN_STATUS_JENKINS_BUILDING:
            result = self.executor.poll_build(run)
            if not result.get("success"):
                if result.get("retry") is True:
                    return self._retry_stage(
                        run, result, RUN_STATUS_JENKINS_FAILED,
                    )
                return self._fail(run, RUN_STATUS_JENKINS_FAILED, result.get("error", "Firmware build failed"), result)
            if result.get("building"):
                return self._stay(run, "Firmware build is still running", result,
                                  jenkins_build_number=result.get("jenkins_build_number", run.get("jenkins_build_number", "")),
                                  jenkins_queue_url=result.get("jenkins_queue_url", run.get("jenkins_queue_url", "")))
            if result.get("result") and result.get("result") != "SUCCESS":
                return self._fail(run, RUN_STATUS_JENKINS_FAILED, f"Jenkins build result: {result.get('result')}", result)
            return self._transition(
                run,
                RUN_STATUS_ARTIFACT_READY,
                "Firmware build completed",
                result,
                jenkins_queue_url=result.get("jenkins_queue_url", run.get("jenkins_queue_url", "")),
                jenkins_build_number=result.get("jenkins_build_number", run.get("jenkins_build_number", "")),
                jenkins_build_url=result.get("jenkins_build_url", run.get("jenkins_build_url", "")),
                artifact_url=result.get("artifact_url", run.get("artifact_url", "")),
                artifact_path=result.get("artifact_path", run.get("artifact_path", "")),
                result_json=self._merged_result_json(run, {"build_receipt": {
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
        if status == RUN_STATUS_ARTIFACT_READY:
            result = self.executor.select_artifact(run)
            if not result.get("success"):
                return self._fail(run, RUN_STATUS_ARTIFACT_MISSING, result.get("error", "artifact missing"), result)
            staged_run = {
                **run,
                "artifact_url": result.get("artifact_url", run.get("artifact_url", "")),
                "artifact_path": result.get("artifact_path", run.get("artifact_path", "")),
            }
            needs_staging = getattr(self.executor, "needs_controller_artifact_staging", None)
            if callable(needs_staging) and needs_staging(staged_run):
                return self._transition(
                    run,
                    RUN_STATUS_ARTIFACT_FETCHING,
                    "Staging build artifact on Controller",
                    result,
                    artifact_url=staged_run["artifact_url"],
                    artifact_path=staged_run["artifact_path"],
                )
            return self._transition(
                run,
                RUN_STATUS_WAITING_DEVICE,
                "Build artifact selected",
                result,
                artifact_url=result.get("artifact_url", ""),
                artifact_path=result.get("artifact_path", run.get("artifact_path", "")),
            )
        if status == RUN_STATUS_WAITING_DEVICE:
            result = self.executor.select_devices(run)
            if not result.get("success"):
                if result.get("retry"):
                    # No idle devices yet — stay in waiting_device and let the
                    # worker retry next tick. Worker enforces a timeout.
                    return self._stay(
                        run, f"Waiting for devices: {result.get('error', '')}", result
                    )
                return self._fail(run, RUN_STATUS_FAILED, result.get("error", "device selection failed"), result)
            devices = [dict(item) for item in result.get("devices") or []]
            return self._transition(
                run,
                RUN_STATUS_DEVICE_LOCKED,
                "Devices selected and locked",
                result,
                devices_json=json.dumps(devices, ensure_ascii=False, separators=(",", ":")),
                worker_id=result.get("worker_id", run.get("worker_id", "")),
                device_reservation_id=result.get("reservation_id", ""),
            )
        if status == RUN_STATUS_DEVICE_LOCKED:
            return self._transition(run, RUN_STATUS_FLASHING, "Starting firmware flash")
        if status == RUN_STATUS_FLASHING:
            result = self.executor.flash(run)
            # Staging the firmware reports progress under the same run lease;
            # reload so the final transition merges the current counters.
            run = self.store.get_run(run["id"]) or run
            if not result.get("success"):
                return self._fail(run, RUN_STATUS_FLASH_FAILED, result.get("error", "flash failed"), result)
            flash_updates = {
                "flash_stage_id": result.get("stage_id", run.get("flash_stage_id", "")),
                "flash_command_id": result.get("command_id", run.get("flash_command_id", "")),
            }
            if result.get("running"):
                if result.get("firmware_sha256"):
                    flash_updates["result_json"] = self._merged_result_json(run, {"flash_staging": {
                        "command_id": flash_updates["flash_command_id"],
                        "stage_id": flash_updates["flash_stage_id"],
                        "firmware_sha256": result["firmware_sha256"],
                    }})
                return self._stay(
                    run, "Firmware flash is still running", result, **flash_updates
                )
            return self._transition(
                run, RUN_STATUS_FLASH_COMPLETED, "Firmware flash completed", result,
                result_json=self._merged_result_json(run, {"flash_receipt": {
                    "command_id": flash_updates["flash_command_id"],
                    "stage_id": flash_updates["flash_stage_id"],
                    "firmware_sha256": result.get("firmware_sha256", ""),
                    "skipped": result.get("skipped", False),
                }}),
                **flash_updates,
            )
        if status in {RUN_STATUS_FLASH_COMPLETED, RUN_STATUS_FLASH_VERIFIED}:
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
                        return self._fail(run, RUN_STATUS_FLASH_FAILED, "GSI requires confirmed AOA USB debugging")
                    return self._transition(run, RUN_STATUS_GSI_FLASHING, "Applying GSI partition images")
                if (plan.get("bootloader", "keep") != "keep"
                        and previous.get("bootloader_verified", {}).get("verified") is not True):
                    return self._transition(run, RUN_STATUS_BOOTLOADER_PREPARING, "Preparing Bootloader state")
                if workflow_wifi_ssid(plan):
                    return self._transition(run, RUN_STATUS_WIFI_CONNECTING, "Connecting and verifying Wi-Fi")
                if str(plan.get("test_mode") or "").strip().lower() == "skip":
                    # 纯烧写/纯 AOA 工作流：固件身份校验通过即完成，不进测试。
                    return self._transition(
                        run, RUN_STATUS_COMPLETED, "Flash-only run completed (test skipped)"
                    )
                return self._transition(run, RUN_STATUS_TESTING, "Starting GMS test")
            aoa_enabled = getattr(self.executor, "aoa_enabled", None)
            if callable(aoa_enabled) and aoa_enabled(run):
                return self._transition(run, RUN_STATUS_AOA_RECOVERING, "Starting AOA recovery")
            return self._transition(run, RUN_STATUS_POST_FLASH_VERIFYING, "Verifying flashed firmware")
        if status == RUN_STATUS_POST_FLASH_VERIFYING:
            result = self.executor.verify_post_flash(run)
            if result.get("running"):
                if result.get("retry") is True:
                    verify = _run_flash_plan(run).get("verify") or {}
                    retry_delay = max(1, int(verify.get("retry_delay") or 10))
                    return self._retry_stage(
                        run, result, RUN_STATUS_FLASH_FAILED,
                        max_attempts=max(1, int(verify.get("retries") or 30)),
                        delay=retry_delay,
                        initial_delay=min(2, retry_delay),
                    )
                return self._stay(run, "Waiting for post-flash verification", result)
            if result.get("success") is not True or result.get("verified") is not True:
                return self._fail(run, RUN_STATUS_FLASH_FAILED,
                                  result.get("error", "post-flash verification failed"), result)
            return self._transition(
                run, RUN_STATUS_FLASH_VERIFIED, "Firmware identity verified", result,
                result_json=self._merged_result_json(run, {"post_flash": result}),
            )
        if status == RUN_STATUS_AOA_RECOVERING:
            result = self.executor.aoa_recover(run)
            if not result.get("success"):
                return self._fail(run, RUN_STATUS_AOA_FAILED,
                                  result.get("error", "AOA recovery failed"), result)
            if result.get("running"):
                return self._stay(run, "AOA recovery is still running", result,
                                  aoa_command_id=result.get("command_id",
                                                            run.get("aoa_command_id", "")))
            aoa_result = result.get("aoa_result")
            if not isinstance(aoa_result, dict):
                aoa_result = {}
            if (aoa_result.get("success") is not True
                    or aoa_result.get("adb_recovered") is not True
                    or aoa_result.get("adb_state") != "device"):
                # 命令已退出且确认时可直接释放设备；只有退出未确认才需要对账。
                return self._fail(run, RUN_STATUS_AOA_FAILED,
                                  "AOA recovery did not verify ADB online",
                                  {**result, "reconcile_required":
                                   device_result_unconfirmed(result) or device_result_unconfirmed(aoa_result)})
            skipped = aoa_result.get("skipped") is True
            if skipped and (json.loads(run["test_plan_json"]).get("aoa") or {}).get("run_when_adb_online"):
                return self._fail(run, RUN_STATUS_AOA_FAILED, "Required AOA sequence was not played", result)
            return self._transition(
                run, RUN_STATUS_POST_FLASH_VERIFYING,
                "ADB is already online, verifying firmware" if skipped
                else "AOA sequence completed, verifying firmware", result,
                result_json=self._merged_result_json(run, {"aoa_result": aoa_result}),
                aoa_command_id=result.get("command_id", run.get("aoa_command_id", "")),
            )
        if status in {RUN_STATUS_GSI_FLASHING, RUN_STATUS_BOOTLOADER_PREPARING}:
            gsi = status == RUN_STATUS_GSI_FLASHING
            execute = self.executor.flash_partitions if gsi else self.executor.prepare_bootloader
            result = execute(run)
            receipt_key = "gsi_receipt" if gsi else "bootloader_receipt"
            if result.get("success") is not True:
                return self._fail(run, RUN_STATUS_FLASH_FAILED, result.get("error", "Device preparation failed"),
                                  {**result, "reconcile_required": device_result_unconfirmed(result)})
            updates = {"result_json": self._merged_result_json(run, {receipt_key: result})}
            if result.get("running"):
                if result.get("dispatch_pending"):
                    from datetime import timedelta

                    from foundation.timestamps import utc_iso, utc_now

                    prev_receipt = self._result_object(run).get(receipt_key) or {}
                    poll_attempts = int(prev_receipt.get("dispatch_poll_attempts") or 0) + 1
                    backoff_seconds = min(10, 2 * (2 ** (poll_attempts - 1)))
                    updates["result_json"] = self._merged_result_json(
                        run, {receipt_key: {**result, "dispatch_poll_attempts": poll_attempts}},
                    )
                    updates["not_before"] = utc_iso(utc_now() + timedelta(seconds=backoff_seconds))
                return self._stay(run, "Waiting for device preparation command", result, **updates)
            return self._transition(run, RUN_STATUS_GSI_VERIFYING if gsi else RUN_STATUS_BOOTLOADER_VERIFYING,
                                    "Device preparation command completed", result, **updates)
        if status in {RUN_STATUS_GSI_VERIFYING, RUN_STATUS_BOOTLOADER_VERIFYING}:
            recovery_key = "gsi_recovery" if status == RUN_STATUS_GSI_VERIFYING else "bootloader_recovery"
            previous = self._result_object(run)
            aoa_enabled = getattr(self.executor, "aoa_enabled", None)
            if callable(aoa_enabled) and aoa_enabled(run) and not (previous.get(recovery_key) or {}).get("verified"):
                result = self.executor.aoa_recover(run, stage=recovery_key)
                if result.get("success") is not True:
                    return self._fail(run, RUN_STATUS_FLASH_FAILED, result.get("error", "Device recovery failed"),
                                      {**result, "reconcile_required": device_result_unconfirmed(result)})
                checkpoint = {**(previous.get(recovery_key) or {}), **result}
                if result.get("running"):
                    return self._stay(run, "Waiting for post-mutation AOA recovery", result,
                                      result_json=self._merged_result_json(run, {recovery_key: checkpoint}))
                receipt = result.get("aoa_result") or {}
                if (receipt.get("success") is not True or receipt.get("adb_recovered") is not True
                        or receipt.get("adb_state") != "device"):
                    return self._fail(run, RUN_STATUS_FLASH_FAILED, "Post-mutation ADB recovery not verified",
                                      {**result, "reconcile_required":
                                       device_result_unconfirmed(result) or device_result_unconfirmed(receipt)})
                return self._stay(run, "Post-mutation device recovery verified", result,
                                  result_json=self._merged_result_json(run, {
                                      recovery_key: {**checkpoint, "verified": True}}))
            result = self.executor.verify_partition_environment(run)
            if result.get("retry") is True:
                return self._retry_stage(run, result, RUN_STATUS_FLASH_FAILED,
                                         max_attempts=30, delay=10, initial_delay=2,
                                         reconcile_on_exhaustion=True)
            if result.get("success") is not True or result.get("verified") is not True:
                return self._fail(run, RUN_STATUS_FLASH_FAILED, result.get("error", "Device identity not verified"),
                                  {**result, "reconcile_required": device_result_unconfirmed(result)})
            key = "gsi_verified" if status == RUN_STATUS_GSI_VERIFYING else "bootloader_verified"
            return self._transition(run, RUN_STATUS_FLASH_VERIFIED, "Device preparation verified", result,
                                    result_json=self._merged_result_json(run, {key: result}))
        if status == RUN_STATUS_WIFI_CONNECTING:
            result = self.executor.connect_wifi(run)
            if result.get("retry") is True:
                return self._retry_stage(
                    run, result, RUN_STATUS_WIFI_FAILED,
                )
            if result.get("running") and result.get("success") is True:
                return self._stay(run, "Waiting for verified Wi-Fi connection", result,
                                  result_json=self._merged_result_json(run, {"wifi_connection": result}))
            if result.get("success") is not True or result.get("verified") is not True:
                return self._fail(run, RUN_STATUS_WIFI_FAILED,
                                  result.get("error", "Wi-Fi connection was not verified"), result)
            plan = json.loads(run.get("test_plan_json") or "{}")
            target = RUN_STATUS_COMPLETED if plan.get("test_mode") == "skip" else RUN_STATUS_TESTING
            return self._transition(run, target, "Wi-Fi connection verified", result,
                                    result_json=self._merged_result_json(run, {"wifi_connection": result}))
        if status == RUN_STATUS_TESTING:
            result = self.executor.start_test(run)
            if not result.get("success"):
                if result.get("retry") is True:
                    return self._retry_stage(
                        run, result, RUN_STATUS_TEST_FAILED,
                        max_attempts=3, delay=10, initial_delay=5,
                        reconcile_on_exhaustion=True,
                    )
                return self._fail(run, RUN_STATUS_TEST_FAILED, result.get("error", "test failed"), result)
            return self._transition(
                run, RUN_STATUS_TEST_RUNNING, "GMS test accepted and running", result,
                result_json=self._merged_result_json(run, {"test_start": result}),
                cluster_job_id=result.get("cluster_job_id", ""),
                attempt_id=result.get("attempt_id", ""),
            )
        if status == RUN_STATUS_TEST_RUNNING:
            result = self.executor.poll_test(run)
            if not result.get("success"):
                if result.get("retry") is True:
                    return self._retry_stage(
                        run, result, RUN_STATUS_TEST_FAILED,
                        max_attempts=6, delay=15, initial_delay=5,
                        reconcile_on_exhaustion=True,
                    )
                return self._fail(run, RUN_STATUS_TEST_FAILED, result.get("error", "test failed"), result)
            if result.get("running"):
                if result.get("report_pending"):
                    # The job is already completed; only its report index
                    # is pending. Move to the dedicated read-only stage.
                    return self._transition(
                        run, RUN_STATUS_REPORT_COLLECTING,
                        "Test completed, waiting for report indexing", result,
                        attempt_id=result.get("attempt_id", run.get("attempt_id", "")),
                    )
                return self._stay(run, "GMS test is still running", result,
                                  attempt_id=result.get("attempt_id", run.get("attempt_id", "")))
            pending_report = result.pop("report", None)
            transition_kwargs: dict[str, Any] = {
                "report_timestamp": result.get("report_timestamp", ""),
                "report_id": result.get("report_id", ""),
                "attempt_id": result.get("attempt_id", run.get("attempt_id", "")),
            }
            if isinstance(pending_report, dict):
                transition_kwargs["result_json"] = self._merged_result_json(
                    run, {"_pending_report": pending_report},
                )
            return self._transition(
                run,
                RUN_STATUS_REPORT_COLLECTING,
                "Test completed, collecting report",
                result,
                **transition_kwargs,
            )
        if status == RUN_STATUS_REPORT_COLLECTING:
            result = self.executor.collect_report(run)
            if not result.get("success"):
                if result.get("retry") is True:
                    return self._retry_stage(
                        run, result, RUN_STATUS_TEST_FAILED,
                    )
                return self._fail(run, RUN_STATUS_TEST_FAILED, result.get("error", "report collection failed"), result)
            return self._transition(
                run,
                RUN_STATUS_ANALYZING,
                "Report collected",
                result,
                report_timestamp=result.get("report_timestamp", ""),
                report_id=result.get("report_id", run.get("report_id", "")),
                test_summary_json=self._report_snapshot(run, result.get('report') or {}, collected=True),
                result_json=self._merged_result_json(
                    run,
                    {"report_receipt": result.get("provenance") or {}},
                    drop=("_pending_report",),
                ),
            )
        if status == RUN_STATUS_ANALYZING:
            result = self.executor.analyze_report(run)
            if not result.get("success"):
                if result.get("retry") is True:
                    return self._retry_stage(
                        run, result, RUN_STATUS_ANALYSIS_FAILED,
                        max_attempts=3, delay=15, initial_delay=5,
                    )
                return self._fail(
                    run,
                    RUN_STATUS_ANALYSIS_FAILED,
                    result.get("error", "analysis failed"),
                    result,
                )
            return self._transition(
                run,
                RUN_STATUS_REPORTING,
                "Report analysis completed",
                result,
                result_json=self._merged_result_json(run, {"analysis": result}),
                test_summary_json=self._report_snapshot(run, result),
            )
        if status == RUN_STATUS_REPORTING:
            result = self.executor.report_result(run)
            if not result.get("success"):
                return self._fail(run, RUN_STATUS_REPORTING_FAILED, result.get("error", "result reporting failed"), result)
            return self._transition(
                run,
                RUN_STATUS_COMPLETED,
                "Automation run completed",
                result,
                finished_at=utc_now_iso(),
            )

        return self._fail(run, RUN_STATUS_FAILED, f"unsupported status: {status}", {})

    def cancel_run(
        self,
        run_id: str,
        reason: str = "cancelled by user",
        *,
        cleanup: bool = True,
    ) -> dict[str, Any]:
        run = self.store.get_run(run_id)
        if not run:
            raise ValueError(f"automation run not found: {run_id}")
        if run["status"] in TERMINAL_STATUSES:
            return run
        claimed = self.store.claim_run(run_id, issue_fence, ignore_not_before=True)
        if claimed is None:
            raise RuntimeError("automation run is being advanced; retry cancellation")
        # The claim transaction returned this attempt's own credentials; a
        # second read could already show a successor's lease.
        fence_token = claimed.get("lease_owner") or ""
        try:
            run = claimed
            if run["status"] in TERMINAL_STATUSES:
                return run
            cancel_payload: dict[str, Any] = {}
            if cleanup:
                if not self._authority_confirmed(run):
                    # The registry no longer confirms this fence, or the
                    # domain row handed the lease elsewhere between the claim
                    # commit and the remote stop. Acting anyway would cancel
                    # another attempt's work.
                    raise RuntimeError(
                        "automation run cancellation lost its execution authority; retry",
                    )
                result = self.executor.cancel(run)
                if not result.get("success"):
                    self.store.append_event(
                        run["id"], run["status"], "error",
                        result.get("error", "cancel failed"), result,
                    )
                    raise RuntimeError(result.get("error", "cancel failed"))
                if self._remote_stop_unconfirmed(result):
                    # A stop request is not a confirmed exit. Keep the run and
                    # its device reservation until a later poll sees the remote
                    # process finish; do not project cancelled.
                    cancel_payload = self._pending_stop_payload(result)
                    return self._stay(
                        run,
                        "Remote stop requested; waiting for exit confirmation",
                        cancel_payload,
                        result_json=self._merged_result_json(run, cancel_payload),
                        not_before="",
                    )
            else:
                release = getattr(self.executor, "release_resources", None)
                if callable(release):
                    if not self._authority_confirmed(run):
                        raise RuntimeError(
                            "automation run release lost its execution authority; retry",
                        )
                    try:
                        release(run)
                    except Exception:
                        logger.warning(
                            "Failed to release resources while cancelling %s",
                            run["id"], exc_info=True,
                        )
            return self._transition(
                run, RUN_STATUS_CANCELLED, reason, cancel_payload, finished_at=utc_now_iso()
            )
        finally:
            self.store.release_claim(run_id, fence_token)

    def release_completed_resources(
        self, run_id: str, *, operator_reviewed: bool = False,
        reviewer_id: str = "", reason: str = "",
    ) -> dict[str, Any]:
        """Release a terminal run's leftover reservation.

        Automatic cleanup only touches ``completed`` runs and terminal runs
        whose cleanup is durably ``pending``. A run whose cleanup is
        ``reconcile_required`` is a dead end unless an operator reviewed the
        device state and confirms it, which is the only path that overrides
        the uncertain receipt. That explicit path requires a reviewer and
        their reconciliation note.
        """
        run = self.store.get_run(run_id)
        if operator_reviewed and not (reviewer_id.strip() and reason.strip()):
            raise ValueError("核对释放需要填写核对依据")
        reviewed = bool(
            operator_reviewed and run and run.get("status") in TERMINAL_STATUSES
            and run.get("device_reservation_id"),
        )
        if not run or (run["status"] != RUN_STATUS_COMPLETED and not reviewed
                       and (run["status"] not in TERMINAL_STATUSES or cleanup_state(run) != "pending")):
            raise ValueError("仅已完成或已确认失败且待清理的 Run 可释放遗留预约")
        token = self.store.lease_terminal_run(run_id, include_reconcile=reviewed)
        if not token:
            raise RuntimeError("Run 正在由其他进程处理，请稍后重试")
        try:
            return cleanup_completed_run(
                self.store, self.executor, self.store.get_run(run_id) or run, lease_owner=token,
                operator_reviewed=reviewed, reviewer_id=reviewer_id.strip(), reason=reason.strip(),
            )
        finally:
            self.store.release_claim(run_id, token)

    def _confirm_pending_stop(self, run: dict[str, Any]) -> dict[str, Any]:
        """Poll a requested remote stop without treating the request as the exit."""
        result = self.executor.cancel(run)
        if not result.get("success"):
            return self._stay(
                run, result.get("error", "remote stop is still unconfirmed"), result,
            )
        if self._remote_stop_unconfirmed(result):
            payload = self._pending_stop_payload(result)
            return self._stay(
                run,
                "Remote stop is still unconfirmed",
                payload,
                result_json=self._merged_result_json(run, payload),
            )
        return self._transition(
            run, RUN_STATUS_CANCELLED, "Remote stop confirmed", result,
            finished_at=utc_now_iso(),
        )

    @staticmethod
    def _remote_stop_pending(run: dict[str, Any]) -> bool:
        return AutomationOrchestrator._remote_stop_unconfirmed(
            AutomationOrchestrator._result_object(run),
        )

    @staticmethod
    def _remote_stop_unconfirmed(result: dict[str, Any]) -> bool:
        return device_result_unconfirmed(result, stop_requested=bool(result.get("stop_requested")))

    @staticmethod
    def _pending_stop_payload(result: dict[str, Any]) -> dict[str, Any]:
        payload = {
            "stop_requested": True,
            "remote_confirmation": "unconfirmed",
            "resource_cleanup": {"state": "pending", "error": "等待 Worker 确认停止退出"},
        }
        if result.get("execution_id"):
            payload["execution_id"] = result["execution_id"]
        return payload

    @staticmethod
    def _result_object(run: dict[str, Any]) -> dict[str, Any]:
        try:
            value = json.loads(run.get("result_json") or "{}")
        except (TypeError, json.JSONDecodeError):
            return {}
        return value if isinstance(value, dict) else {}

    @staticmethod
    def _report_snapshot(run: dict[str, Any], payload: dict[str, Any], *, collected: bool = False) -> str:
        try:
            summary = json.loads(run.get('test_summary_json') or '{}')
        except (ValueError, TypeError):
            summary = {}
        if not isinstance(summary, dict):
            summary = {}
        summary.update(report_snapshot(payload))
        if collected:
            folder = payload.get('source_timestamp')
            if isinstance(folder, str):
                summary['retry_dir'] = folder
            summary['retry_worker_id'] = str(payload.get('worker_id') or '')
        return json.dumps(summary, ensure_ascii=False, separators=(',', ':'))

    @staticmethod
    def _merged_result_json(
        run: dict[str, Any],
        addition: dict[str, Any],
        *,
        drop: tuple[str, ...] = (),
    ) -> str:
        try:
            current = json.loads(run.get("result_json") or "{}")
        except (TypeError, json.JSONDecodeError):
            current = {}
        if not isinstance(current, dict):
            current = {}
        for key in drop:
            current.pop(key, None)
        current.update(addition)
        return json.dumps(current, ensure_ascii=False, separators=(",", ":"))

    def _transition(self, run: dict[str, Any], status: str, message: str, payload: dict[str, Any] | None = None, **updates: Any) -> dict[str, Any]:
        current = self.store.get_run(run["id"])
        if current and current["status"] in TERMINAL_STATUSES:
            return current
        updates["result_json"] = self._merged_result_json(
            {**run, "result_json": updates.get("result_json", run.get("result_json"))},
            {"stage_started_at": utc_now_iso()},
        )
        update_payload = {"status": status, "current_stage": status, "not_before": "", **updates}
        if status == RUN_STATUS_COMPLETED:
            update_payload.setdefault("finished_at", utc_now_iso())
        if run["started_at"] == "" and status != RUN_STATUS_QUEUED:
            update_payload["started_at"] = utc_now_iso()
        updated, applied = self.store.update_run_if_status(
            run["id"], run["status"],
            expected_lease_owner=run["lease_owner"],
            transition_event=('success' if status == RUN_STATUS_COMPLETED else 'info', message, payload or {}),
            **update_payload,
        )
        if not applied:
            return updated
        self._audit(run, run.get("status", ""), status, message)
        if status == RUN_STATUS_COMPLETED:

            updated = cleanup_completed_run(self.store, self.executor, updated, lease_owner=run["lease_owner"])
        return updated

    def _retry_stage(
        self, run: dict[str, Any], result: dict[str, Any], failure_status: str,
        *, max_attempts: int | None = None, delay: int | None = None,
        initial_delay: int | None = None,
        reconcile_on_exhaustion: bool = False,
    ) -> dict[str, Any]:
        """Pace known-safe retries using a checkpoint under the current fence."""
        previous = self._result_object(run).get("stage_retry") or {}
        attempts = int(previous.get("attempts") or 0) if previous.get("stage") == run["status"] else 0
        attempts += 1
        error = str(result.get("error") or "Stage retry required")
        if device_result_unconfirmed(result):
            return self._fail(run, failure_status, error, {**result, "reconcile_required": True})
        # All safe polling/download/Wi-Fi stages use one shared policy;
        # post-flash verification preserves its existing device-specific budget.
        if max_attempts is not None or delay is not None:
            if max_attempts is None or delay is None:
                raise ValueError('Stage retry override requires both budget and delay')
            policy = BoundedStageRetryPolicy(
                max_attempts, delay, reconcile_on_exhaustion,
                initial_delay_seconds=initial_delay,
            )
        else:
            policy = retry_policy_for(run)
        eligible = policy.next_at(utc_now(), attempts=attempts)
        if eligible is None:
            return self._fail(run, failure_status, error, {
                **result, "retry_exhausted": True, "attempts": attempts,
                **({"reconcile_required": True} if policy.reconcile_on_exhaustion else {}),
            })
        deadline = utc_iso(eligible, timespec="microseconds")
        checkpoint = {"stage": run["status"], "attempts": attempts, "next_at": deadline}
        updated = self._stay(
            run, error, result, not_before=deadline,
            result_json=self._merged_result_json(run, {"stage_retry": checkpoint}),
        )
        self.store.record_system_event(
            run_id=run["id"],
            component='orchestrator',
            stage=str(run["status"]),
            level='warning',
            source='stage_retry',
            message=f"阶段重试 {attempts}/{policy.max_attempts}: {error}",
            payload={
                'stage': run["status"],
                'attempts': attempts,
                'max_attempts': policy.max_attempts,
                'next_at': deadline,
            },
            trace_id=str(run.get('trace_id') or run['id']),
            dedup_key=f"retry:{run['id']}:{run['status']}:{attempts}",
        )
        return updated

    def _handle_stage_exception(self, run: dict[str, Any], exc: Exception) -> dict[str, Any]:
        """Contain unhandled stage exceptions with bounded backoff + circuit breaker.

        Without containment, an unhandled exception releases the run claim with
        no `not_before`, causing the worker loop to retry every 5s indefinitely,
        burn through device reservation TTL, and starve queued runs behind it.
        """
        from datetime import timedelta

        stage = str(run.get("status") or "")
        detail = str(exc).strip()[:300] or exc.__class__.__name__
        logger.exception("Unhandled exception while advancing automation run %s in stage %s", run.get("id"), stage)
        previous = self._result_object(run).get("stage_exception") or {}
        attempts = int(previous.get("attempts") or 0) if previous.get("stage") == stage else 0
        attempts += 1
        if attempts >= _STAGE_EXCEPTION_LIMIT:
            failure_status = _stage_failure_status(stage)
            return self._fail(
                run,
                failure_status,
                f"阶段执行异常（连续 {attempts} 次）: {detail}",
                {
                    "exception_type": exc.__class__.__name__,
                    "attempts": attempts,
                    "reconcile_required": stage in _DEVICE_MUTATING_STAGES,
                },
            )
        backoff_seconds = min(60, 5 * (2 ** (attempts - 1)))
        deadline = utc_iso(utc_now() + timedelta(seconds=backoff_seconds), timespec="microseconds")
        checkpoint = {
            "stage": stage,
            "attempts": attempts,
            "error": detail,
            "next_at": deadline,
        }
        return self._stay(
            run,
            f"阶段执行异常（{attempts}/{_STAGE_EXCEPTION_LIMIT}），将在 {backoff_seconds}s 后重试: {detail}",
            checkpoint,
            not_before=deadline,
            result_json=self._merged_result_json(run, {"stage_exception": checkpoint}),
        )

    def _stay(
        self, run: dict[str, Any], message: str,
        payload: dict[str, Any] | None = None, **updates: Any,
    ) -> dict[str, Any]:
        updated, applied = self.store.update_run_if_status(
            run["id"], run["status"],
            expected_lease_owner=run["lease_owner"], **updates
        )
        if applied:
            self.store.append_event(
                run["id"], run["status"], "info", message, payload or {},
                event_type="stage.poll",
                operation_id=f"{run['id']}:{run['status']}:poll",
                from_status=run["status"],
                to_status=run["status"],
            )
        return updated

    def _fail(self, run: dict[str, Any], status: str, error: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        current = self.store.get_run(run["id"])
        if (current is None or current["status"] in TERMINAL_STATUSES
                or current["status"] != run["status"]
                or current.get("lease_owner") != run["lease_owner"]
                or not self.store.renew_claim(run["id"], run["lease_owner"])):
            # A different Controller may have recovered this lease after a
            # long operation. It now owns both failure state and cleanup;
            # the stale worker must not release its reserved resources.
            return current or run
        failure_payload = dict(payload or {})
        # The first poll may already be terminal. Save its receipt even on
        # failure, and never treat an unconfirmed exit as a released device.
        references = {}
        command_id = str(failure_payload.get("command_id") or "")
        stage = run["status"]
        if stage == RUN_STATUS_FLASHING:
            if command_id:
                references["flash_command_id"] = command_id
            stage_id = str(failure_payload.get("stage_id") or run.get("flash_stage_id") or "")
            if stage_id:
                references["flash_stage_id"] = stage_id
        elif command_id and stage == RUN_STATUS_AOA_RECOVERING:
            references["aoa_command_id"] = command_id
        checkpoint = {"failure_checkpoint": {
            "stage": stage, "command_id": command_id,
            "reconcile_required": bool(failure_payload.get("reconcile_required")),
            "error": error,
        }}
        if stage in {RUN_STATUS_GSI_FLASHING, RUN_STATUS_BOOTLOADER_PREPARING}:
            key = "gsi_receipt" if stage == RUN_STATUS_GSI_FLASHING else "bootloader_receipt"
            checkpoint[key] = {**(self._result_object(run).get(key) or {}), **failure_payload}
        if stage in {RUN_STATUS_GSI_VERIFYING, RUN_STATUS_BOOTLOADER_VERIFYING} and command_id:
            key = "gsi_recovery" if stage == RUN_STATUS_GSI_VERIFYING else "bootloader_recovery"
            checkpoint[key] = {**(self._result_object(run).get(key) or {}), **failure_payload, "verified": False}
        if stage == RUN_STATUS_WIFI_CONNECTING and command_id:
            checkpoint["wifi_connection"] = {"command_id": command_id, "verified": False}
        release_run = {**run, **references, "result_json": self._merged_result_json(run, checkpoint)}
        release = getattr(self.executor, "release_resources", None)
        if run.get("device_reservation_id"):
            cleanup = {"state": "reconcile_required", "error": error}
            if callable(release) and not failure_payload.get("reconcile_required"):
                try:
                    outcome = release(release_run)
                    cleanup = {"state": "released" if outcome.get("success") else "pending",
                               "error": str(outcome.get("error") or "")}
                except Exception:
                    logger.warning("Failed to release resources for %s", run["id"], exc_info=True)
                    cleanup = {"state": "pending", "error": "Device cleanup unavailable"}
            checkpoint["resource_cleanup"] = cleanup
        elif callable(release) and not failure_payload.get("reconcile_required"):
            try:
                release(release_run)
            except Exception:
                logger.warning("Failed to release resources for %s", run["id"], exc_info=True)
        reporter = getattr(self.executor, "report_result", None)
        if status != RUN_STATUS_REPORTING_FAILED and callable(reporter):
            try:
                failure_payload["notifications"] = reporter(
                    {**run, "status": status, "error": error}
                ).get("notifications", {})
            except Exception:
                logger.warning("Failed to report terminal ATS failure %s", run["id"], exc_info=True)
        updated, applied = self.store.update_run_if_status(
            run["id"], run["status"],
            expected_lease_owner=run["lease_owner"],
            transition_event=('error', error, failure_payload),
            status=status,
            current_stage=status,
            error=error,
            finished_at=utc_now_iso(),
            not_before="",
            result_json=self._merged_result_json(run, checkpoint),
            **references,
        )
        if not applied:
            return updated
        self._audit(run, run.get("status", ""), status, error)
        return updated

    @staticmethod
    def _audit(run: dict[str, Any], from_status: str, to_status: str, detail: str) -> None:
        """Best-effort security audit of a state transition. Never raises."""
        try:
            from foundation.security_audit import security_audit_logger

            security_audit_logger.log_event({
                "action_type": "automation_transition",
                "source": "automation",
                "operation": f"run {run.get('id', '')} {from_status} -> {to_status}",
                "run_id": run.get("id", ""),
                "profile_id": run.get("profile_id", ""),
                "from_status": from_status,
                "to_status": to_status,
                "detail": detail,
                "status_code": 200,
            })
        except Exception:
            logger.debug("Failed to record automation transition audit", exc_info=True)


def cleanup_state(run: dict) -> str:
    if "resource_cleanup_state" in run:
        return str(run["resource_cleanup_state"] or "")
    try:
        result = json.loads(run.get("result_json") or "{}")
        return str(result.get("resource_cleanup", {}).get("state") or "")
    except (ValueError, TypeError, AttributeError):
        return ""


def cleanup_completed_run(
    store, executor, run: dict, *, lease_owner: str,
    operator_reviewed: bool = False, reviewer_id: str = "", reason: str = "",
) -> dict:
    current = store.get_run(run["id"]) or run
    if (current.get("status") not in TERMINAL_STATUSES or not current.get("device_reservation_id")
            or current.get("lease_owner") != lease_owner
            or cleanup_state(current) == "released"
            or (cleanup_state(current) == "reconcile_required" and not operator_reviewed)
            or (not operator_reviewed and current.get("status") != "completed"
                and cleanup_state(current) != "pending")):
        return current
    release = getattr(executor, "release_resources", None)
    if not callable(release):
        return current
    try:
        result = (release(current, operator_reviewed=True) if operator_reviewed else release(current))
        code = "" if result.get("success") else ApiError.conflict("").code
    except ValueError as exc:
        result, code = {"success": False, "error": str(exc)}, ApiError.conflict("").code
    except Exception:
        logger.warning("Completed Run resource cleanup failed for %s", current["id"], exc_info=True)
        result, code = {"success": False, "error": "预约服务暂不可用，请稍后重试"}, ApiError.dependency_unavailable("").code
    try:
        snapshot = json.loads(current.get("result_json") or "{}")
    except (ValueError, TypeError):
        snapshot = {}
    if not isinstance(snapshot, dict):
        snapshot = {}
    previous = snapshot.get("resource_cleanup") or {}
    if not isinstance(previous, dict):
        previous = {}
    cleanup = {"state": "released" if result.get("success") else "pending", "code": code,
               "error": str(result.get("error") or ""), "checked_at": utc_now_iso(),
               "reservation_id": current["device_reservation_id"]}
    if operator_reviewed:
        cleanup.update({"reviewed_by": reviewer_id, "review_reason": reason,
                        "reviewed_at": utc_now_iso()})
    snapshot["resource_cleanup"] = cleanup
    updated, applied = store.update_run_if_status(
        current["id"], current["status"], expected_lease_owner=lease_owner,
        result_json=json.dumps(snapshot, ensure_ascii=False),
        finished_at=current.get("finished_at") or current.get("updated_at") or utc_now_iso(),
    )
    if applied and (previous.get("state"), previous.get("error")) != (cleanup["state"], cleanup["error"]):
        store.append_event(current["id"], current["status"], "info" if result.get("success") else "warning",
                           "设备预约已释放" if result.get("success") else cleanup["error"], cleanup,
                           event_type="run.resource_cleanup")
    return updated
