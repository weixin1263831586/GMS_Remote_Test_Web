"""Cluster callers receive service capabilities, not repository storage fields."""

from types import SimpleNamespace

from features.cluster.service import ClusterService
from foundation.cluster_port import cluster_data_root, device_claims


def test_data_root_and_claims_are_service_capabilities(tmp_path):
    claims = object()
    repository = SimpleNamespace(db_path=tmp_path / 'cluster.sqlite3', claims=claims)
    service = ClusterService(repository)
    assert service.data_root == tmp_path
    assert cluster_data_root(service) == tmp_path
    assert device_claims(service) is claims
