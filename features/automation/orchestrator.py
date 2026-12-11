"""State machine for automation runs."""

from __future__ import annotations

import json
import logging
import os
import socket
import threading
import uuid
from typing import Any

from features.automation.artifacts import artifact_progress_callback
from features.automation.executors import AutomationExecutor
from features.automation.models import (
    RUN_STATUS_ANALYSIS_FAILED,
    RUN_STATUS_ANALYZING,
    RUN_STATUS_AOA_FAILED,
    RUN_STATUS_AOA_RECOVERING,
    RUN_STATUS_ARTIFACT_FETCHING,
    RUN_STATUS_ARTIFACT_MISSING,
    RUN_STATUS_ARTIFACT_READY,
    RUN_STATUS_CANCELLED,
    RUN_STATUS_COMPLETED,
    RUN_STATUS_DEVICE_LOCKED,
    RUN_STATUS_FAILED,
    RUN_STATUS_FLASH_COMPLETED,
    RUN_STATUS_FLASH_FAILED,
    RUN_STATUS_FLASH_VERIFIED,
    RUN_STATUS_FLASHING,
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
    TERMINAL_STATUSES,
    utc_now_iso,
)
from features.automation.repository import AutomationStore
from features.automation.run_history import report_snapshot
from foundation.error_model import ApiError


logger = logging.getLogger(__name__)


