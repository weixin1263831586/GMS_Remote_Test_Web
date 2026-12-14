from contextlib import AbstractContextManager
from typing import Any

from features.build.executor import BuildExecutionError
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


__all__ = [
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
    "open_build_artifact",
]
