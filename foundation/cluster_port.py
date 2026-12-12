"""Access port for the cluster service.

Features that need cluster capabilities (durable jobs, worker inventory)
reach them through this port instead of importing ``features.cluster``.
The composition root registers a late-bound provider; when nothing is
registered the accessors raise ``RuntimeError`` so callers fall back to
single-host behavior.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from enum import Enum
from pathlib import Path
from typing import Any, Protocol, TypedDict

from starlette.requests import Request

from foundation.device_claims import DeviceClaimRegistry


# Default lifetime of a device reservation: a run that stops renewing for six
# hours returns its devices to the pool.
RESERVATION_TTL_SECONDS = 6 * 60 * 60


class ClusterConfigContract(Protocol):
    @property
    def local_worker_id(self) -> str: ...

    @property
    def remote_dispatch_enabled(self) -> bool: ...


class WorkerInventoryContract(Protocol):
    """Worker inventory capabilities published to other features."""

    def record(self, worker_id: str) -> dict[str, Any] | None: ...
    def devices(self, worker_id: str = '') -> list[dict[str, Any]]: ...
    def suites(self, worker_id: str = '') -> list[dict[str, Any]]: ...
    def resolve(self, worker_id: str, value: str) -> dict[str, Any] | None: ...
    def remember(self, worker_id: str, serial: str) -> None: ...
    def apply_snapshot(
        self, worker_id: str, devices: list[dict[str, Any]],
        *, expected_generation: int | None = None,
    ) -> bool: ...


class DurableJobsContract(Protocol):
    """Durable job and dispatched-command capabilities published to other features."""

    def record(self, job_id: str) -> dict[str, Any] | None: ...
    def listing(
        self, *, limit: int = 100, owner_id: str = '', include_active: bool = False,
    ) -> list[dict[str, Any]]: ...
    def active(self, owner_id: str) -> list[dict[str, Any]]: ...
    def events(
        self, job_id: str, *, after: int = -1, limit: int = 500,
    ) -> list[dict[str, Any]]: ...
    def timeline(self, job_id: str, *, limit: int = 500) -> list[dict[str, Any]]: ...
    def progress(self, job_id: str, attempt_id: str) -> list[dict[str, Any]]: ...
    def last_output_at(self, job_id: str, attempt_id: str) -> str: ...
    def log_window(
        self, job_id: str, *, offset: int = 0, limit: int = 1000, tail: bool = False,
    ) -> tuple[int, list[dict[str, Any]]]: ...
    def command(self, command_id: str) -> dict[str, Any] | None: ...
    def correlated_command(
        self, worker_id: str, command_type: str, key: str, value: str,
    ) -> dict[str, Any] | None: ...


class DeviceResourcesContract(Protocol):
    """Device reservation and claim capabilities published to other features."""

    def reservation(
        self, *, reservation_id: str = '', source_id: str = '',
    ) -> dict[str, Any] | None: ...
    def reserve(
        self, worker_id: str, devices: list[str], *, owner_id: str, source_id: str,
        ttl_seconds: int, username: str = '',
    ) -> dict[str, Any]: ...
    def renew(self, reservation_id: str) -> bool: ...
    def release(
        self, reservation_id: str, status: str = 'released', *,
        expected_source_id: str = '',
    ) -> bool: ...
    def acquire(
        self, worker_id: str, device_keys: list[str], *, owner_id: str,
        source_type: str, source_id: str, ttl_seconds: int, username: str = '',
    ) -> list[dict[str, Any]]: ...
    def fencing_tokens(
        self, records: list[dict[str, Any]], attempt_id: str, *,
        device_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]: ...
    def release_local_aoa(
        self, device_key: str, local_worker_id: str,
    ) -> tuple[bool, str]: ...


class ClusterServiceContract(Protocol):
    """Capabilities a business feature may consume from the cluster service.

    The cluster repository is intentionally absent: features call the module
    functions in this port, which delegate to the purpose-scoped components
    below. The components are implemented by
    ``features.cluster.capabilities``; a contract member without an
    implementation fails ``features/cluster/tests/test_service_capabilities.py``.
    """

    @property
    def config(self) -> ClusterConfigContract: ...

    @property
    def data_root(self) -> Path: ...

    @property
    def claims(self) -> DeviceClaimRegistry: ...

    @property
    def effective_enabled(self) -> bool: ...

    @property
    def offline_seconds(self) -> int: ...

    @property
    def workers(self) -> WorkerInventoryContract: ...

    @property
    def jobs(self) -> DurableJobsContract: ...

    @property
    def devices(self) -> DeviceResourcesContract: ...

    def list_workers(self) -> list[dict[str, Any]]: ...
    def has_command_agent(self, worker_id: str) -> bool: ...

    async def fetch_suite_exports(
        self, worker_id: str, suite_path: str, paths: list[str], *,
        owner_id: str, actor_id: str, timeout_seconds: float, report_id: str = '',
        directory: bool = True,
    ) -> dict[str, Path]: ...



class FrozenFirmwareRecovery(TypedDict):
    profile_id: str
    profile_name: str
    profile_revision: str
    commands: list[str]
    commands_sha256: str
    metadata: dict[str, Any]
    wait_adb_seconds: int
    boot_wait_seconds: int
    usb_port_path: str
    target_context: dict[str, Any]
    firmware_compatibility: dict[str, Any] | None
    mapping_options: dict[str, Any]
    touch_mapping: dict[str, Any] | None


class PreparedFirmwareRecovery(TypedDict):
    worker_id: str
    device_id: str
    snapshot: FrozenFirmwareRecovery
    owner_id: str
    actor_id: str
    claim_source_id: str
    extra_claim_source_id: str
    lease_tokens: list[dict[str, Any]]
    operation_id: str


class _FirmwareRecoveryOutcome(TypedDict):
    success: bool
    error: str
    replay_completed: bool
    reconcile_required: bool


class FirmwareRecoveryResult(_FirmwareRecoveryOutcome, total=False):
    command_id: str
    result: dict[str, Any]


ClusterServiceProvider = Callable[[], ClusterServiceContract]
WorkerTokens = Callable[[], dict[str, str]]
CancelJob = Callable[[str, Request], dict[str, Any]]
AuthenticateWorker = Callable[[str, str | None], None]
DeviceActionRequest = Callable[[Request, dict[str, Any]], Awaitable[dict[str, Any]]]
AoaPlaybackControl = Callable[[str, str, str, str], Awaitable[dict[str, Any]]]
FirmwareRecoveryCheck = Callable[[PreparedFirmwareRecovery | None], None]


class RunWorkerCommand(Protocol):
    def __call__(
        self, worker_id: str, command_type: str, payload: dict[str, Any], timeout: float = 10,
        *, actor_id: str = "",
    ) -> Awaitable[dict[str, Any]]: ...


class RequireWorkerSession(Protocol):
    def __call__(self, worker_id: str, session_id: str = "", generation: int = 0) -> None: ...


class RequireClusterEnabled(Protocol):
    def __call__(self, remote: bool = False) -> None: ...


class PrepareFirmwareRecovery(Protocol):
    def __call__(
        self, request: Request, client_id: str, devices: list[str],
        profile_id: str, boot_wait_seconds: int | str = 60,
    ) -> PreparedFirmwareRecovery | None: ...


class RunFirmwareRecovery(Protocol):
    def __call__(
        self, prepared: PreparedFirmwareRecovery, on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> Awaitable[FirmwareRecoveryResult]: ...

# Single source of truth for the Controller host's Worker ID. The literal
# must appear only here (the default), in fixtures/examples/tests/docs, and
# as a last-resort fallback in client scripts — never in business logic
# comparisons. ``features.cluster.config`` derives its default from it.
DEFAULT_LOCAL_WORKER_ID = "ats-worker-controller"

# Default for ``configure_cluster_access`` arguments: omitted means "keep the
# current registration", while an explicit ``None`` clears it.
class _RegistrationUnset(Enum):
    TOKEN = 0


_UNSET = _RegistrationUnset.TOKEN

_cluster_service_provider: ClusterServiceProvider | None = None
_cancel_job: CancelJob | None = None
_worker_tokens: WorkerTokens | None = None
_run_worker_command: RunWorkerCommand | None = None
_require_worker_session: RequireWorkerSession | None = None
_require_cluster_enabled: RequireClusterEnabled | None = None
_authenticate_worker: AuthenticateWorker | None = None
_device_action_request: DeviceActionRequest | None = None
_aoa_playback_control: AoaPlaybackControl | None = None
_prepare_local_firmware_recovery: PrepareFirmwareRecovery | None = None
_run_local_firmware_recovery: RunFirmwareRecovery | None = None
_validate_local_firmware_recovery: FirmwareRecoveryCheck | None = None
_release_local_firmware_recovery: FirmwareRecoveryCheck | None = None


def configure_cluster_access(
    *,
    service_provider: ClusterServiceProvider | _RegistrationUnset | None = _UNSET,
    cancel_job: CancelJob | _RegistrationUnset | None = _UNSET,
    worker_tokens: WorkerTokens | _RegistrationUnset | None = _UNSET,
    run_worker_command: RunWorkerCommand | _RegistrationUnset | None = _UNSET,
    require_worker_session: RequireWorkerSession | _RegistrationUnset | None = _UNSET,
    require_cluster_enabled: RequireClusterEnabled | _RegistrationUnset | None = _UNSET,
    authenticate_worker: AuthenticateWorker | _RegistrationUnset | None = _UNSET,
    device_action_request: DeviceActionRequest | _RegistrationUnset | None = _UNSET,
    aoa_playback_control: AoaPlaybackControl | _RegistrationUnset | None = _UNSET,
    prepare_local_firmware_recovery: PrepareFirmwareRecovery | _RegistrationUnset | None = _UNSET,
    run_local_firmware_recovery: RunFirmwareRecovery | _RegistrationUnset | None = _UNSET,
    validate_local_firmware_recovery: FirmwareRecoveryCheck | _RegistrationUnset | None = _UNSET,
    release_local_firmware_recovery: FirmwareRecoveryCheck | _RegistrationUnset | None = _UNSET,
) -> None:
    """Register or clear the cluster access callables.

    Omitted arguments keep their current registration; passing ``None``
    explicitly clears that callable (its accessor then raises
    ``RuntimeError`` so callers fall back to single-host behavior).
    """
    global _cluster_service_provider, _cancel_job, _worker_tokens
    global _run_worker_command, _require_worker_session
    global _require_cluster_enabled, _authenticate_worker
    global _device_action_request, _aoa_playback_control
    global _prepare_local_firmware_recovery, _run_local_firmware_recovery
    global _validate_local_firmware_recovery, _release_local_firmware_recovery
    if not isinstance(service_provider, _RegistrationUnset):
        _cluster_service_provider = service_provider
    if not isinstance(cancel_job, _RegistrationUnset):
        _cancel_job = cancel_job
    if not isinstance(worker_tokens, _RegistrationUnset):
        _worker_tokens = worker_tokens
    if not isinstance(run_worker_command, _RegistrationUnset):
        _run_worker_command = run_worker_command
    if not isinstance(require_worker_session, _RegistrationUnset):
        _require_worker_session = require_worker_session
    if not isinstance(require_cluster_enabled, _RegistrationUnset):
        _require_cluster_enabled = require_cluster_enabled
    if not isinstance(authenticate_worker, _RegistrationUnset):
        _authenticate_worker = authenticate_worker
    if not isinstance(device_action_request, _RegistrationUnset):
        _device_action_request = device_action_request
    if not isinstance(aoa_playback_control, _RegistrationUnset):
        _aoa_playback_control = aoa_playback_control
    if not isinstance(prepare_local_firmware_recovery, _RegistrationUnset):
        _prepare_local_firmware_recovery = prepare_local_firmware_recovery
    if not isinstance(run_local_firmware_recovery, _RegistrationUnset):
        _run_local_firmware_recovery = run_local_firmware_recovery
    if not isinstance(validate_local_firmware_recovery, _RegistrationUnset):
        _validate_local_firmware_recovery = validate_local_firmware_recovery
    if not isinstance(release_local_firmware_recovery, _RegistrationUnset):
        _release_local_firmware_recovery = release_local_firmware_recovery


def control_aoa_playback(
    control_id: str, worker_id: str, owner_id: str, actor_id: str, action: str,
) -> Awaitable[dict[str, Any]]:
    """Control an existing playback through the registered ownership boundary."""
    if _aoa_playback_control is None:
        raise RuntimeError("AOA playback control is not configured")
    return _aoa_playback_control(control_id, worker_id, owner_id, actor_id, action)


def submit_device_action(request: Request, payload: dict[str, Any]) -> Awaitable[dict[str, Any]]:
    """Submit through the configured device ownership and execution boundary."""
    if _device_action_request is None:
        raise RuntimeError('cluster device actions are not configured')
    return _device_action_request(request, payload)


def get_cluster_service() -> ClusterServiceContract:
    """Return the cluster service, or raise when unavailable."""
    if _cluster_service_provider is None:
        raise RuntimeError("cluster service is not configured")
    return _cluster_service_provider()


def get_local_worker_id() -> str:
    """Return the configured Worker ID of the Controller host.

    Business logic that needs "is this the local/Controller worker?" must
    compare against this accessor, never against a hardcoded ID: deployments
    may set ``local_worker_id`` in the cluster config, and a hardcoded
    comparison silently breaks ownership fallbacks for them. Falls back to
    ``DEFAULT_LOCAL_WORKER_ID`` when the cluster service is not configured
    (single-host mode) or the config carries an empty value.
    """
    try:
        service = get_cluster_service()
        worker_id = str(service.config.local_worker_id or "").strip()
        return worker_id or DEFAULT_LOCAL_WORKER_ID
    except Exception:
        return DEFAULT_LOCAL_WORKER_ID


# Capability helpers below take the already-resolved service. Call sites keep
# their own service lookup (and therefore their own stub seam) while the
# cluster decides how each capability is implemented: these functions delegate
# to the purpose-scoped components (Worker inventory, durable jobs, device
# resources) and never to the repository behind them.

# Mutable inventory snapshot: `apply_snapshot` reports staleness so callers can
# skip follow-up work instead of assuming the write landed.


def worker_record(service: ClusterServiceContract, worker_id: str) -> dict[str, Any] | None:
    """Return one registered Worker, or None when it is unknown."""
    return service.workers.record(worker_id)


def worker_devices(service: ClusterServiceContract, worker_id: str = '') -> list[dict[str, Any]]:
    """Return devices reported by one Worker, or all devices when unnamed."""
    return service.workers.devices(worker_id)


def resolve_worker_device(service: ClusterServiceContract, worker_id: str, value: str) -> dict[str, Any] | None:
    """Resolve a serial or device id to exactly one device of that Worker."""
    return service.workers.resolve(worker_id, value)


def remember_seen_device(service: ClusterServiceContract, worker_id: str, serial: str) -> None:
    """Record that one Worker has reported this serial at least once."""
    service.workers.remember(worker_id, serial)


def refresh_worker_devices(
    service: ClusterServiceContract, worker_id: str, devices: list[dict[str, Any]],
    *, expected_generation: int | None = None,
) -> bool:
    """Apply a Worker device snapshot; False when it no longer matches the session."""
    return service.workers.apply_snapshot(
        worker_id, devices, expected_generation=expected_generation,
    )


def worker_suites(service: ClusterServiceContract, worker_id: str = '') -> list[dict[str, Any]]:
    """Return the test suites a Worker advertises, or every Worker's when unnamed."""
    return service.workers.suites(worker_id)


