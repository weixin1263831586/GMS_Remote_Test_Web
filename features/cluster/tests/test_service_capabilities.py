"""Cluster callers receive service capabilities, not repository storage fields."""

from types import SimpleNamespace

from features.cluster.repository import ClusterRepository
from features.cluster.service import ClusterService
from foundation.cluster_port import cluster_data_root, device_claims


def test_data_root_and_claims_are_service_capabilities(tmp_path):
    claims = object()
    repository = SimpleNamespace(db_path=tmp_path / 'cluster.sqlite3', claims=claims)
    service = ClusterService(repository)
    assert service.data_root == tmp_path
    assert cluster_data_root(service) == tmp_path
    assert device_claims(service) is claims


def test_export_failure_cannot_replace_a_completed_transfer(tmp_path):
    repository = ClusterRepository(tmp_path / 'cluster.sqlite3')
    pending = repository.create_transfer('worker-a', owner_id='owner-a')
    completed = repository.create_transfer('worker-a', owner_id='owner-a')
    repository.update_transfer(completed['id'], status='completed', relative_path='archive.zip')

    repository.fail_pending_transfer(pending['id'], 'export timed out')
    repository.fail_pending_transfer(completed['id'], 'export timed out')

    assert repository.get_transfer(pending['id'])['status'] == 'failed'
    assert repository.get_transfer(completed['id'])['status'] == 'completed'
