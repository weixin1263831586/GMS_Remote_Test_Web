"""Cluster callers receive purpose-scoped service capabilities, not storage fields."""

import inspect
from pathlib import Path
from types import SimpleNamespace

from features.cluster.capabilities import DeviceResources, DurableJobs, WorkerInventory
from features.cluster.repository import ClusterRepository
from features.cluster.service import ClusterService
from foundation.ports import cluster as cluster_port


def _signature(function):
    """Parameter names and defaults; annotations differ between contract and impl."""
    parameters = inspect.signature(function).parameters
    return [
        (name, parameter.kind, parameter.default)
        for name, parameter in parameters.items()
    ]


def _published(protocol):
    return {
        name: value for name, value in vars(protocol).items()
        if not name.startswith('_')
    }


def test_published_contracts_match_their_implementations(tmp_path):
    repository = ClusterRepository(tmp_path / 'cluster.sqlite3')
    pairs = (
        (cluster_port.WorkerInventoryContract, WorkerInventory(repository)),
        (cluster_port.DurableJobsContract, DurableJobs(repository)),
        (cluster_port.DeviceResourcesContract, DeviceResources(repository)),
        (cluster_port.ClusterServiceContract, ClusterService(repository)),
    )
    for protocol, implementation in pairs:
        for name, member in _published(protocol).items():
            with_self = f'{name} is missing from {type(implementation).__name__}'
            assert hasattr(implementation, name), with_self
            declared = vars(type(implementation)).get(name)
            if declared is None or isinstance(declared, property):
                # Runtime-assigned capability (config, workers, jobs, devices).
                continue
            assert _signature(declared) == _signature(member), (
                f'{type(implementation).__name__}.{name} drifted from its published contract'
            )


def test_service_does_not_mirror_repository_method_names():
    """The cluster publishes use cases; a same-name passthrough is not a capability."""
    mirrored = [
        name for name in (
            'worker_record', 'worker_devices', 'resolve_worker_device',
            'remember_seen_device', 'worker_suites', 'refresh_worker_devices',
            'job_record', 'active_jobs', 'job_events', 'job_timeline',
            'job_progress_events', 'job_last_output_at', 'job_log_snapshot',
            'reservation_record', 'reservation_by_source', 'reserve_devices',
            'renew_reservation', 'release_reservation', 'acquire_operation_claim',
            'claim_fencing_tokens', 'force_release_local_aoa_operation',
            'claim_aliases',
            'correlated_command', 'command_record', 'cluster_data_root',
        )
        if hasattr(ClusterService, name)
    ]
    assert mirrored == []


def test_port_only_delegates_to_purpose_scoped_components():
    """No port capability may reach the repository or a cluster table."""
    text = Path(cluster_port.__file__).read_text(encoding='utf-8')
    for forbidden in ('.repository.', 'service.repository', 'cluster_jobs', 'device_leases'):
        assert forbidden not in text.rsplit('# Capability helpers', 1)[1], forbidden


def test_data_root_and_claims_are_service_capabilities(tmp_path):
    claims = object()
    repository = SimpleNamespace(db_path=tmp_path / 'cluster.sqlite3', claims=claims)
    service = ClusterService(repository)
    assert service.data_root == tmp_path
    assert cluster_port.cluster_data_root(service) == tmp_path
    assert cluster_port.device_claims(service) is claims


def test_reservation_lookup_accepts_either_identity():
    """One projection serves both callers; the cluster owns which id wins."""
    seen = []
    repository = SimpleNamespace(
        get_reservation=lambda reservation_id: seen.append(('id', reservation_id)),
        get_reservation_by_source=lambda source_id: seen.append(('source', source_id)),
    )
    resources = DeviceResources(repository)

    assert resources.reservation(reservation_id='r-1') is None
    assert resources.reservation(source_id='run-1') is None
    assert resources.reservation() is None
    assert seen == [('id', 'r-1'), ('source', 'run-1')]


def test_stale_device_snapshot_cannot_resurrect_inventory(tmp_path):
    """A Controller-side snapshot outlives its Worker session without the fence."""
    repository = ClusterRepository(tmp_path / 'cluster.sqlite3')
    repository.register_worker({
        'worker_id': 'worker-a', 'name': 'a', 'hostname': 'h',
        'address': '127.0.0.1', 'agent_version': '1', 'capabilities': {},
    })
    service = ClusterService(repository)
    fresh = [{'serial': 'ABC', 'transport': 'local_usb', 'state': 'available'}]

    assert cluster_port.refresh_worker_devices(service, 'worker-a', fresh) is True
    assert [item['serial'] for item in cluster_port.worker_devices(service, 'worker-a')] == ['ABC']

    # A newer session invalidates a snapshot taken under the old generation.
    repository.register_worker({
        'worker_id': 'worker-a', 'name': 'a', 'hostname': 'h',
        'address': '127.0.0.1', 'agent_version': '1', 'capabilities': {},
        'session_id': 'session-2',
    })
    stale = [{'serial': 'GHOST', 'transport': 'local_usb', 'state': 'available'}]
    assert cluster_port.refresh_worker_devices(
        service, 'worker-a', stale, expected_generation=0,
    ) is False
    assert 'GHOST' not in [item['serial'] for item in cluster_port.worker_devices(service, 'worker-a')]

    # An offline Worker cannot receive Controller-side inventory either.
    repository.mark_worker_offline('worker-a')
    assert cluster_port.refresh_worker_devices(service, 'worker-a', stale) is False
    assert 'GHOST' not in [item['serial'] for item in cluster_port.worker_devices(service, 'worker-a')]


def test_unknown_worker_snapshot_is_rejected(tmp_path):
    service = ClusterService(ClusterRepository(tmp_path / 'cluster.sqlite3'))
    assert cluster_port.refresh_worker_devices(service, 'nobody', []) is False


def test_export_failure_cannot_replace_a_completed_transfer(tmp_path):
    repository = ClusterRepository(tmp_path / 'cluster.sqlite3')
    pending = repository.create_transfer('worker-a', owner_id='owner-a')
    completed = repository.create_transfer('worker-a', owner_id='owner-a')
    repository.update_transfer(completed['id'], status='completed', relative_path='archive.zip')

    repository.fail_pending_transfer(pending['id'], 'export timed out')
    repository.fail_pending_transfer(completed['id'], 'export timed out')

    assert repository.get_transfer(pending['id'])['status'] == 'failed'
    assert repository.get_transfer(completed['id'])['status'] == 'completed'
