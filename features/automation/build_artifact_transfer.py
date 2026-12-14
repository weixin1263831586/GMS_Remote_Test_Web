"""Transactional SSH/HTTP firmware artifact staging for ATS.

This module owns source selection, bounded streaming and atomic publication.
It never owns device locks, flash execution, AOA or the durable ATS state
machine. Callers stage once; the Worker independently checks SHA256 when the
same artifact is dispatched through its approved command.
"""

from __future__ import annotations

import json
import re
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

class BuildArtifactTransferMixin:
    """Only transfer/stage source artifacts; no device or job lifecycle."""

    def _stage_ssh_build_artifact(self, run: dict[str, Any], artifact_path: str) -> dict[str, Any]:
        """Stream an approved SSH build artifact onto the Controller.

        ``atomic_binary_output`` is the outermost context, so the staged file
        is published only after ``open_build_artifact`` revalidated on exit the
        job that authorized the read. A rejected or late-failing read therefore
        publishes nothing and an earlier staged file keeps its bytes; the size
        guards raise for the same reason, because returning beside an entered
        atomic output would publish the empty temporary file.
        """
        from features.build import open_build_artifact

        try:
            job_id = str(run.get("jenkins_build_number") or "")
            if not job_id:
                return {"success": False, "error": "SSH build job id is missing"}
            limit = _artifact_limit_bytes()
            target = _artifact_stage_target(
                str(run.get("id") or "ats"), Path(artifact_path).name
            )
            transferred = 0  # bytes actually read, not the job's record
            # The atomic output is entered first and therefore exits last: the
            # rebuild context inside it validates the job on exit, and only then
            # is the staged file published.
            with atomic_binary_output(target) as output, open_build_artifact(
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
                while chunk := source.read(4 * 1024 * 1024):
                    transferred += len(chunk)
                    if transferred > limit:
                        raise _ArtifactStageRejectedError(
                            "SSH build artifact exceeds the ATS size limit"
                        )
                    output.write(chunk)
                if transferred != size:
                    raise ValueError(
                        "SSH build artifact size changed during transfer: "
                        f"expected {size}, got {transferred}"
                    )
            return {
                "success": True,
                "firmware_path": str(target),
                "cleanup_path": str(target),
                "size_bytes": transferred,
            }
        except _ArtifactStageRejectedError as exc:
            return {"success": False, "error": str(exc)}
        except Exception as exc:
            return {"success": False, "error": f"Failed to stage build artifact on Controller: {exc}"}

    def _stage_http_artifact(self, run: dict[str, Any], artifact_url: str) -> dict[str, Any]:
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
            total = 0
            with atomic_binary_output(target) as output:
                for chunk in response.iter_content(chunk_size=4 * 1024 * 1024):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > limit:
                        raise ValueError("HTTP artifact exceeds the ATS size limit")
                    output.write(chunk)
                if not total:
                    raise ValueError('HTTP artifact is empty')
                if declared_size and total != declared_size:
                    raise ValueError(f'HTTP artifact is incomplete: expected {declared_size}, got {total}')
            return {
                "success": True,
                "firmware_path": str(target),
                "cleanup_path": str(target),
                "size_bytes": total,
            }
        except Exception as exc:
            return {"success": False, "error": f"Failed to stage HTTP artifact on Controller: {exc}"}
        finally:
            if response is not None:
                response.close()
