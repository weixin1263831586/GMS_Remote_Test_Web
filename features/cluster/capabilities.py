"""Purpose-scoped capabilities the cluster publishes to other features.

Other features never see the cluster repository; they reach the cluster
through ``foundation.ports.cluster`` capability functions, which delegate to
the three components below. Each component groups the operations one business
purpose needs (Worker inventory, durable job progress, device resources) and
owns the invariants that go with it — session/generation fencing, exact device
resolution, one reservation lookup for either identity — instead of mirroring
repository method names.

``features/cluster/tests/test_service_capabilities.py`` fails when the
published contract (``cluster_port.ClusterServiceContract``) and these
implementations drift apart.
"""

from __future__ import annotations

from typing import Any

from .repository import ClusterRepository


class WorkerInventory:
    """What other features may read and refresh about Worker device inventory."""

    def __init__(self, repository: ClusterRepository) -> None:
        self._repository = repository

    def record(self, worker_id: str) -> dict[str, Any] | None:
        """Return one registered Worker, or None when it is unknown."""
        return self._repository.get_worker(worker_id)

    def devices(self, worker_id: str = '') -> list[dict[str, Any]]:
        """Return the devices one Worker reports, or the whole fleet when unnamed."""
        return self._repository.list_devices(worker_id) if worker_id else self._repository.list_devices()

    def suites(self, worker_id: str = '') -> list[dict[str, Any]]:
        """Return the test suites one Worker advertises, or every Worker's when unnamed."""
        return self._repository.list_suites(worker_id) if worker_id else self._repository.list_suites()

    def resolve(self, worker_id: str, value: str) -> dict[str, Any] | None:
        """Resolve a serial or device id to exactly one device of that Worker.

        Serial numbers may contain ``:``, so this is an exact match on id or
        serial; prefix splitting would silently pick the wrong device.
        """
        return self._repository.resolve_worker_device(worker_id, value)

    def remember(self, worker_id: str, serial: str) -> None:
        """Record that one Worker has reported this serial at least once."""
        self._repository.upsert_seen_device(worker_id, serial)

    def apply_snapshot(
        self,
        worker_id: str,
        devices: list[dict[str, Any]],
        *,
        expected_generation: int | None = None,
    ) -> bool:
        """Apply a Controller-side device snapshot to its own Worker session.

        Returns False when the snapshot is stale: the Worker is unknown,
        offline, or has re-registered with a newer connection generation. A
        late export or USB/IP probe must not resurrect schedulable inventory
        for a Worker that can no longer serve it.
        """
        return self._repository.refresh_worker_devices(
            worker_id, devices, expected_generation=expected_generation,
        )