def job_record(service: ClusterServiceContract, job_id: str) -> dict[str, Any] | None:
    """Return one durable job, or None when it is unknown."""
    return service.jobs.record(job_id)


def jobs(
    service: ClusterServiceContract, *, limit: int = 100, owner_id: str = '', include_active: bool = False,
) -> list[dict[str, Any]]:
    """Return durable jobs visible to the caller, newest first."""
    return service.jobs.listing(limit=limit, owner_id=owner_id, include_active=include_active)


def active_jobs(service: ClusterServiceContract, owner_id: str) -> list[dict[str, Any]]:
    """Return the caller's jobs that have not reached a terminal status."""
    return service.jobs.active(owner_id)


def job_events(service: ClusterServiceContract, job_id: str, *, after: int = -1, limit: int = 500) -> list[dict[str, Any]]:
    """Return one job's attempt events after a cursor."""
    return service.jobs.events(job_id, after=after, limit=limit)


def job_timeline(service: ClusterServiceContract, job_id: str, *, limit: int = 500) -> list[dict[str, Any]]:
    """Return the merged cross-domain timeline entries recorded for one job."""
    return service.jobs.timeline(job_id, limit=limit)


def job_progress_events(
    service: ClusterServiceContract, job_id: str, attempt_id: str,
) -> list[dict[str, Any]]:
    """Return the Tradefed output events of one attempt."""
    return service.jobs.progress(job_id, attempt_id)


