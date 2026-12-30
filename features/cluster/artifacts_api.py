"""Cluster artifact transfer and retrieval endpoints."""

from __future__ import annotations

import hashlib
import logging
import re
import shutil
import uuid
from functools import partial
from pathlib import Path

from fastapi import APIRouter, Header, Query, Request

from foundation.config.private import atomic_binary_output
from foundation.observability.evidence_delivery import (
    pinned_evidence_handoff,
    pinned_evidence_response,
)
from foundation.storage.files import (
    EvidenceDigestMismatchError,
    EvidenceFileChangedError,
    open_regular_file,
)
from foundation.transfer.uploads import stream_merge_chunks
from foundation.web.error_model import ApiError

from .api import _authenticate, service
from .config import configured_max_bytes
from .jobs.api import _require_job_access
from .models import ArtifactUploadComplete, ArtifactUploadInit
from .report_index import index_cluster_report
from .repository import utc_now


router = APIRouter()
logger = logging.getLogger(__name__)


def _artifact_root() -> Path:
    return service().repository.db_path.parent / "artifacts"


def _artifact_upload_root() -> Path:
    return service().repository.db_path.parent / "artifact-uploads"


def purge_orphan_artifact_uploads(max_age_seconds: int = 24 * 3600) -> dict[str, int]:
    """Remove stale cluster artifact upload directories and their DB rows."""
    import time
    from datetime import datetime, timezone

    root = _artifact_upload_root()
    cutoff = time.time() - max(0, int(max_age_seconds))
    cutoff_iso = datetime.fromtimestamp(cutoff, tz=timezone.utc).isoformat()
    removed_ids: list[str] = []
    if root.is_dir():
        for entry in list(root.iterdir()):
            if not entry.is_dir() or entry.is_symlink():
                continue
            try:
                newest = entry.stat().st_mtime
                for child in entry.rglob("*"):
                    try:
                        newest = max(newest, child.stat().st_mtime)
                    except OSError:
                        continue
            except OSError:
                continue
            if newest < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
                if not entry.exists():
                    removed_ids.append(entry.name)
    removed_rows = 0
    with service().repository.connect() as conn:
        for upload_id in removed_ids:
            cur = conn.execute(
                "DELETE FROM cluster_artifact_uploads WHERE id=?",
                (upload_id,),
            )
            removed_rows += int(cur.rowcount or 0)
        stale_rows = conn.execute(
            "SELECT id FROM cluster_artifact_uploads WHERE updated_at < ?",
            (cutoff_iso,),
        ).fetchall()
        for row in stale_rows:
            upload_id = str(row["id"])
            if not (root / upload_id).exists():
                cur = conn.execute(
                    "DELETE FROM cluster_artifact_uploads WHERE id=?",
                    (upload_id,),
                )
                removed_rows += int(cur.rowcount or 0)
    return {"removed_dirs": len(removed_ids), "removed_rows": removed_rows}


def _artifact_job(job_id: str, attempt_id: str, worker_id: str) -> dict:
    job = service().repository.get_job(job_id)
    if (not job or job["assigned_worker_id"] != worker_id
            or job["current_attempt_id"] != attempt_id):
        raise ApiError.not_found("job attempt not found for worker")
    return job


def _safe_artifact_name(filename: str) -> str:
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", Path(filename).name)
    if safe_name in {"", ".", ".."}:
        raise ApiError.malformed_request("invalid filename")
    return safe_name


def _require_current_worker(worker_id: str, session_id: str, generation: int) -> None:
    """A worker that lost its connection generation cannot publish artifacts."""
    from .commands_api import _require_worker_session

    _require_worker_session(worker_id, session_id, generation)


def _artifact_upload(upload_id: str, worker_id: str) -> dict:
    with service().repository.connect() as conn:
        row = conn.execute(
            "SELECT * FROM cluster_artifact_uploads WHERE id=? AND worker_id=?",
            (upload_id, worker_id),
        ).fetchone()
    if row is None:
        raise ApiError.not_found("artifact upload not found for worker")
    return dict(row)


def _uploaded_chunk_indexes(upload_id: str) -> list[int]:
    chunk_dir = _artifact_upload_root() / upload_id / "chunks"
    result = []
    for path in chunk_dir.glob("*.part") if chunk_dir.is_dir() else []:
        try:
            result.append(int(path.stem))
        except ValueError:
            continue
    return sorted(result)


