"""Type-only Cluster capability contracts. No repository or execution code.

Business modules depend on purpose-scoped WorkerInventory, DurableJobs and
DeviceResources capabilities rather than ClusterRepository or its state.
The runtime registration/dispatch facade remains in foundation.cluster_port.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Protocol, TypedDict

from starlette.requests import Request

from foundation.device_claims import DeviceClaimRegistry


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
    def command_events(
        self, command_id: str, *, after: int = -1, limit: int = 500,
    ) -> list[dict[str, Any]]: ...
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
    def protect_borrowed_claims(
        self, worker_id: str, records: list[dict[str, Any]],
    ) -> None: ...
    def claim_aliases(
        self, worker_id: str, device_keys: list[str],
    ) -> dict[str, list[dict[str, Any]]]: ...
    def release_local_aoa(
        self, device_key: str, local_worker_id: str,
    ) -> tuple[bool, str]: ...
    def release_firmware_operation(
        self, device_key: str,
    ) -> tuple[bool, str]: ...
    def release_stale_reservation(
        self, device_key: str,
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
AoaPlaybackControl = Callable[[str, str, str, str, str], Awaitable[dict[str, Any]]]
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
        profile_id: str, boot_wait_seconds: int | str = 60, *, source_id: str,
    ) -> PreparedFirmwareRecovery | None: ...


class RunFirmwareRecovery(Protocol):
    def __call__(
        self, prepared: PreparedFirmwareRecovery, on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> Awaitable[FirmwareRecoveryResult]: ...

