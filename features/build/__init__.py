from contextlib import AbstractContextManager
from typing import Any

from fastapi import Query, Request

from features.build.evidence_reconcile import EVIDENCE_SEAL_MAX_ATTEMPTS
from features.build.executor import BuildExecutionError
from features.build.gerrit_workspace import patch_identities
from features.build.models import JOB_CANCELLED, JOB_FAILED, JOB_QUEUED, JOB_RUNNING
from features.build.provenance import BuildEvidenceError
from features.build.repository import BuildStore
from features.build.service import BuildArtifactConflictError, BuildNotFoundError, BuildService


def get_build_service() -> BuildService:
    """Return the currently configured service, not the import-time default."""
    from features.build import api

    return api.build_service


def open_build_artifact(
    job_id: str,
    path: str,
    *,
    automation_run_id: str | None = None,
) -> AbstractContextManager[tuple[Any, int]]:
    """Cross-feature surface: stream a completed job's artifact.

    Yields ``(binary stream, size)``; only artifacts reported by the job are
    readable, and the file must still match the size that record registered.
    ``automation_run_id`` requires the job to be bound to exactly that run;
    ``None`` keeps the internal opening that carries no ATS check.
    """
    return get_build_service().open_build_artifact(
        job_id, path, automation_run_id=automation_run_id
    )


async def list_build_jobs(
    request: Request,
    status: str = Query(""),
    limit: int = Query(50, ge=1, le=500),
):
    from features.build.api import list_build_jobs as _impl

    return await _impl(request, status=status, limit=limit)


__all__ = [
    "EVIDENCE_SEAL_MAX_ATTEMPTS",
    "JOB_CANCELLED",
    "JOB_FAILED",
    "JOB_QUEUED",
    "JOB_RUNNING",
    "BuildArtifactConflictError",
    "BuildEvidenceError",
    "BuildExecutionError",
    "BuildNotFoundError",
    "BuildStore",
    "get_build_service",
    "list_build_jobs",
    "open_build_artifact",
    "patch_identities",
]
