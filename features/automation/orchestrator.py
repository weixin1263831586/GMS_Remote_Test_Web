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
    RUN_STATUS_WIFI_CONNECTING,
    RUN_STATUS_WIFI_FAILED,
    TERMINAL_STATUSES,
    utc_now_iso,
)
from features.automation.orchestrator_stages import dispatch_stage
from features.automation.repository import AutomationStore
from features.automation.run_history import report_snapshot
from features.automation.stage_retry import BoundedStageRetryPolicy, retry_policy_for
from foundation.net.remote_execution import device_result_unconfirmed
from foundation.observability.timestamps import utc_iso, utc_now
from foundation.task_runtime.mirror import bound_task_registry
from foundation.task_runtime.registry import TaskRegistryError
from foundation.task_runtime.tasks import start_daemon_thread
from foundation.web.error_model import ApiError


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

        heartbeat = start_daemon_thread(
            renew,
            name=f"AutomationClaim-{run['id']}",
        )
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

        return dispatch_stage(self, run)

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
            from foundation.security.audit import security_audit_logger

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
