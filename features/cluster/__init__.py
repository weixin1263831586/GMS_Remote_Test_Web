"""Multi-host test cluster controller."""

from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import ValidationError
from starlette.requests import Request

from foundation.ports import cluster as cluster_port
from foundation.web.error_model import ApiError, format_validation_errors

from .admission import worker_admission_state
from .api import configure_cluster, device_action, page_router, router
from .api import service as get_cluster_service
from .config import ClusterConfig
from .deployment.api import deploy_adb_proxy_source
from .device_operations.aoa_playback import control_aoa_playback
from .devices_api import list_devices
from .firmware_recovery import (
    freeze_firmware_recovery,
    prepare_local_firmware_recovery,
    release_local_firmware_recovery,
    run_local_firmware_recovery,
    validate_local_firmware_recovery,
)
from .jobs.api import cancel_job
from .jobs.execution_spec import build_argv_from_spec
from .jobs.requests import request_fingerprint
from .local_bridge import start_local_bridge, stop_local_bridge
from .models import ClusterDeviceAction, FirmwareRecoveryPreflight
from .report_index import index_cluster_report
from .service import ClusterService
from .transfers.staging import preflight_worker_firmware, stage_worker_firmware
from .worker_auth import authenticate_worker, worker_tokens


async def run_worker_command(
    worker_id: str, command_type: str, payload: dict[str, Any], timeout: float = 10,
    *, actor_id: str = "",
) -> dict[str, Any]:
    """Execute through the configured Cluster command boundary."""
    from .api import _run_worker_command

    if not actor_id:
        return await _run_worker_command(worker_id, command_type, payload, timeout=timeout)
    return await _run_worker_command(
        worker_id, command_type, payload, timeout=timeout, actor_id=actor_id
    )


def require_cluster_enabled(remote: bool = False) -> None:
    """Apply the Controller's runtime cluster-mode gate."""
    from .api import _require_cluster_enabled

    _require_cluster_enabled(remote)


def require_worker_session(worker_id: str, session_id: str = '', generation: int = 0) -> None:
    """Validate a Worker session through the command API boundary."""
    from .commands_api import _require_worker_session

    _require_worker_session(worker_id, session_id, generation)


def get_worker_snapshot(worker_id: str) -> dict[str, Any] | None:
    """Return a read-only summary dict of one registered Worker."""
    if not worker_id:
        return None
    worker = get_cluster_service().repository.get_worker(worker_id)
    if not worker:
        return None
    return {
        "id": worker.get("id"),
        "status": worker.get("status"),
        "disk_free_gb": worker.get("disk_free_gb"),
        "disk_percent": worker.get("disk_percent"),
        "running_jobs": worker.get("running_jobs"),
    }


async def run_host_preflight(
    worker_id: str,
    payload: dict[str, Any],
    *,
    actor_id: str = "",
    timeout: float = 12,
) -> dict[str, Any]:
    """Execute read-only host/suite/device preflight probe on any local or remote Worker."""
    return await run_worker_command(
        worker_id, "host_preflight", payload, timeout=timeout, actor_id=actor_id
    )


def read_job_live_progress(
    job_id: str,
    *,
    owner_id: str = "",
    is_admin: bool = False,
    limit: int = 40,
) -> dict[str, Any]:
    """Return redacted recent live log lines for an owner-accessible Cluster job."""
    if not job_id:
        return {"total_lines": 0, "recent_lines": []}
    repo = get_cluster_service().repository
    job = repo.get_job(job_id)
    if not job:
        return {"total_lines": 0, "recent_lines": []}
    job_owner = str(job.get("owner_id") or "")
    if not is_admin and (not owner_id or job_owner != owner_id):
        return {"total_lines": 0, "recent_lines": []}
    from foundation.security.redaction import redact_sensitive_text

    total, rows = repo.test_log_snapshot(job_id, limit=max(1, min(int(limit), 100)), tail=True)
    lines = [
        redact_sensitive_text(str(item.get("message") or "").strip())[:280]
        for item in rows
        if str(item.get("message") or "").strip()
    ]
    return {"total_lines": total, "recent_lines": lines}


def read_job_log_tail(
    job_id: str,
    filename: str = "stdout.log",
    *,
    owner_id: str = "",
    is_admin: bool = False,
    max_bytes: int = 8192,
) -> str:
    """Read a bounded, redacted tail of one owner-accessible Cluster job log."""
    if filename not in {"stdout.log", "stderr.log"} or not job_id:
        return ""
    repo = get_cluster_service().repository
    job = repo.get_job(job_id)
    if not job:
        return ""
    job_owner = str(job.get("owner_id") or "")
    if not is_admin and (not owner_id or job_owner != owner_id):
        return ""
    artifacts = [
        item for item in repo.list_artifacts(job_id)
        if item.get("filename") == filename and item.get("relative_path")
    ]
    if not artifacts:
        return ""
    from foundation.security.redaction import redact_sensitive_text
    from foundation.storage.file_safety import open_regular_file

    from .artifacts_api import _artifact_root

    root = _artifact_root().resolve()
    artifact = artifacts[-1]
    path = (root / str(artifact["relative_path"])).resolve()
    if not path.is_relative_to(root):
        return ""
    bounded = max(256, min(int(max_bytes), 32768))
    try:
        with open_regular_file(path) as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - bounded))
            raw = handle.read(bounded)
    except OSError:
        return ""
    return redact_sensitive_text(raw.decode("utf-8", errors="replace"))