def _run_has_build(run: dict[str, Any]) -> bool:
    try:
        plan = json.loads(run.get("test_plan_json") or "{}")
    except json.JSONDecodeError:
        return False
    build = plan.get("build") if isinstance(plan.get("build"), dict) else {}
    return bool(build.get("provider") or build.get("server_id") or build.get("template_id"))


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
        self.claim_owner = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"

    def _new_claim_owner(self) -> str:
        """A lease identifies one invocation, never the long-lived orchestrator."""
        return f"{self.claim_owner}:{uuid.uuid4().hex}"

    def advance_next(self) -> dict[str, Any] | None:
        claim_owner = self._new_claim_owner()
        run = self.store.claim_next_active(claim_owner)
        if not run:
            return None
        try:
            return self._advance_with_heartbeat(run)
        finally:
            self.store.release_claim(run["id"], claim_owner)

    def advance_run(self, run_id: str) -> dict[str, Any]:
        run = self.store.get_run(run_id)
        if not run:
            raise ValueError(f"automation run not found: {run_id}")
        if run["status"] in TERMINAL_STATUSES:
            return run

        claim_owner = self._new_claim_owner()
        if not self.store.claim_run(run_id, claim_owner):
            return self.store.get_run(run_id) or run
        try:
            current = self.store.get_run(run_id) or run
            if current.get("lease_owner") != claim_owner:
                return current
            return self._advance_with_heartbeat(current)
        finally:
            self.store.release_claim(run_id, claim_owner)

    def _advance_with_heartbeat(self, run: dict[str, Any]) -> dict[str, Any]:
        """Keep the run claim alive during long build, upload and analysis calls."""
        stopped = threading.Event()
        claim_owner = run["lease_owner"]

        def renew() -> None:
            while not stopped.wait(30):
                try:
                    if not self.store.renew_claim(run["id"], claim_owner):
                        return
                except Exception:
                    logger.warning(
                        "Failed to renew automation claim for %s", run["id"],
                        exc_info=True,
                    )

        heartbeat = threading.Thread(
            target=renew,
            name=f"AutomationClaim-{run['id']}",
            daemon=True,
        )
        heartbeat.start()
        try:
            return self._advance_run(run)
        finally:
            stopped.set()
            heartbeat.join(timeout=1)

    def _advance_run(self, run: dict[str, Any]) -> dict[str, Any]:
        if run["status"] in TERMINAL_STATUSES:
            return run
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
            result = self.executor.resolve_firmware_share(
                run, on_progress=artifact_progress_callback(self.store, run["id"], claim_owner),
            )
            # Callbacks may update counters or observe cancellation/claim loss.
            # Reload before merging results so the final snapshot survives.
            run = self.store.get_run(run["id"]) or run
            if run["status"] != status or run.get("lease_owner") != claim_owner:
                return run
            if not result.get("success"):
                return self._fail(
                    run, RUN_STATUS_ARTIFACT_MISSING,
                    result.get("error", "firmware share unavailable"), result,
                )
            return self._transition(
                run, RUN_STATUS_WAITING_DEVICE,
                "Firmware share staged on Controller", result,
                artifact_url=result.get("artifact_url", ""),
                artifact_path=result.get("artifact_path", ""),
                result_json=self._merged_result_json(run, result),
            )
        if status == RUN_STATUS_JENKINS_QUEUED:
            result = self.executor.trigger_build(run)
            if not result.get("success"):
                return self._fail(run, RUN_STATUS_JENKINS_FAILED, result.get("error", "Jenkins trigger failed"), result)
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
                return self._fail(run, RUN_STATUS_JENKINS_FAILED, result.get("error", "Firmware build failed"), result)
            if result.get("building"):
                return self._stay(run, "Firmware build is still running", result)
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
                build_artifact_id=(
                    (result.get("artifact") or {}).get("id", "")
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
            if not result.get("success"):
                return self._fail(run, RUN_STATUS_FLASH_FAILED, result.get("error", "flash failed"), result)
            flash_updates = {
                "flash_stage_id": result.get("stage_id", run.get("flash_stage_id", "")),
                "flash_command_id": result.get("command_id", run.get("flash_command_id", "")),
            }
            if result.get("running"):
                return self._stay(
                    run, "Firmware flash is still running", result, **flash_updates
                )
            return self._transition(
                run, RUN_STATUS_FLASH_COMPLETED, "Firmware flash completed", result,
                **flash_updates,
            )
        if status in {RUN_STATUS_FLASH_COMPLETED, RUN_STATUS_FLASH_VERIFIED}:
            previous = json.loads(run.get("result_json") or "{}")
            if status == RUN_STATUS_FLASH_VERIFIED and previous.get("post_flash", {}).get("verified") is True:
                plan = json.loads(run.get("test_plan_json") or "{}")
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
                return self._fail(run, RUN_STATUS_AOA_FAILED,
                                  "AOA recovery did not verify ADB online",
                                  {**result, "reconcile_required": True})
            return self._transition(
                run, RUN_STATUS_POST_FLASH_VERIFYING, "AOA recovery completed, verifying firmware", result,
                aoa_command_id=result.get("command_id", run.get("aoa_command_id", "")),
            )
        if status == RUN_STATUS_TESTING:
            result = self.executor.start_test(run)
            if not result.get("success"):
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
                return self._fail(run, RUN_STATUS_TEST_FAILED, result.get("error", "test failed"), result)
            if result.get("running"):
                return self._stay(run, "GMS test is still running", result)
            return self._transition(
                run,
                RUN_STATUS_REPORT_COLLECTING,
                "Test completed, collecting report",
                result,
                report_timestamp=result.get("report_timestamp", ""),
                report_id=result.get("report_id", ""),
            )
        if status == RUN_STATUS_REPORT_COLLECTING:
            result = self.executor.collect_report(run)
            if not result.get("success"):
                if result.get("retry"):
                    return self._stay(run, result.get("error", "Waiting for report indexing"), result)
                return self._fail(run, RUN_STATUS_TEST_FAILED, result.get("error", "report collection failed"), result)
            return self._transition(
                run,
                RUN_STATUS_ANALYZING,
                "Report collected",
                result,
                report_timestamp=result.get("report_timestamp", ""),
                report_id=result.get("report_id", run.get("report_id", "")),
                test_summary_json=self._report_snapshot(run, result.get('report') or {}, collected=True),
            )
        if status == RUN_STATUS_ANALYZING:
            result = self.executor.analyze_report(run)
            if not result.get("success"):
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
        claim_owner = self._new_claim_owner()
        if not self.store.claim_run(run_id, claim_owner):
            raise RuntimeError("automation run is being advanced; retry cancellation")
        try:
            run = self.store.get_run(run_id) or run
            if run["status"] in TERMINAL_STATUSES or run.get("lease_owner") != claim_owner:
                return run
            cancel_payload: dict[str, Any] = {}
            if cleanup:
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
                    )
            else:
                release = getattr(self.executor, "release_resources", None)
                if callable(release):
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
            self.store.release_claim(run_id, claim_owner)

    def release_completed_resources(self, run_id: str) -> dict[str, Any]:

        run = self.store.get_run(run_id)
        if not run or run["status"] != RUN_STATUS_COMPLETED:
            raise ValueError("仅已完成的 Run 可释放遗留预约")
        claim_owner = self._new_claim_owner()
        if not self.store.claim_run(run_id, claim_owner):
            raise RuntimeError("Run 正在由其他进程处理，请稍后重试")
        try:
            return cleanup_completed_run(self.store, self.executor, run, lease_owner=claim_owner)
        finally:
            self.store.release_claim(run_id, claim_owner)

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
        return (
            result.get("remote_confirmation") == "unconfirmed"
            or bool(result.get("stop_requested"))
        )

    @staticmethod
    def _pending_stop_payload(result: dict[str, Any]) -> dict[str, Any]:
        payload = {
            "stop_requested": True,
            "remote_confirmation": str(result.get("remote_confirmation") or "unconfirmed"),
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
    def _merged_result_json(run: dict[str, Any], addition: dict[str, Any]) -> str:
        try:
            current = json.loads(run.get("result_json") or "{}")
        except (TypeError, json.JSONDecodeError):
            current = {}
        if not isinstance(current, dict):
            current = {}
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
        update_payload = {"status": status, "current_stage": status, **updates}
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
        release = getattr(self.executor, "release_resources", None)
        if callable(release) and not (payload or {}).get("reconcile_required"):
            try:
                release(run)
            except Exception:
                logger.warning("Failed to release resources for %s", run["id"], exc_info=True)
        failure_payload = dict(payload or {})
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


def cleanup_completed_run(store, executor, run: dict, *, lease_owner: str) -> dict:
    current = store.get_run(run["id"]) or run
    if (current.get("status") != "completed" or not current.get("device_reservation_id")
            or cleanup_state(current) == "released" or current.get("lease_owner") != lease_owner):
        return current
    release = getattr(executor, "release_resources", None)
    if not callable(release):
        return current
    try:
        result = release(current)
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
    snapshot["resource_cleanup"] = cleanup
    updated, applied = store.update_run_if_status(
        current["id"], "completed", expected_lease_owner=lease_owner,
        result_json=json.dumps(snapshot, ensure_ascii=False),
        finished_at=current.get("finished_at") or current.get("updated_at") or utc_now_iso(),
    )
    if applied and (previous.get("state"), previous.get("error")) != (cleanup["state"], cleanup["error"]):
        store.append_event(current["id"], "completed", "info" if result.get("success") else "warning",
                           "设备预约已释放" if result.get("success") else cleanup["error"], cleanup,
                           event_type="run.resource_cleanup")
    return updated