def job_last_output_at(service: ClusterServiceContract, job_id: str, attempt_id: str) -> str:
    """Return when one attempt last produced test output, or an empty string."""
    return service.jobs.last_output_at(job_id, attempt_id)


def job_log_snapshot(
    service: ClusterServiceContract, job_id: str, *, offset: int = 0, limit: int = 1000, tail: bool = False,
) -> tuple[int, list[dict[str, Any]]]:
    """Return one window of a job's test log plus its total size."""
    return service.jobs.log_window(job_id, offset=offset, limit=limit, tail=tail)


def correlated_command(
    service: ClusterServiceContract, worker_id: str, command_type: str, key: str, value: str,
) -> dict[str, Any] | None:
    """Return the command one operation already dispatched to a Worker."""
    return service.jobs.correlated_command(worker_id, command_type, key, value)


def command_record(service: ClusterServiceContract, command_id: str) -> dict[str, Any] | None:
    """Return one Worker command and its result, or None when unknown."""
    return service.jobs.command(command_id)


def reservation_record(service: ClusterServiceContract, reservation_id: str) -> dict[str, Any] | None:
    """Return one device reservation, or None when it is unknown."""
    return service.devices.reservation(reservation_id=reservation_id)


def reservation_by_source(service: ClusterServiceContract, source_id: str) -> dict[str, Any] | None:
    """Return the device reservation created for one automation run or transfer."""
    return service.devices.reservation(source_id=source_id)


