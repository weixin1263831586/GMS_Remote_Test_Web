"""Convergence session sync, cancellation, patch-series export, and worker tick mixin."""

from __future__ import annotations

import logging
from typing import Any

from features.auth import CurrentUser

from .convergence_analysis import (
    cluster_report_failures,
    detect_flaky_cases,
    diff_failure_sets,
)
from .convergence_models import (
    ACTIVE_POLL_SESSION_STATUSES,
    SESSION_STATUS_AWAITING_TRIAGE,
    SESSION_STATUS_CANCELLED,
    SESSION_STATUS_CONVERGED,
    SESSION_STATUS_HALTED,
    SESSION_STATUS_READY_FULL_REGRESSION,
    TERMINAL_SESSION_STATUSES,
    ConvergencePolicy,
)
from .convergence_wake import WAKEABLE_SESSION_STATUSES
from .models import TERMINAL_STATUSES, utc_now_iso


logger = logging.getLogger(__name__)


class ConvergenceSyncExportMixin:
    """Session progression, rollback/convergence sync, cancellation, export, and tick."""

    def sync_session(self, session_id: str) -> dict[str, Any]:
        """Advance a convergence session if its active automation run reached a terminal state."""
        session = self.store.get_session(session_id)
        if session is None:
            raise LookupError(f"Convergence session not found: {session_id}")
        prev_status = str(session.get("status") or "")
        updated = self._sync_session_inner(session_id, session)
        if updated.get("status") != prev_status:
            self._maybe_wake_agent(updated, prev_status=prev_status)
        return updated

    def _sync_session_inner(self, session_id: str, session: dict[str, Any]) -> dict[str, Any]:
        if session["status"] not in ACTIVE_POLL_SESSION_STATUSES:
            return session

        run_id = session.get("latest_run_id") or session["base_run_id"]
        run = self.automation_service.get_run(run_id)
        if run.get("status") not in TERMINAL_STATUSES:
            return session

        iterations = self.store.list_iterations(session_id)
        current_iter = next((it for it in reversed(iterations) if it.get("run_id") == run_id), None)
        if current_iter is None or current_iter["status"] in {"completed", "rolled_back", "failed"}:
            return session

        policy = ConvergencePolicy.model_validate(session.get("policy") or {})
        report_payload = self.report_loader(run)
        flaky_cases = list(session.get("flaky_cases") or [])

        triage = cluster_report_failures(
            report_payload,
            run=run,
            flaky_cases=flaky_cases,
            exempted_cases=policy.exempted_cases,
        )
        report_id = str(run.get("report_id") or (report_payload or {}).get("report_id") or "")

        # Case 1: Run was cancelled
        if run.get("status") == "cancelled":
            self.store.update_iteration(
                current_iter["id"],
                status="failed",
                report_id=report_id,
                decision="run_cancelled",
            )
            return self.store.update_session(
                session_id,
                status=SESSION_STATUS_HALTED,
                latest_report_id=report_id,
                halt_reason="Verification run was cancelled",
                finished_at=utc_now_iso(),
            )

        # Case 2: Environment / device / flash / AOA / Wi-Fi failure -> never edit SDK code
        if triage["triage_kind"] == "environment_failure":
            self.store.update_iteration(
                current_iter["id"],
                status="failed",
                report_id=report_id,
                decision="halt_env_failure",
            )
            return self.store.update_session(
                session_id,
                status=SESSION_STATUS_HALTED,
                latest_report_id=report_id,
                halt_reason=f"Environment/device failure (not a code defect): {triage['environment_reason']}",
                finished_at=utc_now_iso(),
            )

        # Case 3: Build failure -> rollback last patch & check build failure circuit breaker
        if triage["triage_kind"] == "build_failure":
            patch_stack = list(session.get("active_patch_stack") or [])
            rolled_back = list(session.get("rolled_back_patches") or [])
            if current_iter["phase"] != "baseline" and patch_stack:
                popped = patch_stack.pop()
                popped["rollback_reason"] = f"build_failure: {triage['environment_reason']}"
                rolled_back.append(popped)

            build_failures = session["consecutive_build_failures"] + 1
            halted = build_failures >= policy.max_consecutive_build_failures
            self.store.update_iteration(
                current_iter["id"],
                status="rolled_back" if current_iter["phase"] != "baseline" else "failed",
                report_id=report_id,
                decision="halt_build_failures" if halted else "rollback_build_failure",
            )
            return self.store.update_session(
                session_id,
                status=SESSION_STATUS_HALTED if halted else SESSION_STATUS_AWAITING_TRIAGE,
                latest_report_id=report_id,
                active_patch_stack=patch_stack,
                rolled_back_patches=rolled_back,
                consecutive_build_failures=build_failures,
                halt_reason=(
                    f"Consecutive build failures ({build_failures}) reached limit"
                    if halted
                    else ""
                ),
                finished_at=utc_now_iso() if halted else "",
            )

        # Case 4: Completed test run -> compute diff, flaky quarantine, regression rollback & convergence
        current_failed_keys = list(triage["failed_case_keys"])
        history = list(session.get("failure_history") or [])
        history.append(current_failed_keys)

        # Detect oscillating flaky cases across iterations
        detected_flaky = detect_flaky_cases(history, flip_threshold=policy.flaky_flip_threshold)
        merged_flaky = sorted(set(flaky_cases) | set(detected_flaky))
        if set(merged_flaky) != set(flaky_cases):
            # Re-filter clusters excluding newly quarantined flaky cases
            triage = cluster_report_failures(
                report_payload,
                run=run,
                flaky_cases=merged_flaky,
                exempted_cases=policy.exempted_cases,
            )
            current_failed_keys = list(triage["failed_case_keys"])

        # Baseline iteration handling
        if current_iter["phase"] == "baseline":
            if not current_failed_keys:
                self.store.update_iteration(
                    current_iter["id"],
                    status="completed",
                    report_id=report_id,
                    clusters=[],
                    diff=diff_failure_sets([], []),
                    decision="converged",
                )
                return self.store.update_session(
                    session_id,
                    status=SESSION_STATUS_CONVERGED,
                    latest_report_id=report_id,
                    baseline_failures=[],
                    current_failures=[],
                    failure_history=history,
                    flaky_cases=merged_flaky,
                    latest_clusters=[],
                    consecutive_build_failures=0,
                    finished_at=utc_now_iso(),
                )
            self.store.update_iteration(
                current_iter["id"],
                status="completed",
                report_id=report_id,
                clusters=triage["clusters"],
                diff=diff_failure_sets(current_failed_keys, current_failed_keys),
                decision="continue",
            )
            return self.store.update_session(
                session_id,
                status=SESSION_STATUS_AWAITING_TRIAGE,
                latest_report_id=report_id,
                baseline_failures=current_failed_keys,
                current_failures=current_failed_keys,
                failure_history=history,
                flaky_cases=merged_flaky,
                latest_clusters=triage["clusters"],
                consecutive_build_failures=0,
            )

        # Verification or Full Regression iteration
        prev_failures = list(session.get("current_failures") or [])
        scope = current_iter.get("verification_scope") or {}

        # For targeted runs, merge remaining untouched failures with the targeted run's outcome
        if current_iter["phase"] != "full_regression" and not scope.get("full_suite"):
            targeted_modules = set(scope.get("modules") or [])
            targeted_cases = set(scope.get("test_cases") or [])
            if targeted_cases:
                untouched = [k for k in prev_failures if k not in targeted_cases]
            elif targeted_modules:
                untouched = [k for k in prev_failures if k.split("::", 1)[0] not in targeted_modules]
            else:
                untouched = []
            effective_current = sorted(set(untouched) | set(current_failed_keys))
        else:
            effective_current = current_failed_keys

        diff = diff_failure_sets(prev_failures, effective_current, quarantined_flaky=merged_flaky)
        diff["flaky_detected"] = sorted(set(merged_flaky) - set(flaky_cases))

        # Regression detected -> automatic rollback of the last patch (targeted runs),
        # or surface newly exposed failures when full regression fails.
        if diff["regressed_count"] > 0:
            is_full_regression = current_iter["phase"] == "full_regression"
            patch_stack = list(session.get("active_patch_stack") or [])
            rolled_back = list(session.get("rolled_back_patches") or [])
            if patch_stack and not is_full_regression:
                popped = patch_stack.pop()
                popped["rollback_reason"] = f"regression:{diff['regressed_count']}_cases"
                popped["regressed_cases"] = diff["regressed"][:20]
                rolled_back.append(popped)

            stagnant = session["stagnant_rounds"] + 1
            halted = stagnant >= policy.max_stagnant_rounds or session["iteration_count"] >= policy.max_iterations
            self.store.update_iteration(
                current_iter["id"],
                status="completed" if is_full_regression else "rolled_back",
                report_id=report_id,
                clusters=triage["clusters"],
                diff=diff,
                decision=(
                    "halt_regression_limit"
                    if halted
                    else ("full_regression_failed" if is_full_regression else "rollback_regression")
                ),
            )
            update_kwargs: dict[str, Any] = {
                "status": SESSION_STATUS_HALTED if halted else SESSION_STATUS_AWAITING_TRIAGE,
                "latest_report_id": report_id,
                "failure_history": history,
                "flaky_cases": merged_flaky,
                "active_patch_stack": patch_stack,
                "rolled_back_patches": rolled_back,
                "stagnant_rounds": stagnant,
                "consecutive_build_failures": 0,
                "halt_reason": (
                    f"Regression rollback limit reached (regressed={diff['regressed_count']})"
                    if halted
                    else ""
                ),
                "finished_at": utc_now_iso() if halted else "",
            }
            if is_full_regression:
                update_kwargs["current_failures"] = effective_current
                update_kwargs["latest_clusters"] = triage["clusters"]
            return self.store.update_session(session_id, **update_kwargs)

        # Zero remaining actionable failures!
        if len(effective_current) == 0:
            if current_iter["phase"] == "full_regression":
                self.store.update_iteration(
                    current_iter["id"],
                    status="completed",
                    report_id=report_id,
                    clusters=[],
                    diff=diff,
                    decision="converged",
                )
                return self.store.update_session(
                    session_id,
                    status=SESSION_STATUS_CONVERGED,
                    latest_report_id=report_id,
                    current_failures=[],
                    failure_history=history,
                    flaky_cases=merged_flaky,
                    latest_clusters=[],
                    stagnant_rounds=0,
                    consecutive_build_failures=0,
                    finished_at=utc_now_iso(),
                )
            # Targeted failures all cleared -> ready for final full regression
            self.store.update_iteration(
                current_iter["id"],
                status="completed",
                report_id=report_id,
                clusters=[],
                diff=diff,
                decision="ready_full_regression",
            )
            return self.store.update_session(
                session_id,
                status=SESSION_STATUS_READY_FULL_REGRESSION,
                latest_report_id=report_id,
                current_failures=[],
                failure_history=history,
                flaky_cases=merged_flaky,
                latest_clusters=[],
                stagnant_rounds=0,
                consecutive_build_failures=0,
            )

        # Still has remaining failures -> update progress & check circuit breakers
        stagnant = 0 if diff["fixed_count"] > 0 else session["stagnant_rounds"] + 1
        halt_reason = ""
        decision = "continue"
        if session["iteration_count"] >= policy.max_iterations:
            halt_reason = f"Max iterations ({policy.max_iterations}) reached with {len(effective_current)} failures remaining"
            decision = "halt_max_iterations"
        elif stagnant >= policy.max_stagnant_rounds:
            halt_reason = f"Stagnant for {stagnant} consecutive rounds without reducing failures"
            decision = "halt_stagnant"

        # Keep remaining clusters for untouched failures as well as newly observed clusters
        remaining_clusters = self._merge_remaining_clusters(
            session.get("latest_clusters") or [],
            triage["clusters"],
            set(effective_current),
        )

        self.store.update_iteration(
            current_iter["id"],
            status="completed",
            report_id=report_id,
            clusters=remaining_clusters,
            diff=diff,
            decision=decision,
        )
        return self.store.update_session(
            session_id,
            status=SESSION_STATUS_HALTED if halt_reason else SESSION_STATUS_AWAITING_TRIAGE,
            latest_report_id=report_id,
            current_failures=effective_current,
            failure_history=history,
            flaky_cases=merged_flaky,
            latest_clusters=remaining_clusters,
            stagnant_rounds=stagnant,
            consecutive_build_failures=0,
            halt_reason=halt_reason,
            finished_at=utc_now_iso() if halt_reason else "",
        )

    @staticmethod
    def _merge_remaining_clusters(
        previous_clusters: list[dict[str, Any]],
        new_clusters: list[dict[str, Any]],
        remaining_keys: set[str],
    ) -> list[dict[str, Any]]:
        by_id: dict[str, dict[str, Any]] = {}
        for cluster in [*previous_clusters, *new_clusters]:
            kept = [k for k in (cluster.get("case_keys") or []) if k in remaining_keys]
            if not kept:
                continue
            updated = dict(cluster)
            updated["case_keys"] = kept
            updated["count"] = len(kept)
            by_id[updated["cluster_id"]] = updated
        result = list(by_id.values())
        result.sort(key=lambda item: (-int(item.get("count") or 0), str(item.get("module") or "")))
        return result

    def cancel_session(
        self,
        session_id: str,
        principal: CurrentUser,
        *,
        reason: str = "",
    ) -> dict[str, Any]:
        session = self._require_session_access(session_id, principal, require_human=True)
        if session["status"] in TERMINAL_SESSION_STATUSES:
            raise ValueError(f"Session '{session_id}' is already in terminal status '{session['status']}'")
        updated = self.store.update_session(
            session_id,
            status=SESSION_STATUS_CANCELLED,
            halt_reason=reason.strip() or "Cancelled by user",
            finished_at=utc_now_iso(),
        )
        return self._decorate_session(updated)

    def export_patch_series(
        self,
        session_id: str,
        principal: CurrentUser,
    ) -> dict[str, Any]:
        """Export the clean verified patch stack for Gerrit Review / Git apply."""
        session = self._require_session_access(session_id, principal)
        patches = list(session.get("active_patch_stack") or [])
        combined_diffs = [
            f"# Patch {idx + 1}: {p.get('summary', '')}\n{p.get('unified_diff', '').rstrip()}\n"
            for idx, p in enumerate(patches)
            if p.get("unified_diff")
        ]
        all_touched = sorted({
            f
            for p in patches
            for f in (p.get("touched_files") or [])
        })
        baseline_count = len(session.get("baseline_failures") or [])
        current_count = len(session.get("current_failures") or [])
        return {
            "session_id": session["id"],
            "name": session["name"],
            "status": session["status"],
            "converged": session["status"] == SESSION_STATUS_CONVERGED,
            "summary": {
                "baseline_failures": baseline_count,
                "remaining_failures": current_count,
                "fixed_failures": max(0, baseline_count - current_count),
                "flaky_quarantined": len(session.get("flaky_cases") or []),
                "iterations_executed": session["iteration_count"],
                "rolled_back_count": len(session.get("rolled_back_patches") or []),
            },
            "touched_files": all_touched,
            "patch_series": [
                {
                    "order": idx + 1,
                    "patch_id": p.get("patch_id", ""),
                    "iteration_index": p.get("iteration_index", 0),
                    "summary": p.get("summary", ""),
                    "rationale": p.get("rationale", ""),
                    "touched_files": p.get("touched_files", []),
                    "gerrit_patch": p.get("gerrit_patch"),
                    "unified_diff": p.get("unified_diff", ""),
                }
                for idx, p in enumerate(patches)
            ],
            "combined_unified_diff": "\n".join(combined_diffs),
            "flaky_cases": session.get("flaky_cases") or [],
        }

    def tick(self) -> dict[str, int]:
        """Worker maintenance hook: advance all active convergence sessions."""
        synced = 0
        transitioned = 0
        woken = 0
        for session in self.store.list_sessions(active_only=True, limit=200):
            if session["status"] not in ACTIVE_POLL_SESSION_STATUSES:
                continue
            prev_status = session["status"]
            try:
                updated = self.sync_session(session["id"])
                synced += 1
                if updated["status"] != prev_status:
                    transitioned += 1
                    if updated["status"] in WAKEABLE_SESSION_STATUSES:
                        woken += 1
            except Exception:
                logger.warning(
                    "[ConvergenceService] failed to sync session %s",
                    session.get("id"),
                    exc_info=True,
                )
        return {
            "synced_sessions": synced,
            "transitioned_sessions": transitioned,
            "woken_sessions": woken,
        }
