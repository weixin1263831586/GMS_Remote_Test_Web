"""Autonomous test-fix-rebuild-verify convergence engine.

Coordinates:
- Failure triage: run-to-report failure clustering, anti-cheat patch guardrails,
  human-in-the-loop approval, and patch-carrying targeted reruns.
- Convergence loop: durable ConvergenceSession state machine, worker-tick
  progression, run-to-run failure diffing, automatic regression rollback, and
  circuit breakers.
- Incremental verification: modified-path minimal incremental build/flash
  mapping, flaky case oscillation quarantine, layered verification
  (targeted -> full regression), and clean final patch-series export.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Callable
from typing import Any

from features.auth import CurrentUser
from foundation.config.runtime_env import env_get

from .convergence_analysis import (
    cluster_report_failures,
    plan_incremental_strategy,
    select_verification_scope,
    validate_patch_proposal,
)
from .convergence_evidence import (
    build_sdk_source_context,
    extract_log_evidence,
    read_sdk_source_file,
)
from .convergence_models import (
    ACTIVE_POLL_SESSION_STATUSES as ACTIVE_POLL_SESSION_STATUSES,
)
from .convergence_models import (
    SESSION_STATUS_AWAITING_APPROVAL as SESSION_STATUS_AWAITING_APPROVAL,
)
from .convergence_models import (
    SESSION_STATUS_AWAITING_TRIAGE as SESSION_STATUS_AWAITING_TRIAGE,
)
from .convergence_models import (
    SESSION_STATUS_CANCELLED as SESSION_STATUS_CANCELLED,
)
from .convergence_models import (
    SESSION_STATUS_CONVERGED as SESSION_STATUS_CONVERGED,
)
from .convergence_models import (
    SESSION_STATUS_FULL_REGRESSION as SESSION_STATUS_FULL_REGRESSION,
)
from .convergence_models import (
    SESSION_STATUS_HALTED as SESSION_STATUS_HALTED,
)
from .convergence_models import (
    SESSION_STATUS_READY_FULL_REGRESSION as SESSION_STATUS_READY_FULL_REGRESSION,
)
from .convergence_models import (
    SESSION_STATUS_RUNNING_BASELINE as SESSION_STATUS_RUNNING_BASELINE,
)
from .convergence_models import (
    SESSION_STATUS_VERIFYING as SESSION_STATUS_VERIFYING,
)
from .convergence_models import (
    TERMINAL_SESSION_STATUSES as TERMINAL_SESSION_STATUSES,
)
from .convergence_models import (
    ConvergencePolicy as ConvergencePolicy,
)
from .convergence_models import (
    ConvergenceSessionCreateRequest as ConvergenceSessionCreateRequest,
)
from .convergence_models import (
    PatchProposalRequest as PatchProposalRequest,
)
from .convergence_models import (
    _default_report_loader as _default_report_loader,
)
from .convergence_models import (
    _is_human_principal as _is_human_principal,
)
from .convergence_models import (
    _json_list as _json_list,
)
from .convergence_models import (
    _json_obj as _json_obj,
)
from .convergence_store import ConvergenceStore
from .convergence_sync import ConvergenceSyncExportMixin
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


class ConvergenceService(ConvergenceSyncExportMixin):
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
        """Cluster failures and separate env vs code issues for any run."""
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

        # Inject build patches & incremental build/flash strategy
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