class DurableJobs:
    """Durable test jobs and the commands dispatched for them."""

    def __init__(self, repository: ClusterRepository) -> None:
        self._repository = repository

    def record(self, job_id: str) -> dict[str, Any] | None:
        """Return one durable job, or None when it is unknown."""
        return self._repository.get_job(job_id)

    def listing(
        self, *, limit: int = 100, owner_id: str = '', include_active: bool = False,
    ) -> list[dict[str, Any]]:
        """Return durable jobs visible to the caller, newest first."""
        return self._repository.list_jobs(
            limit=limit, owner_id=owner_id, include_active=include_active,
        )

    def active(self, owner_id: str) -> list[dict[str, Any]]:
        """Return the caller's jobs that have not reached a terminal status."""
        return self._repository.list_active_jobs_for_owner(owner_id)

    def events(
        self, job_id: str, *, after: int = -1, limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Return one job's attempt events after a cursor."""
        return self._repository.list_events(job_id, after=after, limit=limit)

    def timeline(self, job_id: str, *, limit: int = 500) -> list[dict[str, Any]]:
        """Return the merged cross-domain timeline entries recorded for one job."""
        return self._repository.list_timeline(job_id=job_id, limit=limit)

    def progress(self, job_id: str, attempt_id: str) -> list[dict[str, Any]]:
        """Return the Tradefed output events of one attempt."""
        return self._repository.recent_job_progress(job_id, attempt_id)

    def last_output_at(self, job_id: str, attempt_id: str) -> str:
        """Return when one attempt last produced test output, or an empty string."""
        return self._repository.job_last_output_at(job_id, attempt_id)

    def log_window(
        self, job_id: str, *, offset: int = 0, limit: int = 1000, tail: bool = False,
    ) -> tuple[int, list[dict[str, Any]]]:
        """Return one window of a job's test log plus its total size."""
        return self._repository.test_log_snapshot(
            job_id, offset=offset, limit=limit, tail=tail,
        )

    def command(self, command_id: str) -> dict[str, Any] | None:
        """Return one dispatched Worker command and its result, or None."""
        return self._repository.get_command(command_id)

    def command_events(
        self, command_id: str, *, after: int = -1, limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Return one dispatched Worker command's streamed execution events."""
        return self._repository.list_command_events(
            command_id, after=after, limit=limit,
        )

    def correlated_command(
        self, worker_id: str, command_type: str, key: str, value: str,
    ) -> dict[str, Any] | None:
        """Return the command one operation already dispatched to a Worker.

        Callers use this to make a retried operation reuse its first dispatch
        instead of starting a second device side effect.
        """
        return self._repository.find_correlated_command(
            worker_id, command_type, key, value,
        )


class DeviceResources:
    """Device reservations, operation claims and the fences bound to them."""

    def __init__(self, repository: ClusterRepository) -> None:
        self._repository = repository

    def reservation(
        self, *, reservation_id: str = '', source_id: str = '',
    ) -> dict[str, Any] | None:
        """Return one reservation by its own id or by the operation that owns it.

        Both callers need the same projection; the cluster decides which
        identity is authoritative so a run cannot pick up a foreign reservation.
        """
        if reservation_id:
            return self._repository.get_reservation(reservation_id)
        if source_id:
            return self._repository.get_reservation_by_source(source_id)
        return None

    def reserve(
        self, worker_id: str, devices: list[str], *,
        owner_id: str, source_id: str, ttl_seconds: int, username: str = '',
    ) -> dict[str, Any]:
        """Reserve devices for one operation under the cluster's atomic rules."""
        return self._repository.reserve_devices(
            worker_id, devices, owner_id=owner_id, source_id=source_id,
            ttl_seconds=ttl_seconds, username=username,
        )

    def renew(self, reservation_id: str) -> bool:
        """Extend a reservation that is still held by the caller."""
        return self._repository.renew_reservation(reservation_id)

    def release(
        self, reservation_id: str, status: str = 'released', *,
        expected_source_id: str = '',
    ) -> bool:
        """Release a reservation after its device work confirmed an exit."""
        return self._repository.release_reservation(
            reservation_id, status, expected_source_id=expected_source_id,
        )

    def acquire(
        self, worker_id: str, device_keys: list[str], *,
        owner_id: str, source_type: str, source_id: str,
        ttl_seconds: int, username: str = '',
    ) -> list[dict[str, Any]]:
        """Claim devices for one operation under the cluster's atomic rules."""
        return self._repository.acquire_device_operation_claim(
            worker_id, device_keys, owner_id=owner_id, source_type=source_type,
            source_id=source_id, ttl_seconds=ttl_seconds, username=username,
        )

    def fencing_tokens(
        self, records: list[dict[str, Any]], attempt_id: str, *,
        device_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Mint the tokens that bind an operation to its exact device claim."""
        return self._repository.claim_fencing_tokens(
            records, attempt_id, device_ids=device_ids,
        )

    def release_local_aoa(
        self, device_key: str, local_worker_id: str,
    ) -> tuple[bool, str]:
        """Release a local AOA operation the Controller host never confirmed."""
        return self._repository.force_release_local_aoa_operation(
            device_key, local_worker_id,
        )

    def release_firmware_operation(
        self, device_key: str,
    ) -> tuple[bool, str]:
        """Cancel or isolate a standalone firmware/GSI operation claim."""
        return self._repository.force_release_firmware_operation(device_key)

    def release_stale_reservation(
        self, device_key: str,
    ) -> tuple[bool, str]:
        """Release or isolate a leftover reservation claim for a terminal run."""
        return self._repository.force_release_stale_reservation(device_key)

    def protect_borrowed_claims(
        self, worker_id: str, records: list[dict[str, Any]],
    ) -> None:
        self._repository.protect_borrowed_claims(worker_id, records)

    def claim_aliases(
        self, worker_id: str, device_keys: list[str],
    ) -> dict[str, list[dict[str, Any]]]:
        """Claims fencing each device, including its physical aliases.

        Read model for device-management and review-release callers: a device
        whose own key is free can still be isolated through the USB port or the
        ADB Proxy source row that its acquisition also claimed.
        """
        return self._repository.claim_aliases(worker_id, device_keys)
