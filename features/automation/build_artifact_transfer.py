"""Transactional SSH/HTTP firmware artifact staging for ATS.

This module owns source selection, bounded streaming and atomic publication.
It never owns device locks, flash execution, AOA or the durable ATS state
machine. Callers stage once; the Worker independently checks SHA256 when the
same artifact is dispatched through its approved command.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from features.automation.artifacts import open_jenkins_artifact, validate_jenkins_artifact_url
from foundation.private_config import atomic_binary_output
from foundation.runtime_env import env_get


def _run_jenkins_plan(run: dict[str, Any]) -> dict[str, Any]:
    plan = json.loads(run.get("test_plan_json") or "{}")
    jenkins = plan.get("jenkins") if isinstance(plan.get("jenkins"), dict) else {}
    return jenkins

def _artifact_stage_target(run_id: str, filename: str) -> Path:
    """Return the Controller-local destination for a staged firmware artifact."""
    from foundation.config import settings

    safe_run_id = re.sub(r"[^A-Za-z0-9._-]", "_", run_id or "ats")[:128]
    safe_filename = re.sub(
        r"[^A-Za-z0-9._+-]", "_", Path(filename or "firmware.img").name
    )[:255]
    if safe_run_id in {'.', '..'} or safe_filename in {'', '.', '..'}:
        raise ValueError('Invalid build artifact staging path')
    return settings.data_root / 'automation' / 'artifact-stage' / safe_run_id / safe_filename


def _artifact_limit_bytes() -> int:
    return max(
        1,
        int(env_get("GMS_AUTOMATION_ARTIFACT_MAX_BYTES", str(20 * 1024**3))),
    )


STAGE_PART_PREFIX = ".gms-stage-"
STAGE_TEMP_PREFIX = ".gms-"


def _stage_part_path(target: Path, job_id: str, artifact_path: str, size: int) -> Path:
    """Deterministic private partial for one authorized artifact version.

    Restarting the transfer reopens this exact path and continues at its byte
    length, so an interrupted multi-gigabyte staging does not start from zero.
    The identity includes the job, artifact record and size: a rebuilt image
    at the same path never resumes stale bytes.
    """
    identity = hashlib.sha256(
        f"{job_id}\0{artifact_path}\0{size}".encode()
    ).hexdigest()[:16]
    return target.parent / f"{STAGE_PART_PREFIX}{identity}.tmp"


def _report_staging_progress(
    on_progress: Callable[[dict[str, Any]], None] | None,
    *, downloaded: int, total: int, session_bytes: int, started: float,
) -> None:
    if on_progress is None:
        return
    elapsed = max(time.monotonic() - started, 1e-3)
    on_progress({
        "downloaded_bytes": downloaded,
        "total_bytes": total,
        "bytes_per_second": session_bytes / elapsed,
        "elapsed_seconds": elapsed,
    })


def sweep_stale_artifact_staging(
    *,
    active_run_ids: set[str] | None = None,
    max_age_seconds: int = 1800,
) -> dict[str, int]:
    """Remove abandoned private staging partials under ``artifact-stage``.

    Restarting the Controller leaves ``.gms-*.tmp`` partials behind. A
    resumable ``.gms-stage-*`` partial of an active run is preserved; legacy
    random partials and partials of inactive runs older than the age threshold
    are deleted. Published artifacts are never touched.
    """
    from foundation.config import settings

    root = settings.data_root / "automation" / "artifact-stage"
    if not root.is_dir():
        return {"removed_files": 0, "freed_bytes": 0}
    active = active_run_ids or set()
    cutoff = time.time() - max(60, int(max_age_seconds))
    removed = freed = 0
    for directory in root.iterdir():
        if not directory.is_dir():
            continue
        is_active = directory.name in active
        for path in directory.iterdir():
            name = path.name
            if not path.is_file() or not name.startswith(STAGE_TEMP_PREFIX):
                continue
            if not name.endswith(".tmp"):
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            resumable = name.startswith(STAGE_PART_PREFIX)
            if is_active and resumable:
                continue
            if stat.st_mtime >= cutoff:
                continue
            try:
                path.unlink()
            except OSError:
                continue
            removed += 1
            freed += int(stat.st_size)
        if not is_active and not any(directory.iterdir()):
            try:
                directory.rmdir()
            except OSError:
                pass
    return {"removed_files": removed, "freed_bytes": freed}


class _ArtifactStageRejectedError(Exception):
    """A validated staging rejection whose text is the whole envelope.

    Raised inside the staging contexts so an abort discards the private
    temporary file instead of publishing it, and so the caller sees the
    rejection itself rather than a transport-failure wrapper.
    """

def _jenkins_config_from_run(run: dict[str, Any], fallback: dict[str, Any]) -> dict[str, Any]:
    from foundation.outbound import same_http_origin

    jenkins = _run_jenkins_plan(run)
    config = dict(fallback or {})
    target_changed = 'base_url' in jenkins and (
        not same_http_origin(str(jenkins['base_url']), str(config.get('base_url') or ''))
        or urlparse(str(jenkins['base_url'])).path.rstrip('/')
        != urlparse(str(config.get('base_url') or '')).path.rstrip('/'))
    account_changed = 'username' in jenkins and jenkins['username'] != config.get('username')
    if target_changed or account_changed:
        for key in ('username', 'api_token', 'token'):
            config.pop(key, None)
    if 'api_token' in jenkins or 'token' in jenkins:
        config.pop('api_token', None)
        config.pop('token', None)
    for key in ("base_url", "username", "api_token", "token", "verify_ssl", "crumb"):
        if key in jenkins:
            config[key] = jenkins[key]
    return config

def _seek_source(source: Any, offset: int) -> bool:
    """Continue an authorized stream at ``offset`` or report it must restart."""
    seek = getattr(source, "seek", None)
    if not callable(seek):
        return False
    try:
        seek(offset)
        return True
    except Exception:
        return False


class BuildArtifactTransferMixin:
    """Only transfer/stage source artifacts; no device or job lifecycle."""

    def _stage_ssh_build_artifact(
        self,
        run: dict[str, Any],
        artifact_path: str,
        *,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Stream an approved SSH build artifact onto the Controller.

        The transfer writes a deterministic private partial and resumes from
        its current length after an interrupted Controller restart. The partial
        is published atomically only after ``open_build_artifact`` revalidated
        the job on exit, so a rejected or late-failing read never replaces an
        earlier staged file. Transport failures keep the partial for the next
        attempt; rejections and source conflicts discard it.
        """
        from features.build import BuildArtifactConflictError, open_build_artifact

        target = None
        part = None
        discard_part = False
        try:
            job_id = str(run.get("jenkins_build_number") or "")
            if not job_id:
                return {"success": False, "error": "SSH build job id is missing"}
            limit = _artifact_limit_bytes()
            target = _artifact_stage_target(
                str(run.get("id") or "ats"), Path(artifact_path).name
            )
            target.parent.mkdir(parents=True, exist_ok=True)
            with open_build_artifact(
                job_id,
                artifact_path,
                automation_run_id=str(run.get("id") or ""),
            ) as (source, size):
                if size <= 0:
                    raise _ArtifactStageRejectedError("SSH build artifact is empty")
                if size > limit:
                    raise _ArtifactStageRejectedError(
                        "SSH build artifact exceeds the ATS size limit"
                    )
                part = _stage_part_path(target, job_id, artifact_path, int(size))
                descriptor = os.open(part, os.O_RDWR | os.O_CREAT, 0o600)
                with os.fdopen(descriptor, "r+b") as output:
                    existing = os.fstat(output.fileno()).st_size
                    if existing > size:
                        os.ftruncate(output.fileno(), 0)
                        existing = 0
                    if existing and not _seek_source(source, existing):
                        os.ftruncate(output.fileno(), 0)
                        existing = 0
                    digest = hashlib.sha256()
                    if existing:
                        output.seek(0)
                        remaining = existing
                        while remaining > 0:
                            prefix = output.read(min(4 * 1024 * 1024, remaining))
                            if not prefix:
                                break
                            digest.update(prefix)
                            remaining -= len(prefix)
                    output.seek(existing)
                    started = time.monotonic()
                    written = 0
                    _report_staging_progress(
                        on_progress, downloaded=existing, total=int(size),
                        session_bytes=0, started=started,
                    )
                    while chunk := source.read(4 * 1024 * 1024):
                        written += len(chunk)
                        if existing + written > int(size) or existing + written > limit:
                            raise ValueError(
                                "SSH build artifact size changed during transfer: "
                                f"expected {size}, got {existing + written}"
                            )
                        digest.update(chunk)
                        output.write(chunk)
                        _report_staging_progress(
                            on_progress, downloaded=existing + written,
                            total=int(size), session_bytes=written, started=started,
                        )
                    if existing + written != int(size):
                        raise ValueError(
                            "SSH build artifact size changed during transfer: "
                            f"expected {size}, got {existing + written}"
                        )
                    output.flush()
                    os.fsync(output.fileno())
            # open_build_artifact revalidated the job when the block exited;
            # only now may the complete partial replace the published target.
            os.replace(part, target)
            part = None
            return {
                "success": True,
                "firmware_path": str(target),
                "cleanup_path": str(target),
                "size_bytes": int(size),
                "sha256": digest.hexdigest(),
            }
        except _ArtifactStageRejectedError as exc:
            discard_part = True
            return {"success": False, "error": str(exc)}
        except BuildArtifactConflictError as exc:
            discard_part = True
            return {"success": False, "error": f"Failed to stage build artifact on Controller: {exc}"}
        except ValueError as exc:
            discard_part = True
            return {"success": False, "error": f"Failed to stage build artifact on Controller: {exc}"}
        except Exception as exc:
            return {"success": False, "error": f"Failed to stage build artifact on Controller: {exc}"}
        finally:
            if part is not None and discard_part:
                try:
                    part.unlink(missing_ok=True)
                except OSError:
                    pass

    def _stage_http_artifact(
        self,
        run: dict[str, Any],
        artifact_url: str,
        *,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Stream a Jenkins artifact to the Controller without buffering it."""
        response = None
        try:
            jenkins = _jenkins_config_from_run(run, self.jenkins_config)
            configured_url = str(jenkins.get("base_url") or "").strip()
            requested = validate_jenkins_artifact_url(artifact_url, configured_url)
            auth = None
            if jenkins.get("username") and (jenkins.get("api_token") or jenkins.get("token")):
                auth = (jenkins["username"], jenkins.get("api_token") or jenkins.get("token"))
            response = open_jenkins_artifact(
                artifact_url,
                configured_url=configured_url,
                auth=auth,
                verify=bool(jenkins.get("verify_ssl", True)),
            )
            response.raise_for_status()
            declared_size = int(response.headers.get("Content-Length") or 0)
            limit = _artifact_limit_bytes()
            if declared_size > limit:
                return {"success": False, "error": "HTTP artifact exceeds the ATS size limit"}
            filename = Path(requested.path.rstrip("/")).name or "update.img"
            target = _artifact_stage_target(str(run.get("id") or "ats"), filename)
            digest = hashlib.sha256()
            total = 0
            started = time.monotonic()
            with atomic_binary_output(target) as output:
                for chunk in response.iter_content(chunk_size=4 * 1024 * 1024):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > limit:
                        raise ValueError("HTTP artifact exceeds the ATS size limit")
                    digest.update(chunk)
                    output.write(chunk)
                    if declared_size:
                        _report_staging_progress(
                            on_progress, downloaded=total, total=declared_size,
                            session_bytes=total, started=started,
                        )
                if not total:
                    raise ValueError('HTTP artifact is empty')
                if declared_size and total != declared_size:
                    raise ValueError(f'HTTP artifact is incomplete: expected {declared_size}, got {total}')
            return {
                "success": True,
                "firmware_path": str(target),
                "cleanup_path": str(target),
                "size_bytes": total,
                "sha256": digest.hexdigest(),
            }
        except Exception as exc:
            return {"success": False, "error": f"Failed to stage HTTP artifact on Controller: {exc}"}
        finally:
            if response is not None:
                response.close()
