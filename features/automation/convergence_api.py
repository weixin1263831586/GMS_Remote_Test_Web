"""REST API for autonomous test-fix-rebuild-verify convergence sessions."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from features.auth import CurrentUser, require_human_principal, require_permission
from foundation.error_model import ApiError

from .convergence import (
    ConvergenceService,
    ConvergenceSessionCreateRequest,
    PatchProposalRequest,
)


router = APIRouter(prefix="/convergence")


class ConvergenceReasonRequest(BaseModel):
    reason: str = Field(default="", max_length=500)


def _service() -> ConvergenceService:
    from .api import automation_service

    return ConvergenceService(automation_service)


def _require_human_convergence_operator(request: Request) -> CurrentUser:
    principal = require_human_principal(request)
    if not principal.has_permission("automation.convergence"):
        raise ApiError.forbidden("Permission required: automation.convergence")
    return principal


def _map_error(exc: Exception) -> ApiError:
    if isinstance(exc, LookupError):
        return ApiError.not_found(str(exc))
    if isinstance(exc, PermissionError):
        return ApiError.forbidden(str(exc))
    return ApiError.malformed_request(str(exc))


@router.post("/runs/{run_id}/triage")
def triage_automation_run(
    run_id: str,
    user: CurrentUser = Depends(require_permission("automation.read")),
):
    """Phase 1: Cluster failures and separate env vs code issues for any automation run."""
    try:
        result = _service().triage_run(run_id, user)
    except (LookupError, PermissionError, ValueError) as exc:
        raise _map_error(exc) from exc
    return {"success": True, "data": result}


@router.get("/sessions")
def list_convergence_sessions(
    status: str = Query(default="", max_length=64),
    limit: int = Query(default=50, ge=1, le=200),
    user: CurrentUser = Depends(require_permission("automation.read")),
):
    try:
        items = _service().list_sessions(user, status=status, limit=limit)
    except (LookupError, PermissionError, ValueError) as exc:
        raise _map_error(exc) from exc
    return {"success": True, "data": {"items": items}}


@router.post("/sessions")
def create_convergence_session(
    req: ConvergenceSessionCreateRequest,
    request: Request,
):
    """Human-only: create and authorize a bounded autonomous convergence session."""
    principal = _require_human_convergence_operator(request)
    try:
        session = _service().create_session(req, principal)
    except (LookupError, PermissionError, ValueError) as exc:
        raise _map_error(exc) from exc
    return {"success": True, "data": session}


@router.get("/sessions/{session_id}")
def get_convergence_session(
    session_id: str,
    sync: bool = Query(default=True),
    user: CurrentUser = Depends(require_permission("automation.read")),
):
    try:
        session = _service().get_session(session_id, user, sync=sync)
    except (LookupError, PermissionError, ValueError) as exc:
        raise _map_error(exc) from exc
    return {"success": True, "data": session}


@router.get("/sessions/{session_id}/evidence")
def get_convergence_evidence(
    session_id: str,
    cluster_id: str = Query(default="", max_length=64),
    user: CurrentUser = Depends(require_permission("automation.read")),
):
    """Return structured failure clusters, active patches, and rollback feedback for the Agent."""
    try:
        bundle = _service().get_evidence_bundle(session_id, user, cluster_id=cluster_id)
    except (LookupError, PermissionError, ValueError) as exc:
        raise _map_error(exc) from exc
    return {"success": True, "data": bundle}


@router.post("/sessions/{session_id}/proposals")
def submit_convergence_patch_proposal(
    session_id: str,
    req: PatchProposalRequest,
    user: CurrentUser = Depends(require_permission("automation.convergence")),
):
    """Agent or Human: submit a validated patch proposal for targeted verification."""
    try:
        result = _service().submit_patch_proposal(session_id, req, user)
    except (LookupError, PermissionError, ValueError) as exc:
        raise _map_error(exc) from exc
    return {"success": True, "data": result}


@router.post("/sessions/{session_id}/iterations/{iteration_id}/approve")
def approve_convergence_iteration(
    session_id: str,
    iteration_id: str,
    request: Request,
):
    """Human-only: approve a queued patch proposal and dispatch the verification run."""
    principal = _require_human_convergence_operator(request)
    try:
        result = _service().approve_iteration(session_id, iteration_id, principal)
    except (LookupError, PermissionError, ValueError) as exc:
        raise _map_error(exc) from exc
    return {"success": True, "data": result}


@router.post("/sessions/{session_id}/iterations/{iteration_id}/reject")
def reject_convergence_iteration(
    session_id: str,
    iteration_id: str,
    req: ConvergenceReasonRequest,
    request: Request,
):
    """Human-only: reject a queued patch proposal."""
    principal = _require_human_convergence_operator(request)
    try:
        result = _service().reject_iteration(session_id, iteration_id, principal, reason=req.reason)
    except (LookupError, PermissionError, ValueError) as exc:
        raise _map_error(exc) from exc
    return {"success": True, "data": result}


@router.post("/sessions/{session_id}/full-regression")
def trigger_convergence_full_regression(
    session_id: str,
    user: CurrentUser = Depends(require_permission("automation.convergence")),
):
    """Agent or Human: dispatch final full-suite regression after targeted clusters pass."""
    try:
        result = _service().trigger_full_regression(session_id, user)
    except (LookupError, PermissionError, ValueError) as exc:
        raise _map_error(exc) from exc
    return {"success": True, "data": result}


@router.post("/sessions/{session_id}/cancel")
def cancel_convergence_session(
    session_id: str,
    req: ConvergenceReasonRequest,
    request: Request,
):
    """Human-only: cancel an active convergence session."""
    principal = _require_human_convergence_operator(request)
    try:
        session = _service().cancel_session(session_id, principal, reason=req.reason)
    except (LookupError, PermissionError, ValueError) as exc:
        raise _map_error(exc) from exc
    return {"success": True, "data": session}


@router.get("/sessions/{session_id}/export-patches")
def export_convergence_patches(
    session_id: str,
    user: CurrentUser = Depends(require_permission("automation.read")),
):
    """Phase 3: Export the clean, verified patch series and convergence summary."""
    try:
        exported = _service().export_patch_series(session_id, user)
    except (LookupError, PermissionError, ValueError) as exc:
        raise _map_error(exc) from exc
    return {"success": True, "data": exported}


@router.get("/sessions/{session_id}/source")
def read_convergence_source_file(
    session_id: str,
    path: str = Query(..., min_length=1, max_length=512),
    start_line: int = Query(default=1, ge=1, le=500000),
    end_line: int = Query(default=200, ge=1, le=500000),
    user: CurrentUser = Depends(require_permission("automation.read")),
):
    """Breakpoint 6: Read a bounded slice of an SDK source file for this convergence session."""
    try:
        data = _service().read_source_file(
            session_id,
            user,
            path=path,
            start_line=start_line,
            end_line=end_line,
        )
    except (LookupError, PermissionError, ValueError) as exc:
        raise _map_error(exc) from exc
    return {"success": True, "data": data}


@router.post("/sessions/{session_id}/wake")
def wake_convergence_agent(
    session_id: str,
    force: bool = Query(default=True),
    user: CurrentUser = Depends(require_permission("automation.convergence")),
):
    """Breakpoint 6: Trigger an Agent wake-up notification for an actionable convergence session."""
    try:
        receipt = _service().trigger_wake(session_id, user, force=force)
    except (LookupError, PermissionError, ValueError) as exc:
        raise _map_error(exc) from exc
    return {"success": True, "data": receipt}
