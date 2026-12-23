"""Convergence session status constants, request/policy models, and shared helpers."""

from __future__ import annotations

import json
import logging
from typing import Any

from pydantic import BaseModel, Field

from features.auth import AGENT_ROLE, CurrentUser, is_machine_principal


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
        from features.reports import test_report_db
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
