"""Public build job projections, log-page value types, and artifact helpers."""

from __future__ import annotations

import hashlib
import json
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from features.build.executor import BuildExecutionError, BuildFileVersion
from features.build.models import JOB_QUEUED, JOB_RUNNING


# A digest request streams the whole log; keep small logs in memory and let
# larger ones roll to a temporary file instead of buffering them entirely.
LOG_DIGEST_SPOOL_BYTES = 8 * 1024 * 1024
LOG_DIGEST_CHUNK_BYTES = 1024 * 1024


class BuildNotFoundError(LookupError):
    pass


class BuildLogPageConflictError(BuildExecutionError):
    """A log page request cannot be resumed safely from the caller's cursor.

    Raised when the attempt moved to another execution generation, the stored
    log handle no longer matches, or the file shrank/was replaced under the
    read, so a follower restarts from offset 0 instead of stitching bytes from
    two different attempts together.
    """


class BuildArtifactConflictError(BuildExecutionError):
    """An artifact read outlived the job context that authorized it.

    Raised when the opened file no longer has the size the completed job
    registered for that artifact, or when the job's status, attempt
    generation, run binding or artifact record moved before the reader
    finished, so bytes are never handed on under a context that changed under
    the read.
    """


@dataclass(frozen=True)
class LogPageRead:
    """One verified page plus what the launcher and the file could prove.

    ``closed`` is the launcher's ``.done`` marker (written after the log
    redirect closed); ``absent`` explains why no log content exists at all,
    which is different evidence from an empty log.
    """

    page: dict[str, Any]
    closed: bool = False
    absent: str = ""


def absent_log_reason(job: dict[str, Any]) -> str:
    """Explain why a job has no log path yet, which is not "empty log"."""
    status = str(job.get("status") or "")
    if status == JOB_QUEUED:
        return "job_not_started"
    if status == JOB_RUNNING:
        return "launch_not_materialized"
    return "no_log_path"


def log_source_conflict(
    before: BuildFileVersion,
    after: BuildFileVersion,
    *,
    covered_end: int,
    closed: bool = False,
) -> str:
    """Return a resume-conflict message when the read window lost its source."""
    if before.path_size and not after.path_size:
        return "构建日志读取期间已消失，请从 offset 0 重新读取"
    if before.path_matches_handle is False or after.path_matches_handle is False:
        return "构建日志读取期间被替换或改写，请从 offset 0 重新读取"
    if after.size < covered_end:
        return (
            f"构建日志在本页读取期间被截断（已读至 {covered_end}，当前大小 {after.size}），"
            "请从 offset 0 重新读取"
        )
    if after.size < before.size:
        return (
            f"构建日志在本页读取期间收缩（原大小 {before.size}，当前大小 {after.size}），"
            "请从 offset 0 重新读取"
        )
    if after.path_size > after.size:
        # The handle still reads the old inode while the authorized path now
        # names a longer file, so the path was replaced under this read.
        return "构建日志在本页读取期间被替换，请从 offset 0 重新读取"
    replaced = ("inode", "device") + (("mtime_ns", "ctime_ns") if closed else ())
    for field in replaced:
        first, second = getattr(before, field), getattr(after, field)
        if first and second and first != second:
            return "构建日志在本页读取期间被替换或改写，请从 offset 0 重新读取"
    return ""


@contextmanager
def digest_spool(source: Any) -> Iterator[tuple[str, Any, int]]:
    """Hash a log while spooling the exact same bytes, then rewind the spool."""
    digest = hashlib.sha256()
    with tempfile.SpooledTemporaryFile(max_size=LOG_DIGEST_SPOOL_BYTES) as spool:
        size = 0
        for chunk in iter(lambda: source.read(LOG_DIGEST_CHUNK_BYTES), b""):
            spool.write(chunk)
            digest.update(chunk)
            size += len(chunk)
        spool.seek(0)
        yield digest.hexdigest(), spool, size


def apply_page_completeness(page: dict[str, Any], *, complete: bool) -> dict[str, Any]:
    """State whether these bytes are the whole, final log."""
    coverage = page["coverage"]
    coverage["source_complete"] = complete
    coverage["response_complete"] = (
        complete and coverage["start"] == 0 and coverage["end"] == coverage["total"]
    )
    coverage["next_offset"] = (
        None if coverage["end"] >= coverage["total"] and complete else coverage["end"]
    )
    return page


def listed_artifact(artifacts: Any, path: str) -> dict[str, Any] | None:
    """Return the job's own record for one artifact path, or ``None``."""
    for item in artifacts or []:
        if isinstance(item, dict) and str(item.get("path") or "") == path:
            return dict(item)
    return None


def recorded_artifact_size(record: dict[str, Any]) -> int | None:
    """Size the completed job registered for an artifact, when it registered one."""
    size = record.get("size")
    if isinstance(size, int) and not isinstance(size, bool) and size >= 0:
        return size
    return None


def public_server(server: dict[str, Any]) -> dict[str, Any]:
    public = dict(server)
    public.pop("gerrit_fetch_base", None)
    public.pop("gerrit_project_bindings", None)
    if isinstance(public.get("auth"), dict):
        public["auth"] = {"type": public["auth"].get("type", "")}
    return public


def public_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    """Publish the manifest pin without its internal host/path binding."""
    from features.sdk import public_workspace_binding

    published = dict(manifest or {})
    binding = published.get("workspace_binding")
    if isinstance(binding, dict) and "recorded" in binding:
        # Already the public shape (an inner caller decorated first): keep
        # it instead of degrading it a second time.
        return published
    published["workspace_binding"] = public_workspace_binding(binding)
    return published


def decorate_job(job: dict[str, Any]) -> dict[str, Any]:
    """Job row as returned to callers: parsed fields, public manifest."""
    decorated = dict(job)
    try:
        decorated["parameters"] = json.loads(job.get("parameters_json") or "{}")
    except json.JSONDecodeError:
        decorated["parameters"] = {}
    try:
        decorated["artifacts"] = json.loads(job.get("artifact_json") or "[]")
    except json.JSONDecodeError:
        decorated["artifacts"] = []
    for field, default in (("manifest", "{}"), ("log_seal", "{}"),
                           ("log_archive", "{}"), ("evidence_seal", "{}")):
        try:
            value = json.loads(job.get(f"{field}_json") or default)
        except json.JSONDecodeError:
            value = {}
        decorated[field] = value if isinstance(value, dict) else {}
    if decorated["manifest"]:
        decorated["manifest"] = public_manifest(decorated["manifest"])
    raw_patch_receipt = decorated.pop("patch_receipt_json", "")
    if raw_patch_receipt:
        receipt = json.loads(raw_patch_receipt)
        receipts = receipt if isinstance(receipt, list) else [receipt]
        decorated["manifest"]["applied_gerrit_patches"] = receipts
        if len(receipts) == 1:
            decorated["manifest"]["applied_gerrit_patch"] = receipts[0]
    decorated.pop("manifest_json", None)
    decorated.pop("log_archive_json", None)
    decorated.pop("remote_log_binding_json", None)
    archive = decorated["log_archive"] if "log_archive_json" in job else job.get("log_archive", {})
    decorated["log_archive"] = {
        "state": archive.get("state", "pending" if job.get("remote_log_path") else "none"),
        **({"sha256": archive["files"]["log"]["sha256"], "size": archive["files"]["log"]["size"]}
           if archive.get("files", {}).get("log") else
           {key: archive[key] for key in ("sha256", "size") if key in archive}),
    }
    return decorated