def _port_aoa_playback_control(
    control_id: str, worker_id: str, owner_id: str, actor_id: str, action: str,
) -> Awaitable[dict[str, Any]]:
    return control_aoa_playback(control_id, worker_id, owner_id, actor_id, action)


def _port_cluster_service() -> ClusterService:
    return get_cluster_service()


def _port_cancel_job(job_id: str, request: Request) -> dict[str, Any]:
    return cancel_job(job_id, request)


def _port_worker_tokens() -> dict[str, str]:
    # Resolve the package-level name so tests patching
    # features.cluster.worker_tokens are honored.
    return worker_tokens()


def _port_authenticate_worker(worker_id: str, authorization: str | None) -> None:
    authenticate_worker(worker_id, authorization)


async def _port_device_action_request(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    try:
        body = ClusterDeviceAction(**payload)
    except ValidationError as exc:
        raise ApiError.invalid_semantics(format_validation_errors(exc.errors())) from exc
    return await device_action(body, request)


def _port_prepare_local_firmware_recovery(
    request: Request, client_id: str, devices: list[str], profile_id: str, boot_wait_seconds: int | str = 60,
    *, source_id: str,
) -> cluster_port.PreparedFirmwareRecovery | None:
    return prepare_local_firmware_recovery(request, client_id, devices, profile_id, boot_wait_seconds=boot_wait_seconds, source_id=source_id)


def _port_run_local_firmware_recovery(
    prepared: cluster_port.PreparedFirmwareRecovery, on_event: Callable[[dict[str, Any]], None] | None = None,
) -> Awaitable[cluster_port.FirmwareRecoveryResult]:
    return run_local_firmware_recovery(prepared, on_event=on_event)


def _port_validate_local_firmware_recovery(prepared: cluster_port.PreparedFirmwareRecovery | None) -> None:
    validate_local_firmware_recovery(prepared)


def _port_release_local_firmware_recovery(prepared: cluster_port.PreparedFirmwareRecovery | None) -> None:
    release_local_firmware_recovery(prepared)


# Register this feature with the foundation access port so consumers that
# must not import cluster (devices / reports / system / test_execution /
# users) share one seam. The wrappers resolve names per call, honoring test
# patches and service reconfiguration.
def register_cluster_port() -> None:
    """Wire this feature's capabilities into ``foundation.ports.cluster``.

    Called by the composition root (``bootstrap.dependencies``) at startup;
    importing this package alone does not wire the port, so single-module
    consumers keep their documented single-host fallback.
    """
    cluster_port.configure_cluster_access(
        device_action_request=_port_device_action_request,
        aoa_playback_control=_port_aoa_playback_control,
        prepare_local_firmware_recovery=_port_prepare_local_firmware_recovery,
        run_local_firmware_recovery=_port_run_local_firmware_recovery,
        validate_local_firmware_recovery=_port_validate_local_firmware_recovery,
        release_local_firmware_recovery=_port_release_local_firmware_recovery,
        service_provider=_port_cluster_service,
        cancel_job=_port_cancel_job,
        worker_tokens=_port_worker_tokens,
        run_worker_command=run_worker_command,
        require_worker_session=require_worker_session,
        require_cluster_enabled=require_cluster_enabled,
        authenticate_worker=_port_authenticate_worker,
    )


__all__ = [
    "ClusterConfig",
    "ClusterDeviceAction",
    "ClusterService",
    "FirmwareRecoveryPreflight",
    "authenticate_worker",
    "build_argv_from_spec",
    "cancel_job",
    "configure_cluster",
    "control_aoa_playback",
    "deploy_adb_proxy_source",
    "device_action",
    "freeze_firmware_recovery",
    "get_cluster_service",
    "index_cluster_report",
    "list_devices",
    "page_router",
    "preflight_worker_firmware",
    "prepare_local_firmware_recovery",
    "register_cluster_port",
    "release_local_firmware_recovery",
    "request_fingerprint",
    "require_cluster_enabled",
    "require_worker_session",
    "router",
    "run_local_firmware_recovery",
    "run_worker_command",
    "stage_worker_firmware",
    "start_local_bridge",
    "stop_local_bridge",
    "validate_local_firmware_recovery",
    "worker_admission_state",
    "worker_tokens",
]