def reserve_devices(
    service: ClusterServiceContract, worker_id: str, devices: list[str], *,
    owner_id: str, source_id: str,
    ttl_seconds: int = RESERVATION_TTL_SECONDS, username: str = '',
) -> dict[str, Any]:
    """Reserve devices for one operation under the cluster's atomic rules."""
    return service.devices.reserve(
        worker_id, devices, owner_id=owner_id, source_id=source_id,
        ttl_seconds=ttl_seconds, username=username,
    )


def renew_reservation(
    service: ClusterServiceContract, reservation_id: str,
) -> bool:
    """Extend a reservation that is still held by the caller."""
    return service.devices.renew(reservation_id)


def release_reservation(
    service: ClusterServiceContract, reservation_id: str, status: str = 'released', *, expected_source_id: str = '',
) -> bool:
    """Release a reservation after its device work confirmed an exit."""
    return service.devices.release(
        reservation_id, status, expected_source_id=expected_source_id,
    )


def acquire_operation_claim(
    service: ClusterServiceContract, worker_id: str, device_keys: list[str], *,
    owner_id: str, source_type: str, source_id: str,
    ttl_seconds: int = 3600, username: str = '',
) -> list[dict[str, Any]]:
    """Claim devices for one operation under the cluster's atomic reservation rules."""
    return service.devices.acquire(
        worker_id, device_keys, owner_id=owner_id, source_type=source_type,
        source_id=source_id, ttl_seconds=ttl_seconds, username=username,
    )


