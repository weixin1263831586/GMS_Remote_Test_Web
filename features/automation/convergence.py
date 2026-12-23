"""Autonomous test-fix-rebuild-verify convergence engine (Phases 1, 2, and 3).

Coordinates:
- Phase 1: Run-to-report failure clustering, anti-cheat patch guardrails,
  human-in-the-loop approval, and patch-carrying targeted reruns.
- Phase 2: Durable ConvergenceSession state machine, worker-tick progression,
  run-to-run failure diffing, automatic regression rollback, and circuit breakers.
- Phase 3: Modified-path minimal incremental build/flash mapping, flaky case
  oscillation quarantine, layered verification (targeted -> full regression),
  and clean final patch-series export.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, Field

from features.auth import AGENT_ROLE, CurrentUser, is_machine_principal
from foundation.runtime_env import env_get

from .convergence_analysis import (
    cluster_report_failures,
    detect_flaky_cases,
    diff_failure_sets,
    plan_incremental_strategy,
    select_verification_scope,
    validate_patch_proposal,
)
from .convergence_evidence import (
    build_sdk_source_context,
    extract_log_evidence,
    read_sdk_source_file,
)
from .convergence_store import ConvergenceStore
from .convergence_wake import (
    WAKEABLE_SESSION_STATUSES,
    default_wake_dispatcher,
)
from .models import (
    TERMINAL_STATUSES,
    AutomationRunCreateRequest,
    utc_now_iso,
)
from .plan_store import insert_prepared_run


logger = logging.getLogger(__name__)

SESSION_STATUS_RUNNING_BASELINE = "running_baseline"
SESSION_STATUS_AWAITING_TRIAGE = "awaiting_triage"
SESSION_STATUS_AWAITING_APPROVAL = "awaiting_approval"
SESSION_STATUS_VERIFYING = "verifying"
SESSION_STATUS_READY_FULL_REGRESSION = "ready_full_regression"
SESSION_STATUS_FULL_REGRESSION = "full_regression"
SESSION_STATUS_CONVERGED = "converged"
SESSION_STATUS_HALTED = "halted"
SESSION_STATUS_CANCELLED = "cancelled"

ACTIVE_POLL_SESSION_STATUSES = frozenset({
    SESSION_STATUS_RUNNING_BASELINE,
    SESSION_STATUS_VERIFYING,
    SESSION_STATUS_FULL_REGRESSION,
})

TERMINAL_SESSION_STATUSES = frozenset({
    SESSION_STATUS_CONVERGED,
    SESSION_STATUS_HALTED,
    SESSION_STATUS_CANCELLED,
})


class ConvergencePolicy(BaseModel):
    max_iterations: int = Field(default=8, ge=1, le=50)
    max_stagnant_rounds: int = Field(default=3, ge=1, le=20)
    max_consecutive_build_failures: int = Field(default=2, ge=1, le=10)
    auto_approve_within_allowlist: bool = Field(default=False)
    allowed_path_prefixes: list[str] = Field(default_factory=list)
    allowed_devices: list[str] = Field(default_factory=list)
    anti_cheat_enabled: bool = Field(default=True)
    enable_incremental_mapping: bool = Field(default=True)
    flaky_flip_threshold: int = Field(default=2, ge=1, le=10)
    max_files_per_patch: int = Field(default=20, ge=1, le=100)
    max_lines_per_patch: int = Field(default=1200, ge=10, le=10000)
    exempted_cases: list[str] = Field(default_factory=list)
    auto_wake_enabled: bool = Field(default=False)
    wake_webhook_url: str = Field(default="", max_length=512)
    wake_cooldown_seconds: int = Field(default=120, ge=5, le=86400)


class ConvergenceSessionCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    base_run_id: str = Field(min_length=1, max_length=128)
    policy: ConvergencePolicy = Field(default_factory=ConvergencePolicy)


class PatchProposalRequest(BaseModel):
    summary: str = Field(min_length=1, max_length=500)
    unified_diff: str = Field(default="")
    gerrit_patch: dict[str, Any] | None = Field(default=None)
    target_cluster_ids: list[str] = Field(default_factory=list)
    verification_phase: str = Field(default="targeted")
    rationale: str = Field(default="", max_length=4000)


def _json_obj(raw: str | dict[str, Any] | None) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def _json_list(raw: str | list[Any] | None) -> list[Any]:
    if isinstance(raw, list):
        return list(raw)
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except (TypeError, ValueError):
        return []


def _default_report_loader(run: dict[str, Any]) -> dict[str, Any] | None:
    """Resolve stored TestReportDB payload by report_id or automation_run_id."""
    try:
        from features.reports.repository import test_report_db
    except Exception:
        return None
    report_id = str(run.get("report_id") or "").strip()
    owner_id = str(run.get("created_by") or "").strip() or None
    if report_id:
        try:
            report = test_report_db.get_report(report_id, owner_id=owner_id, include_all=owner_id is None)
            if report:
                return report
        except Exception:
            logger.debug("Report lookup by report_id=%s failed", report_id, exc_info=True)
    run_id = str(run.get("id") or "").strip()
    if run_id:
        try:
            reports = test_report_db.get_reports(
                limit=1,
                owner_id=owner_id,
                include_all=owner_id is None,
                automation_run_id=run_id,
            )
            if reports:
                return reports[0]
        except Exception:
            logger.debug("Report lookup by automation_run_id=%s failed", run_id, exc_info=True)
    return None


def _is_human_principal(principal: CurrentUser | None) -> bool:
    if principal is None:
        return False
    return (
        principal.role not in {AGENT_ROLE, "agent", "worker_service"}
        and not is_machine_principal(principal)
        and principal.actor_id == principal.resource_owner_id
    )


class ConvergenceService:
    """Orchestrates bounded autonomous convergence loops on top of AutomationService."""

    def __init__(
        self,
        automation_service,
        *,
        report_loader: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
        wake_dispatcher: Any | None = None,
        source_reader: Callable[..., dict[str, Any]] | None = None,
    ):
        self.automation_service = automation_service
        self.store = ConvergenceStore(automation_service.store)
        self.report_loader = report_loader or _default_report_loader
        self.wake_dispatcher = wake_dispatcher or default_wake_dispatcher
        self.source_reader = source_reader or read_sdk_source_file

    @staticmethod
    def _require_human(principal: CurrentUser | None, action: str = "this operation") -> CurrentUser:
        if not _is_human_principal(principal):
            raise PermissionError(f"Human account required for {action}")
        return principal  # type: ignore[return-value]

    def _require_session_access(
        self,
        session_id: str,
        principal: CurrentUser | None,
        *,
        require_human: bool = False,
    ) -> dict[str, Any]:
        if principal is None:
            raise PermissionError("Authentication required")
        if require_human:
            self._require_human(principal, "convergence session management")
        session = self.store.get_session(session_id)
        if session is None:
            raise LookupError(f"Convergence session not found: {session_id}")
        is_admin = principal.role == "admin" and _is_human_principal(principal)
        if not is_admin and session["created_by"] != principal.resource_owner_id:
            raise PermissionError("Access denied to convergence session")
        return session

    def triage_run(
        self,
        run_id: str,
        principal: CurrentUser | None,
        *,
        report_payload: dict[str, Any] | None = None,
        flaky_cases: list[str] | None = None,
        exempted_cases: list[str] | None = None,
    ) -> dict[str, Any]:
        """Phase 1: Cluster failures and separate env vs code issues for any run."""
        run = self.automation_service.get_run(run_id)
        if principal is not None:
            is_admin = principal.role == "admin" and _is_human_principal(principal)
            if not is_admin and str(run.get("created_by") or "") != principal.resource_owner_id:
                raise PermissionError("Access denied to automation run")
        payload = report_payload if report_payload is not None else self.report_loader(run)
        triage = cluster_report_failures(
            payload,
            run=run,
            flaky_cases=flaky_cases,
            exempted_cases=exempted_cases,
        )
        return {
            "run_id": run["id"],
            "run_status": run["status"],
            "report_id": run.get("report_id", ""),
            "triage": triage,
        }

    def create_session(
        self,
        request: ConvergenceSessionCreateRequest,
        principal: CurrentUser,
    ) -> dict[str, Any]:
        """Create a human-authorized bounded convergence session anchored to a baseline run."""
        human = self._require_human(principal, "creating a convergence session")
        base_run = self.automation_service.get_run(request.base_run_id)
        is_admin = human.role == "admin"
        if not is_admin and str(base_run.get("created_by") or "") != human.resource_owner_id:
            raise PermissionError("Baseline run belongs to another user")

        session_id = f"conv_{uuid.uuid4().hex[:12]}"
        now = utc_now_iso()
        session = self.store.create_session({
            "id": session_id,
            "created_by": str(base_run.get("created_by") or human.resource_owner_id),
            "created_by_username": str(base_run.get("created_by_username") or human.username),
            "name": request.name.strip(),
            "status": SESSION_STATUS_RUNNING_BASELINE,
            "base_run_id": base_run["id"],
            "latest_run_id": base_run["id"],
            "latest_report_id": str(base_run.get("report_id") or ""),
            "policy": request.policy.model_dump(),
            "created_at": now,
        })
        self.store.create_iteration({
            "id": f"citer_{uuid.uuid4().hex[:12]}",
            "session_id": session_id,
            "iteration_index": 0,
            "phase": "baseline",
            "status": "dispatched",
            "run_id": base_run["id"],
            "report_id": str(base_run.get("report_id") or ""),
            "proposed_by": human.username,
            "approved_by": human.username,
            "approved_at": now,
            "created_at": now,
        })

        if base_run.get("status") in TERMINAL_STATUSES:
            session = self.sync_session(session_id)
        return self._decorate_session(session)

    def get_session(
        self,
        session_id: str,
        principal: CurrentUser,
        *,
        sync: bool = True,
    ) -> dict[str, Any]:
        session = self._require_session_access(session_id, principal)
        if sync and session["status"] in ACTIVE_POLL_SESSION_STATUSES:
            session = self.sync_session(session_id)
        return self._decorate_session(session)

    def list_sessions(
        self,
        principal: CurrentUser,
        *,
        status: str = "",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        is_admin = principal.role == "admin" and _is_human_principal(principal)
        owner = "" if is_admin else principal.resource_owner_id
        sessions = self.store.list_sessions(owner=owner, status=status, limit=limit)
        return [self._decorate_session(s) for s in sessions]

    def _decorate_session(self, session: dict[str, Any]) -> dict[str, Any]:
        iterations = self.store.list_iterations(session["id"])
        return {
            **session,
            "iterations": iterations,
            "baseline_failure_count": len(session.get("baseline_failures") or []),
            "current_failure_count": len(session.get("current_failures") or []),
            "active_patch_count": len(session.get("active_patch_stack") or []),
            "flaky_quarantined_count": len(session.get("flaky_cases") or []),
        }

    def get_evidence_bundle(
        self,
        session_id: str,
        principal: CurrentUser,
        *,
        cluster_id: str = "",
    ) -> dict[str, Any]:
        """Return structured triage clusters, patch history, and guardrails for the Agent."""
        session = self._require_session_access(session_id, principal)
        if session["status"] in ACTIVE_POLL_SESSION_STATUSES:
            session = self.sync_session(session_id)

        clusters = list(session.get("latest_clusters") or [])
        if cluster_id:
            clusters = [c for c in clusters if c.get("cluster_id") == cluster_id]

        iterations = self.store.list_iterations(session_id)
        last_iter = iterations[-1] if iterations else None

        latest_run: dict[str, Any] | None = None
        base_run: dict[str, Any] | None = None
        report_payload: dict[str, Any] | None = None
        try:
            latest_run_id = str(session.get("latest_run_id") or session.get("base_run_id") or "")
            if latest_run_id:
                latest_run = self.automation_service.get_run(latest_run_id)
                report_payload = self.report_loader(latest_run)
        except Exception:
            logger.debug("Failed to load latest run/report for evidence bundle", exc_info=True)
        try:
            base_run_id = str(session.get("base_run_id") or "")
            if base_run_id:
                base_run = (
                    latest_run
                    if latest_run is not None and latest_run.get("id") == base_run_id
                    else self.automation_service.get_run(base_run_id)
                )
        except Exception:
            logger.debug("Failed to load base run for SDK context", exc_info=True)

        log_evidence = extract_log_evidence(report_payload, clusters=clusters)
        sdk_context = build_sdk_source_context(base_run, session.get("policy"), clusters)

        return {
            "session_id": session["id"],
            "status": session["status"],
            "iteration_count": session["iteration_count"],
            "latest_run_id": session["latest_run_id"],
            "latest_report_id": session["latest_report_id"],
            "policy": session["policy"],
            "baseline_failure_count": len(session.get("baseline_failures") or []),
            "current_failure_count": len(session.get("current_failures") or []),
            "clusters": clusters,
            "log_evidence": log_evidence,
            "sdk_context": sdk_context,
            "flaky_cases": session.get("flaky_cases") or [],
            "active_patch_stack": [
                {
                    "patch_id": p.get("patch_id"),
                    "iteration_index": p.get("iteration_index"),
                    "summary": p.get("summary"),
                    "touched_files": p.get("touched_files", []),
                }
                for p in (session.get("active_patch_stack") or [])
            ],
            "rolled_back_patches": [
                {
                    "patch_id": p.get("patch_id"),
                    "iteration_index": p.get("iteration_index"),
                    "summary": p.get("summary"),
                    "rollback_reason": p.get("rollback_reason", ""),
                    "regressed_cases": p.get("regressed_cases", []),
                }
                for p in (session.get("rolled_back_patches") or [])
            ],
            "last_decision": last_iter.get("decision", "") if last_iter else "",
            "halt_reason": session.get("halt_reason", ""),
        }

    def read_source_file(
        self,
        session_id: str,
        principal: CurrentUser,
        *,
        path: str,
        start_line: int = 1,
        end_line: int = 200,
    ) -> dict[str, Any]:
        """Breakpoint 6: Read a bounded, read-only slice of an SDK source file for this session."""
        session = self._require_session_access(session_id, principal)
        base_run = self.automation_service.get_run(session["base_run_id"])
        result = self.source_reader(
            base_run,
            path,
            start_line=start_line,
            end_line=end_line,
            automation_store=self.automation_service.store,
        )
        return {
            "session_id": session["id"],
            **result,
        }

    def _should_auto_wake(self, policy: ConvergencePolicy) -> bool:
        if policy.auto_wake_enabled:
            return True
        global_flag = str(env_get("GMS_CONVERGENCE_AUTO_WAKE", "") or "").strip().lower()
        return global_flag in {"1", "true", "yes", "on"}

    def _maybe_wake_agent(
        self,
        session: dict[str, Any],
        *,
        prev_status: str = "",
        force: bool = False,
    ) -> dict[str, Any] | None:
        status = str(session.get("status") or "")
        if status not in WAKEABLE_SESSION_STATUSES:
            return None
        if not force and prev_status == status:
            return None
        policy = ConvergencePolicy.model_validate(session.get("policy") or {})
        if not force and not self._should_auto_wake(policy):
            return None
        try:
            return self.wake_dispatcher.dispatch(
                session,
                policy=policy.model_dump(),
                force=force,
            )
        except Exception:
            logger.warning(
                "[ConvergenceService] wake dispatch failed for session %s",
                session.get("id"),
                exc_info=True,
            )
            return None

    def trigger_wake(
        self,
        session_id: str,
        principal: CurrentUser,
        *,
        force: bool = True,
    ) -> dict[str, Any]:
        """Manually trigger an Agent wake-up notification for an actionable convergence session."""
        session = self._require_session_access(session_id, principal)
        if session["status"] in ACTIVE_POLL_SESSION_STATUSES:
            session = self.sync_session(session_id)
        if session["status"] not in WAKEABLE_SESSION_STATUSES:
            raise ValueError(
                f"Session '{session_id}' is in status '{session['status']}' and is not awaiting Agent action"
            )
        policy = ConvergencePolicy.model_validate(session.get("policy") or {})
        return self.wake_dispatcher.dispatch(
            session,
            policy=policy.model_dump(),
            force=force,
        )

    def submit_patch_proposal(
        self,
        session_id: str,
        proposal: PatchProposalRequest,
        principal: CurrentUser,
    ) -> dict[str, Any]:
        """Submit a patch proposal (Agent or Human), run anti-cheat + incremental mapping."""
        session = self._require_session_access(session_id, principal)
        if session["status"] in ACTIVE_POLL_SESSION_STATUSES:
            session = self.sync_session(session_id)

        if session["status"] not in {SESSION_STATUS_AWAITING_TRIAGE, SESSION_STATUS_READY_FULL_REGRESSION}:
            raise ValueError(
                f"Session '{session['id']}' is in status '{session['status']}' and cannot accept patch proposals"
            )

        policy = ConvergencePolicy.model_validate(session.get("policy") or {})
        if session["iteration_count"] >= policy.max_iterations:
            self.store.update_session(
                session_id,
                status=SESSION_STATUS_HALTED,
                halt_reason=f"Max iterations ({policy.max_iterations}) reached",
                finished_at=utc_now_iso(),
            )
            raise ValueError(f"Max iterations ({policy.max_iterations}) reached")

        if not proposal.unified_diff.strip() and not proposal.gerrit_patch:
            raise ValueError("Either unified_diff or gerrit_patch must be provided")

        guardrail = (
            validate_patch_proposal(
                proposal.unified_diff,
                allowed_path_prefixes=policy.allowed_path_prefixes,
                anti_cheat_enabled=policy.anti_cheat_enabled,
                max_files=policy.max_files_per_patch,
                max_changed_lines=policy.max_lines_per_patch,
            )
            if proposal.unified_diff.strip()
            else {
                "valid": True,
                "violations": [],
                "warnings": ["gerrit_patch_only: no inline unified_diff supplied for static line scan"],
                "touched_files": [],
                "added_lines": 0,
                "deleted_lines": 0,
                "allowlist_matched": not bool(policy.allowed_path_prefixes),
            }
        )

        if not guardrail["valid"]:
            raise ValueError("Patch rejected by guardrails: " + "; ".join(guardrail["violations"]))

        incremental_strategy = (
            plan_incremental_strategy(guardrail["touched_files"])
            if policy.enable_incremental_mapping
            else {
                "clean_mode": "incremental",
                "build_targets": ["full_incremental"],
                "flash_partitions": ["full"],
                "strategy_label": "incremental_disabled_fallback",
                "full_flash_required": True,
                "reasoning": "Incremental path mapping disabled by session policy.",
            }
        )

        phase = str(proposal.verification_phase or "targeted").strip().lower()
        if phase not in {"targeted", "module_regression", "full_regression"}:
            raise ValueError(f"Unsupported verification_phase: {phase}")

        verification_scope = select_verification_scope(
            session.get("latest_clusters") or [],
            target_cluster_ids=proposal.target_cluster_ids or None,
            phase=phase,
        )

        next_index = session["iteration_count"] + 1
        patch_id = f"patch_{uuid.uuid4().hex[:10]}"
        patch_record = {
            "patch_id": patch_id,
            "iteration_index": next_index,
            "summary": proposal.summary.strip(),
            "rationale": proposal.rationale.strip(),
            "unified_diff": proposal.unified_diff,
            "gerrit_patch": proposal.gerrit_patch,
            "touched_files": guardrail["touched_files"],
            "added_lines": guardrail["added_lines"],
            "deleted_lines": guardrail["deleted_lines"],
            "guardrail": guardrail,
            "incremental_strategy": incremental_strategy,
            "target_cluster_ids": list(proposal.target_cluster_ids),
        }

        can_auto_approve = (
            policy.auto_approve_within_allowlist
            and guardrail["valid"]
            and guardrail["allowlist_matched"]
        )

        now = utc_now_iso()
        iteration = self.store.create_iteration({
            "id": f"citer_{uuid.uuid4().hex[:12]}",
            "session_id": session_id,
            "iteration_index": next_index,
            "phase": phase,
            "status": "approved" if can_auto_approve else "awaiting_approval",
            "verification_scope": verification_scope,
            "patch_proposal": patch_record,
            "decision": "auto_approved" if can_auto_approve else "await_approval",
            "proposed_by": principal.username or principal.actor_id,
            "approved_by": "policy:auto_allowlist" if can_auto_approve else "",
            "approved_at": now if can_auto_approve else "",
            "created_at": now,
        })

        if can_auto_approve:
            return self._dispatch_iteration_run(session, iteration, actor=principal, auto_approved=True)

        updated = self.store.update_session(
            session_id,
            status=SESSION_STATUS_AWAITING_APPROVAL,
            iteration_count=next_index,
        )
        return {
            "session": self._decorate_session(updated),
            "iteration": iteration,
            "auto_approved": False,
        }

    def approve_iteration(
        self,
        session_id: str,
        iteration_id: str,
        principal: CurrentUser,
    ) -> dict[str, Any]:
        """Human approves a queued patch proposal and dispatches the targeted verification run."""
        session = self._require_session_access(session_id, principal, require_human=True)
        iteration = self.store.get_iteration(iteration_id)
        if iteration is None or iteration["session_id"] != session_id:
            raise LookupError(f"Convergence iteration not found: {iteration_id}")
        if iteration["status"] != "awaiting_approval":
            raise ValueError(f"Iteration '{iteration_id}' is in status '{iteration['status']}', not awaiting_approval")

        now = utc_now_iso()
        iteration = self.store.update_iteration(
            iteration_id,
            status="approved",
            approved_by=principal.username or principal.actor_id,
            approved_at=now,
            decision="human_approved",
        )
        return self._dispatch_iteration_run(session, iteration, actor=principal)

    def reject_iteration(
        self,
        session_id: str,
        iteration_id: str,
        principal: CurrentUser,
        *,
        reason: str = "",
    ) -> dict[str, Any]:
        """Human rejects a queued patch proposal, returning the session to awaiting_triage."""
        self._require_session_access(session_id, principal, require_human=True)
        iteration = self.store.get_iteration(iteration_id)
        if iteration is None or iteration["session_id"] != session_id:
            raise LookupError(f"Convergence iteration not found: {iteration_id}")
        if iteration["status"] != "awaiting_approval":
            raise ValueError(f"Iteration '{iteration_id}' is not awaiting_approval")

        iteration = self.store.update_iteration(
            iteration_id,
            status="rejected",
            decision=f"human_rejected:{reason.strip()}" if reason.strip() else "human_rejected",
        )
        session = self.store.update_session(
            session_id,
            status=SESSION_STATUS_AWAITING_TRIAGE,
        )
        self._maybe_wake_agent(session, prev_status=SESSION_STATUS_AWAITING_APPROVAL)
        return {"session": self._decorate_session(session), "iteration": iteration}

    def trigger_full_regression(
        self,
        session_id: str,
        principal: CurrentUser,
    ) -> dict[str, Any]:
        """Dispatch the final full-suite regression run using the verified active patch stack."""
        session = self._require_session_access(session_id, principal)
        if session["status"] not in {SESSION_STATUS_READY_FULL_REGRESSION, SESSION_STATUS_AWAITING_TRIAGE}:
            raise ValueError(
                f"Session '{session_id}' is in status '{session['status']}' and cannot start full regression"
            )

        policy = ConvergencePolicy.model_validate(session.get("policy") or {})
        if session["iteration_count"] >= policy.max_iterations:
            self.store.update_session(
                session_id,
                status=SESSION_STATUS_HALTED,
                halt_reason=f"Max iterations ({policy.max_iterations}) reached",
                finished_at=utc_now_iso(),
            )
            raise ValueError(f"Max iterations ({policy.max_iterations}) reached")

        next_index = session["iteration_count"] + 1
        now = utc_now_iso()
        iteration = self.store.create_iteration({
            "id": f"citer_{uuid.uuid4().hex[:12]}",
            "session_id": session_id,
            "iteration_index": next_index,
            "phase": "full_regression",
            "status": "approved",
            "verification_scope": {
                "phase": "full_regression",
                "modules": [],
                "test_cases": [],
                "full_suite": True,
            },
            "patch_proposal": {
                "summary": "Full regression verification of active patch stack",
                "patch_stack_size": len(session.get("active_patch_stack") or []),
            },
            "decision": "full_regression_dispatched",
            "proposed_by": principal.username or principal.actor_id,
            "approved_by": principal.username or principal.actor_id,
            "approved_at": now,
            "created_at": now,
        })
        return self._dispatch_iteration_run(session, iteration, actor=principal, append_patch=False)

    def _dispatch_iteration_run(
        self,
        session: dict[str, Any],
        iteration: dict[str, Any],
        *,
        actor: CurrentUser,
        append_patch: bool = True,
        auto_approved: bool = False,
    ) -> dict[str, Any]:
        """Materialize and queue a new AutomationRun with patches + incremental build + targeted scope."""
        base_run = self.automation_service.get_run(session["base_run_id"])
        policy = ConvergencePolicy.model_validate(session.get("policy") or {})

        patch_stack = list(session.get("active_patch_stack") or [])
        proposal = iteration.get("patch_proposal") or {}
        if append_patch and proposal.get("patch_id"):
            patch_stack.append(proposal)

        base_plan = _json_obj(base_run.get("test_plan_json"))
        new_plan = json.loads(json.dumps(base_plan))
        new_plan.pop("retry_dir", None)
        new_plan.pop("retry_fingerprint", None)

        # Inject build patches & Phase 3 incremental build/flash strategy
        build_cfg = new_plan.get("build") if isinstance(new_plan.get("build"), dict) else {}
        if build_cfg or patch_stack:
            build_cfg = dict(build_cfg)
            build_cfg.pop("server_password", None)
            build_cfg["clean_mode"] = "incremental"
            gerrit_patches = [p["gerrit_patch"] for p in patch_stack if isinstance(p.get("gerrit_patch"), dict)]
            if gerrit_patches:
                # Executors expect singular `gerrit_patch` (single dict or list of dicts).
                build_cfg["gerrit_patch"] = gerrit_patches[0] if len(gerrit_patches) == 1 else gerrit_patches
                build_cfg["gerrit_keep_patch"] = False
            conv_patches = [
                {
                    "patch_id": p.get("patch_id", ""),
                    "iteration_index": p.get("iteration_index", 0),
                    "summary": p.get("summary", ""),
                    "touched_files": p.get("touched_files", []),
                    "unified_diff": p.get("unified_diff", ""),
                }
                for p in patch_stack
                if p.get("unified_diff")
            ]
            if conv_patches:
                build_cfg["convergence_patches"] = conv_patches
                build_cfg["convergence_keep_patch"] = False
            new_plan["build"] = build_cfg

        strategy = proposal.get("incremental_strategy")
        if isinstance(strategy, dict) and iteration["phase"] != "full_regression":
            new_plan["convergence_incremental_strategy"] = strategy
            if not strategy.get("full_flash_required") and strategy.get("flash_partitions"):
                flash_cfg = dict(new_plan.get("flash") or {})
                flash_cfg["convergence_partitions"] = list(strategy["flash_partitions"])
                new_plan["flash"] = flash_cfg

        # Apply layered verification scope (targeted modules/cases vs full regression)
        scope = iteration.get("verification_scope") or {}
        if scope.get("full_suite") or iteration["phase"] == "full_regression":
            new_plan.pop("test_module", None)
            new_plan.pop("test_case", None)
            new_plan.pop("modules", None)
        else:
            modules = list(scope.get("modules") or [])
            cases = list(scope.get("test_cases") or [])
            if modules:
                new_plan["modules"] = modules
                if len(modules) == 1:
                    new_plan["test_module"] = modules[0]
                else:
                    new_plan.pop("test_module", None)
            if len(cases) == 1:
                single_case = str(cases[0] or "").strip()
                new_plan["test_case"] = (
                    single_case.split("::", 1)[1].strip()
                    if "::" in single_case
                    else single_case
                )
            else:
                new_plan.pop("test_case", None)
            if cases:
                new_plan["convergence_target_cases"] = cases

        new_plan["convergence_session_id"] = session["id"]
        new_plan["convergence_iteration_id"] = iteration["id"]
        new_plan["convergence_phase"] = iteration["phase"]

        devices = _json_list(base_run.get("devices_json"))
        if policy.allowed_devices:
            allowed_set = set(policy.allowed_devices)
            filtered_devices = [d for d in devices if d in allowed_set]
            devices = filtered_devices or list(policy.allowed_devices[:1])

        new_run_id = self.automation_service.new_run_id()
        create_req = AutomationRunCreateRequest(
            profile_id=base_run.get("profile_id", "manual"),
            source_type="convergence",
            source_key=f"convergence:{session['id']}:{iteration['iteration_index']}",
            project=base_run.get("project", ""),
            branch=base_run.get("branch", ""),
            gerrit_change_id=base_run.get("gerrit_change_id", ""),
            gerrit_patchset=base_run.get("gerrit_patchset", ""),
            gerrit_subject=f"[Convergence #{iteration['iteration_index']}] {proposal.get('summary', '')}".strip()[:200],
            owner=base_run.get("owner", ""),
            jenkins_job=base_run.get("jenkins_job", ""),
            artifact_url=base_run.get("artifact_url", ""),
            artifact_path=base_run.get("artifact_path", ""),
            devices=devices,
            test_plan=new_plan,
        )
        run_dict = create_req.to_run_dict(new_run_id)
        run_dict["created_by"] = str(session["created_by"])
        run_dict["created_by_username"] = str(session.get("created_by_username") or "")
        run_dict["actor_id"] = str(actor.actor_id or session["created_by"])
        run_dict["requested_by"] = str(actor.username or actor.actor_id or "")
        run_dict["granted_capabilities"] = str(base_run.get("granted_capabilities") or "")
        run_dict["worker_id"] = str(base_run.get("worker_id") or "")
        run_dict["retry_of_run_id"] = str(session.get("latest_run_id") or base_run["id"])

        with self.automation_service.store._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # Inherit encrypted run-level secrets (e.g. build_server_password) from the baseline run
            # without decrypting plaintext, so derived convergence builds keep SSH auth working.
            secret_rows = conn.execute(
                "SELECT name, encrypted_value FROM automation_run_secrets WHERE run_id = ?",
                (session["base_run_id"],),
            ).fetchall()
            inherited_secrets = {row["name"]: row["encrypted_value"] for row in secret_rows}
            insert_prepared_run(conn, {"run": run_dict, "secrets": inherited_secrets})
            conn.commit()

        next_session_status = (
            SESSION_STATUS_FULL_REGRESSION
            if iteration["phase"] == "full_regression"
            else SESSION_STATUS_VERIFYING
        )
        updated_iter = self.store.update_iteration(
            iteration["id"],
            status="dispatched",
            run_id=new_run_id,
        )
        updated_session = self.store.update_session(
            session["id"],
            status=next_session_status,
            latest_run_id=new_run_id,
            active_patch_stack=patch_stack,
            iteration_count=iteration["iteration_index"],
        )
        return {
            "session": self._decorate_session(updated_session),
            "iteration": updated_iter,
            "run_id": new_run_id,
            "auto_approved": auto_approved,
        }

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

        # Phase 3: Detect oscillating flaky cases across iterations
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
        """Phase 3: Export the clean verified patch stack for Gerrit Review / Git apply."""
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