@router.post("/jobs/{job_id}/artifacts/uploads")
def init_artifact_upload(
    job_id: str,
    body: ArtifactUploadInit,
    worker_id: str = Header(alias="X-GMS-Worker-ID"),
    authorization: str | None = Header(default=None),
    worker_session: str = Header(default="", alias="X-GMS-Worker-Session"),
    worker_generation: int = Header(default=0, alias="X-GMS-Worker-Generation"),
):
    _authenticate(worker_id, authorization)
    _require_current_worker(worker_id, worker_session, worker_generation)
    _artifact_job(job_id, body.attempt_id, worker_id)
    safe_name = _safe_artifact_name(body.filename)
    max_bytes = configured_max_bytes(
        "GMS_CLUSTER_ARTIFACT_MAX_BYTES", service().config.artifact_max_bytes
    )
    if body.size_bytes > max_bytes:
        raise ApiError.payload_too_large("artifact is too large")
    expected_count = max(1, (body.size_bytes + body.chunk_size - 1) // body.chunk_size)
    if body.chunk_count != expected_count:
        raise ApiError.malformed_request("artifact chunk count does not match its declared size")
    now = utc_now()
    with service().repository.connect() as conn:
        existing = conn.execute(
            "SELECT * FROM cluster_artifact_uploads WHERE attempt_id=? AND filename=?",
            (body.attempt_id, safe_name),
        ).fetchone()
        if existing is not None:
            current = dict(existing)
            same = (current["worker_id"] == worker_id
                    and current["size_bytes"] == body.size_bytes
                    and current["sha256"] == body.sha256
                    and current["chunk_size"] == body.chunk_size
                    and current["chunk_count"] == body.chunk_count)
            if same:
                return {"success": True, "upload": current,
                        "uploaded_chunks": _uploaded_chunk_indexes(current["id"])}
            shutil.rmtree(_artifact_upload_root() / current["id"], ignore_errors=True)
            conn.execute("DELETE FROM cluster_artifact_uploads WHERE id=?", (current["id"],))
        upload_id = f"upload-{uuid.uuid4().hex}"
        conn.execute("""INSERT INTO cluster_artifact_uploads
            (id,job_id,attempt_id,worker_id,filename,artifact_type,size_bytes,sha256,
             chunk_size,chunk_count,status,created_at,updated_at,completed_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,'uploading',?,?,'')""",
            (upload_id, job_id, body.attempt_id, worker_id, safe_name,
             body.artifact_type, body.size_bytes, body.sha256, body.chunk_size,
             body.chunk_count, now, now))
    upload = _artifact_upload(upload_id, worker_id)
    return {"success": True, "upload": upload, "uploaded_chunks": []}


@router.get("/jobs/{job_id}/artifacts/uploads/{upload_id}")
def get_artifact_upload(
    job_id: str,
    upload_id: str,
    worker_id: str = Header(alias="X-GMS-Worker-ID"),
    authorization: str | None = Header(default=None),
):
    _authenticate(worker_id, authorization)
    upload = _artifact_upload(upload_id, worker_id)
    if upload["job_id"] != job_id:
        raise ApiError.not_found("artifact upload not found for job")
    return {"success": True, "upload": upload,
            "uploaded_chunks": _uploaded_chunk_indexes(upload_id)}


@router.put("/jobs/{job_id}/artifacts/uploads/{upload_id}/chunks/{index}")
async def upload_artifact_chunk(
    job_id: str,
    upload_id: str,
    index: int,
    request: Request,
    worker_id: str = Header(alias="X-GMS-Worker-ID"),
    authorization: str | None = Header(default=None),
    chunk_sha256: str = Header(alias="X-Chunk-SHA256"),
    worker_session: str = Header(default="", alias="X-GMS-Worker-Session"),
    worker_generation: int = Header(default=0, alias="X-GMS-Worker-Generation"),
):
    _authenticate(worker_id, authorization)
    _require_current_worker(worker_id, worker_session, worker_generation)
    upload = _artifact_upload(upload_id, worker_id)
    if upload["job_id"] != job_id or upload["status"] != "uploading":
        raise ApiError.conflict("artifact upload no longer accepts chunks")
    if index < 0 or index >= int(upload["chunk_count"]):
        raise ApiError.malformed_request("invalid artifact chunk index")
    expected_size = int(upload["chunk_size"])
    if index == int(upload["chunk_count"]) - 1:
        expected_size = int(upload["size_bytes"]) - index * int(upload["chunk_size"])
    chunk_dir = _artifact_upload_root() / upload_id / "chunks"
    destination = chunk_dir / f"{index:08d}.part"
    digest = hashlib.sha256()
    total = 0
    with atomic_binary_output(destination, sync_file=False) as output:
        async for block in request.stream():
            total += len(block)
            if total > expected_size:
                raise ApiError.payload_too_large('artifact chunk is too large')
            digest.update(block)
            output.write(block)
        if total != expected_size or digest.hexdigest() != chunk_sha256:
            raise ApiError.conflict("artifact chunk checksum or size mismatch")
        _require_current_worker(worker_id, worker_session, worker_generation)
    with service().repository.connect() as conn:
        conn.execute("UPDATE cluster_artifact_uploads SET updated_at=? WHERE id=?",
                     (utc_now(), upload_id))
    return {"success": True, "index": index, "size_bytes": total}


@router.post("/jobs/{job_id}/artifacts/uploads/{upload_id}/complete")
def complete_artifact_upload(
    job_id: str,
    upload_id: str,
    body: ArtifactUploadComplete,
    worker_id: str = Header(alias="X-GMS-Worker-ID"),
    authorization: str | None = Header(default=None),
    worker_session: str = Header(default="", alias="X-GMS-Worker-Session"),
    worker_generation: int = Header(default=0, alias="X-GMS-Worker-Generation"),
):
    _authenticate(worker_id, authorization)
    _require_current_worker(worker_id, worker_session, worker_generation)
    upload = _artifact_upload(upload_id, worker_id)
    if upload["job_id"] != job_id:
        raise ApiError.not_found("artifact upload not found for job")
    if upload["status"] == "completed":
        artifacts = [item for item in service().repository.list_artifacts(job_id)
                     if item["attempt_id"] == upload["attempt_id"]
                     and item["filename"] == upload["filename"]]
        return {"success": True, "artifact": artifacts[0] if artifacts else None,
                "already_completed": True}
    if body.chunk_count != int(upload["chunk_count"]):
        raise ApiError.conflict("artifact chunks are incomplete")
    chunks = [_artifact_upload_root() / upload_id / "chunks" / f"{index:08d}.part"
              for index in range(body.chunk_count)]
    if not all(path.is_file() for path in chunks):
        raise ApiError.conflict("artifact chunks are incomplete")
    destination_dir = _artifact_root() / job_id / upload["attempt_id"]
    destination = destination_dir / upload["filename"]
    with atomic_binary_output(destination) as output:
        total, merged_sha256 = stream_merge_chunks(
            chunks, output, chunk_size=4 * 1024 * 1024,
        )
        if total != int(upload["size_bytes"]) or merged_sha256 != upload["sha256"]:
            raise ApiError.conflict("artifact checksum or size mismatch")
        artifact = service().repository.record_artifact({
            "job_id": job_id, "attempt_id": upload["attempt_id"],
            "worker_id": worker_id, "filename": upload["filename"],
            "relative_path": str(destination.relative_to(_artifact_root())),
            "artifact_type": upload["artifact_type"], "size_bytes": total,
            "sha256": upload["sha256"],
        }, expected_generation=worker_generation)
        if artifact is None:
            raise ApiError.conflict("stale worker session")
    completed_at = utc_now()
    with service().repository.connect() as conn:
        conn.execute("""UPDATE cluster_artifact_uploads
            SET status='completed',updated_at=?,completed_at=? WHERE id=?""",
            (completed_at, completed_at, upload_id))
    shutil.rmtree(_artifact_upload_root() / upload_id, ignore_errors=True)
    if str(upload["artifact_type"]).startswith("report"):
        index_cluster_report(_artifact_job(job_id, upload["attempt_id"], worker_id),
                             destination_dir, artifact)
    return {"success": True, "artifact": artifact}


@router.put("/jobs/{job_id}/artifacts/{filename}")
async def upload_artifact(
    job_id: str,
    filename: str,
    request: Request,
    attempt_id: str = Query(...),
    artifact_type: str = Query(default="file"),
    worker_id: str = Header(alias="X-GMS-Worker-ID"),
    authorization: str | None = Header(default=None),
    worker_session: str = Header(default="", alias="X-GMS-Worker-Session"),
    worker_generation: int = Header(default=0, alias="X-GMS-Worker-Generation"),
):
    _authenticate(worker_id, authorization)
    _require_current_worker(worker_id, worker_session, worker_generation)
    job = service().repository.get_job(job_id)
    if (
        not job
        or job["assigned_worker_id"] != worker_id
        or job["current_attempt_id"] != attempt_id
    ):
        raise ApiError.not_found("job attempt not found for worker")
    safe_name = _safe_artifact_name(filename)
    max_bytes = configured_max_bytes(
        "GMS_CLUSTER_ARTIFACT_MAX_BYTES", service().config.artifact_max_bytes
    )
    destination_dir = _artifact_root() / job_id / attempt_id
    destination = destination_dir / safe_name
    digest = hashlib.sha256()
    total = 0
    with atomic_binary_output(destination) as output:
        async for chunk in request.stream():
            total += len(chunk)
            if total > max_bytes:
                raise ApiError.payload_too_large('artifact is too large')
            digest.update(chunk)
            output.write(chunk)
        artifact = service().repository.record_artifact({
            "job_id": job_id,
            "attempt_id": attempt_id,
            "worker_id": worker_id,
            "filename": safe_name,
            "relative_path": str(destination.relative_to(_artifact_root())),
            "artifact_type": artifact_type,
            "size_bytes": total,
            "sha256": digest.hexdigest(),
        }, expected_generation=worker_generation)
        if artifact is None:
            raise ApiError.conflict("stale worker session")
    if artifact_type.startswith("report"):
        index_cluster_report(job, destination_dir, artifact)
    return {"success": True, "artifact": artifact}


@router.get("/jobs/{job_id}/artifacts")
def list_artifacts(job_id: str, request: Request):
    job = service().repository.get_job(job_id)
    if not job:
        raise ApiError.not_found("job not found")
    _require_job_access(request, job)
    return {
        "success": True,
        "artifacts": service().repository.list_artifacts(job_id),
    }


# Serve one job artifact as the exact bytes its recorded checksum describes.
# Access control and path containment stay here; the artifact is then copied and
# hashed through the shared evidence delivery, and the copy must digest to the
# checksum recorded when the Worker uploaded it, so the ETag always describes
# the delivered bytes.
@router.get("/jobs/{job_id}/artifacts/{artifact_id}/download")
async def download_artifact(job_id: str, artifact_id: str, request: Request):
    job = service().repository.get_job(job_id)
    if not job:
        raise ApiError.not_found("job not found")
    _require_job_access(request, job)
    artifacts = [
        item
        for item in service().repository.list_artifacts(job_id)
        if item["id"] == artifact_id
    ]
    if not artifacts:
        raise ApiError.not_found("artifact not found")
    artifact = artifacts[0]
    path = (_artifact_root() / artifact["relative_path"]).resolve()
    if not path.is_relative_to(_artifact_root().resolve()):
        raise ApiError.not_found("artifact file not found")
    try:
        pinned = await pinned_evidence_handoff(
            partial(open_regular_file, path),
            expected_sha256=artifact.get("sha256"),
            name=path.name,
        )
    except OSError as exc:
        raise _artifact_download_error(exc) from exc
    return pinned_evidence_response(pinned, filename=artifact["filename"])


def _artifact_download_error(exc: OSError) -> ApiError:
    """Map a failed artifact copy to its typed envelope without host paths.

    A digest that disagrees with the record and a file that changed while it was
    copied are both version conflicts (409): nothing is served, and the caller
    should fetch the artifact again. A missing file is 404 and an unreadable one
    is a dependency failure; neither carries artifact bytes or host paths.
    """
    if isinstance(exc, EvidenceDigestMismatchError):
        return ApiError.conflict(
            "artifact bytes do not match the checksum recorded at upload",
            details=exc.details,
        )
    if isinstance(exc, EvidenceFileChangedError):
        # Not a digest verdict: no expected/actual checksum is reported.
        return ApiError.conflict("artifact changed while it was read; fetch it again")
    if isinstance(exc, (FileNotFoundError, NotADirectoryError, IsADirectoryError)):
        return ApiError.not_found("artifact file not found")
    logger.warning("[ARTIFACT] artifact is unreadable: %s", type(exc).__name__)
    return ApiError.dependency_unavailable("artifact file is not readable")