def claim_fencing_tokens(
    service: ClusterServiceContract, records: list[dict[str, Any]], attempt_id: str, *,
    device_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Mint the tokens that bind an operation to its exact device claim."""
    return service.devices.fencing_tokens(records, attempt_id, device_ids=device_ids)


def force_release_local_aoa_operation(
    service: ClusterServiceContract, device_key: str, local_worker_id: str,
) -> tuple[bool, str]:
    """Release a local AOA operation the Controller host never confirmed."""
    return service.devices.release_local_aoa(device_key, local_worker_id)


def cluster_data_root(service: ClusterServiceContract) -> Path:
    """Directory holding cluster runtime state (transfers, artifacts, deployments)."""
    return service.data_root


def device_claims(service: ClusterServiceContract) -> DeviceClaimRegistry:
    """The device ownership registry published by the cluster service."""
    return service.claims


def cancel_durable_job(job_id: str, request: Request) -> dict[str, Any]:
    """Cancel a durable cluster job via the registered callable."""
    if _cancel_job is None:
        raise RuntimeError("cluster job cancellation is not configured")
    return _cancel_job(job_id, request)


def worker_tokens() -> dict[str, str]:
    """Return the worker→token map via the registered callable."""
    if _worker_tokens is None:
        raise RuntimeError("cluster worker tokens are not configured")
    return _worker_tokens()


def run_worker_command(
    worker_id: str, command_type: str, payload: dict[str, Any], timeout: float = 10,
    *, actor_id: str = "",
) -> Awaitable[dict[str, Any]]:
    """Execute a Worker command via the registered callable.

    ``actor_id`` attributes a command that reads account-owned Worker data to
    the acting principal; commands whose payload carries an owner and an actor
    are accepted by the queue's audit identity rule.
    """
    if _run_worker_command is None:
        raise RuntimeError("cluster worker commands are not configured")
    if not actor_id:
        return _run_worker_command(worker_id, command_type, payload, timeout=timeout)
    return _run_worker_command(
        worker_id, command_type, payload, timeout=timeout, actor_id=actor_id
    )


def require_worker_session(worker_id: str, session_id: str = '', generation: int = 0) -> None:
    """Validate a Worker session via the registered callable."""
    if _require_worker_session is None:
        raise RuntimeError("cluster worker sessions are not configured")
    return _require_worker_session(worker_id, session_id, generation)


def require_cluster_enabled(remote: bool = False) -> None:
    """Apply the cluster-mode gate via the registered callable."""
    if _require_cluster_enabled is None:
        raise RuntimeError("cluster mode gating is not configured")
    return _require_cluster_enabled(remote)


def authenticate_worker(worker_id: str, authorization: str | None) -> None:
    """Authenticate a Worker request via the registered callable."""
    if _authenticate_worker is None:
        raise RuntimeError("cluster worker authentication is not configured")
    return _authenticate_worker(worker_id, authorization)


def prepare_local_firmware_recovery(request: Request, client_id: str, devices: list[str], profile_id: str, boot_wait_seconds: int | str = 60) -> PreparedFirmwareRecovery | None:
    """Prepare a burn+AOA continuation via the registered cluster boundary."""
    if _prepare_local_firmware_recovery is None:
        raise RuntimeError("local firmware recovery is not configured")
    return _prepare_local_firmware_recovery(request, client_id, devices, profile_id, boot_wait_seconds=boot_wait_seconds)


def run_local_firmware_recovery(prepared: PreparedFirmwareRecovery, on_event: Callable[[dict[str, Any]], None] | None = None) -> Awaitable[FirmwareRecoveryResult]:
    """Run a burn+AOA continuation via the registered cluster boundary."""
    if _run_local_firmware_recovery is None:
        raise RuntimeError("local firmware recovery is not configured")
    return _run_local_firmware_recovery(prepared, on_event=on_event)


def validate_local_firmware_recovery(prepared: PreparedFirmwareRecovery | None) -> None:
    """Validate staged recovery identity via the registered cluster boundary."""
    if _validate_local_firmware_recovery is None:
        raise RuntimeError("local firmware recovery is not configured")
    return _validate_local_firmware_recovery(prepared)


def release_local_firmware_recovery(prepared: PreparedFirmwareRecovery | None) -> None:
    """Release a finished recovery via the registered cluster boundary."""
    if _release_local_firmware_recovery is None:
        raise RuntimeError("local firmware recovery is not configured")
    return _release_local_firmware_recovery(prepared)


# 持久化 Cluster Job 视角"仍在进行"的状态全集。定义在 foundation 侧
# 组合接缝上，test_execution/users 等 features 共同消费且互不依赖。
ACTIVE_JOB_STATUSES = frozenset({
    "created", "queued", "leasing", "assigned", "dispatching", "running",
    "stopping", "collecting", "worker_lost",
})
