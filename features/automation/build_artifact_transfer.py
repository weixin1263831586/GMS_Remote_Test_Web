"""Transactional SSH/HTTP firmware artifact staging for ATS.

This module owns source selection, bounded streaming and atomic publication.
It never owns device locks, flash execution, AOA or the durable ATS state
machine. Callers stage once; the Worker independently checks SHA256 when the
same artifact is dispatched through its approved command.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from features.automation.artifacts import open_jenkins_artifact, validate_jenkins_artifact_url
from foundation.config.runtime_env import env_get
from foundation.ssh_runtime.connection import stream_sftp_range
from foundation.storage.files import EvidenceFileChangedError
from foundation.transfer import (
    RangeCallableSource,
    publish_staged_file,
    remove_stage_artifacts,
    stage_resumable_binary,
    sweep_stale_stage_partials,
)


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


def sweep_stale_artifact_staging(
    *,
    active_run_ids: set[str] | None = None,
    max_age_seconds: int = 1800,
) -> dict[str, int]:
    """Remove abandoned private staging partials under ``artifact-stage``."""
    from foundation.config import settings

    return sweep_stale_stage_partials(
        settings.data_root / "automation" / "artifact-stage",
        active_run_ids=active_run_ids,
        part_prefix=STAGE_PART_PREFIX,
        temp_prefix=STAGE_TEMP_PREFIX,
        max_age_seconds=max(60, int(max_age_seconds)),
    )


class _ArtifactStageRejectedError(Exception):
    """A validated staging rejection whose text is the whole envelope.

    Raised inside the staging contexts so an abort discards the private
    temporary file instead of publishing it, and so the caller sees the
    rejection itself rather than a transport-failure wrapper.
    """

def _jenkins_config_from_run(run: dict[str, Any], fallback: dict[str, Any]) -> dict[str, Any]:
    from foundation.net.outbound import same_http_origin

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


class BuildArtifactTransferMixin:
    """Only transfer/stage source artifacts; no device or job lifecycle."""

    def _stage_ssh_build_artifact(
        self,
        run: dict[str, Any],
        artifact_path: str,
        *,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Stream an approved SSH build artifact onto the Controller via foundation."""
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
            try:
                result_state = json.loads(run.get("result_json") or "{}")
            except (TypeError, ValueError):
                result_state = {}
            resume_origin = result_state.get("resume_origin") if isinstance(result_state, dict) else None
            artifact_run_id = str(
                (resume_origin.get("build_run_id") if isinstance(resume_origin, dict) else "")
                or run.get("id")
                or ""
            )
            with open_build_artifact(
                job_id,
                artifact_path,
                automation_run_id=artifact_run_id,
            ) as (source, size):
                if size <= 0:
                    raise _ArtifactStageRejectedError("SSH build artifact is empty")
                if size > limit:
                    raise _ArtifactStageRejectedError(
                        "SSH build artifact exceeds the ATS size limit"
                    )
                part = _stage_part_path(target, job_id, artifact_path, int(size))
                # Route through foundation's unified high-speed SSH stream engine
                # (native OpenSSH ~95-105 MB/s for key auth, 64-way pipelined SFTP
                # readv fallback for password auth) while keeping byte-offset resume.
                range_source = RangeCallableSource(
                    lambda offset, length: stream_sftp_range(source, offset, length),
                    size=int(size),
                    allow_parallel=False,
                )
                staged = stage_resumable_binary(
                    range_source,
                    target_path=target,
                    part_path=part,
                    size=int(size),
                    max_bytes=limit,
                    source_identity=f"{job_id}\0{artifact_path}\0{int(size)}",
                    on_progress=on_progress,
                    compute_sha256=True,
                    auto_publish=False,
                    keep_partial_on_error=True,
                )
            # open_build_artifact revalidated the job when the block exited;
            # only now may the complete partial replace the published target.
            publish_staged_file(staged.part_path, target)
            part = None
            return {
                "success": True,
                "firmware_path": str(target),
                "cleanup_path": str(target),
                "size_bytes": staged.size_bytes,
                "sha256": staged.sha256,
            }
        except _ArtifactStageRejectedError as exc:
            discard_part = True
            return {"success": False, "error": str(exc)}
        except (BuildArtifactConflictError, EvidenceFileChangedError, ValueError) as exc:
            discard_part = True
            return {"success": False, "error": f"Failed to stage build artifact on Controller: {exc}"}
        except Exception as exc:
            return {"success": False, "error": f"Failed to stage build artifact on Controller: {exc}"}
        finally:
            if part is not None and discard_part:
                remove_stage_artifacts(part)

    def _stage_http_artifact(
        self,
        run: dict[str, Any],
        artifact_url: str,
        *,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Stream a Jenkins artifact to the Controller via foundation."""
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
            part = target.parent / f"{STAGE_TEMP_PREFIX}http-{uuid.uuid4().hex}.part"
            staged = stage_resumable_binary(
                RangeCallableSource(
                    lambda _off, _len: response.iter_content(chunk_size=1024 * 1024),
                    size=declared_size if declared_size > 0 else None,
                    allow_parallel=False,
                ),
                target_path=target,
                part_path=part,
                size=declared_size if declared_size > 0 else None,
                max_bytes=limit,
                on_progress=on_progress,
                compute_sha256=True,
                auto_publish=True,
                keep_partial_on_error=False,
            )
            return {
                "success": True,
                "firmware_path": str(staged.target_path),
                "cleanup_path": str(staged.target_path),
                "size_bytes": staged.size_bytes,
                "sha256": staged.sha256,
            }
        except Exception as exc:
            return {"success": False, "error": f"Failed to stage HTTP artifact on Controller: {exc}"}
        finally:
            if response is not None:
                response.close()
