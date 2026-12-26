"""Mixed borrowed/new targets must each carry a fencing token."""

import pytest

from features.cluster.device_operations.execution import device_action_claim_payload
from features.cluster.repository import ClusterRepository
from foundation.web.error_model import ApiError
from worker.config import WorkerConfig
from worker.runtime import WorkerRuntime


def test_mixed_claims_cover_all_devices_and_only_release_new_claims(tmp_path):
    repository = ClusterRepository(tmp_path / "cluster.sqlite3")
    repository.acquire_device_operation_claim(
        "worker", ["worker:A"], owner_id="owner", source_type="cluster-reservation",
        source_id="reservation:original", ttl_seconds=3600,
    )
    payload = device_action_claim_payload(
        repository, "worker", ["worker:A", "worker:B"], "operation1", "owner",
    )
    assert {token["device_id"] for token in payload["lease_tokens"]} == {"worker:A", "worker:B"}
    assert payload["release_claim_on_terminal"] is True
    assert repository.claims.release(payload["claim_source_id"]) == 1
    assert repository.claims.active_claim("worker:A")["source_id"] == "reservation:original"
    assert repository.claims.active_claim("worker:B") is None


def test_concurrent_operation_claim_is_not_borrowed(tmp_path):
    repository = ClusterRepository(tmp_path / "cluster.sqlite3")
    device_action_claim_payload(repository, "worker", ["worker:A"], "operation1", "owner")
    with pytest.raises(ApiError) as caught:
        device_action_claim_payload(repository, "worker", ["worker:A"], "operation2", "owner")
    assert caught.value.status_code == 409


def test_expiring_used_reservation_isolates_its_acquisition_group(tmp_path):
    repository = ClusterRepository(tmp_path / "cluster.sqlite3")
    repository.register_worker({"worker_id": "worker", "name": "worker", "hostname": "worker"})
    repository.heartbeat("worker", {"devices": [
        {"serial": "A", "state": "available", "properties": {"usb": "1-3"}},
        {"serial": "B", "state": "available", "properties": {"usb": "1-4"}},
    ]})
    reservation = repository.reserve_devices("worker", ["A", "B"], owner_id="owner", source_id="run")
    device_action_claim_payload(repository, "worker", ["worker:A"], "operation", "owner")

    # The reservation sweeper can run before the corresponding claim TTL.
    with repository.connect() as conn:
        conn.execute("UPDATE cluster_device_reservations SET expires_at=?", ("2000-01-01T00:00:00Z",))
    assert repository.get_reservation_by_source("run") is None
    assert repository.get_reservation(reservation["id"])["status"] == "expired"
    claims = repository.claims.list_active(owner_id="owner", include_isolated=True)
    assert {record["device_key"]: record["status"] for record in claims} == {
        "worker:A": "review_required", "worker:@usb:1-3": "review_required",
        "worker:B": "review_required", "worker:@usb:1-4": "review_required",
    }


def test_running_cluster_job_claim_is_not_borrowed_by_same_owner(tmp_path):
    """cluster 侧设备操作同样不得借用运行中 cluster-job 的 claim。"""
    repository = ClusterRepository(tmp_path / "cluster.sqlite3")
    repository.acquire_device_operation_claim(
        "worker", ["worker:A"], owner_id="owner", source_type="cluster-job",
        source_id="job:job-1", ttl_seconds=3600,
    )
    with pytest.raises(ApiError) as caught:
        device_action_claim_payload(
            repository, "worker", ["worker:A"], "operation1", "owner",
        )
    assert caught.value.status_code == 409
    assert caught.value.details == {"reason": "device_claim_active"}
    assert "owner" not in caught.value.message
    assert repository.claims.active_claim("worker:A")["source_id"] == "job:job-1"


def test_isolated_and_active_conflicts_are_distinguishable(tmp_path):
    """An isolated lock and a live owner are different remedies, not one 409."""
    repository = ClusterRepository(tmp_path / "cluster.sqlite3")
    repository.acquire_device_operation_claim(
        "worker", ["worker:A"], owner_id="alice", source_type="cluster-device-action",
        source_id="operation:stale", ttl_seconds=3600,
    )
    repository.claims.mark_review_required("operation:stale", reason="exit not confirmed")
    with pytest.raises(ApiError) as isolated:
        device_action_claim_payload(repository, "worker", ["worker:A"], "operation1", "bob")
    assert isolated.value.status_code == 409
    assert isolated.value.details == {"reason": "device_claim_review_required"}
    assert "alice" not in str(isolated.value.envelope())
    # No command was dispatched by either failed attempt.
    assert repository.get_command_by_operation("worker", "device-action-operation1") is None

    repository.claims.review_release(
        "worker:A",
        expected_claim=repository.claims.held_claim("worker:A"),
        reviewer_id="admin",
    )
    repository.acquire_device_operation_claim(
        "worker", ["worker:A"], owner_id="carol", source_type="cluster-job",
        source_id="job:job-9", ttl_seconds=3600,
    )
    with pytest.raises(ApiError) as active:
        device_action_claim_payload(repository, "worker", ["worker:A"], "operation2", "bob")
    assert active.value.status_code == 409
    assert active.value.details == {"reason": "device_claim_active"}
    assert "carol" not in str(active.value.envelope())
    assert repository.claims.active_claim("worker:A")["source_id"] == "job:job-9"
    assert repository.get_command_by_operation("worker", "device-action-operation2") is None


def test_cross_worker_alias_conflict_hides_the_other_worker_identity(tmp_path):
    """A proxy target conflict never discloses the source Worker's device id."""
    repository = ClusterRepository(
        tmp_path / "cluster.sqlite3", claim_db_path=tmp_path / "claims.sqlite3",
    )
    for worker in ("proxy", "source"):
        repository.register_worker({"worker_id": worker, "name": worker, "hostname": worker,
                                    "address": "127.0.0.1", "agent_version": "1", "max_jobs": 2})
    repository.heartbeat("source", {"devices": [{"serial": "PHYSICAL", "state": "available"}],
                                   "running_jobs": [], "suites": []})
    repository.heartbeat("proxy", {"devices": [{
        "serial": "PROXY", "state": "available", "transport": "adb_proxy",
        "properties": {"adb_proxy_source_worker_id": "source", "adb_proxy_source_serial": "PHYSICAL"},
    }], "running_jobs": [], "suites": []})
    repository.acquire_device_operation_claim(
        "source", ["source:PHYSICAL"], owner_id="alice",
        source_type="cluster-device-action", source_id="operation:source-side",
    )
    with pytest.raises(ApiError) as caught:
        device_action_claim_payload(repository, "proxy", ["proxy:PROXY"], "operation1", "bob")
    assert caught.value.status_code == 409
    assert caught.value.details == {"reason": "device_claim_active"}
    envelope = str(caught.value.envelope())
    for leaked in ("source", "PHYSICAL", "alice"):
        assert leaked not in envelope
    assert repository.get_command_by_operation("proxy", "device-action-operation1") is None


@pytest.mark.parametrize("reservation", [False, True])
def test_proxy_claim_payload_passes_worker_fencing_and_keeps_physical_lock(tmp_path, reservation):
    repository = ClusterRepository(tmp_path / "cluster.sqlite3", claim_db_path=tmp_path / "claims.sqlite3")
    for worker in ("proxy", "source"):
        repository.register_worker({"worker_id": worker, "name": worker, "hostname": worker,
                                    "address": "127.0.0.1", "agent_version": "1", "max_jobs": 2})
    repository.heartbeat("source", {"devices": [{"serial": "PHYSICAL", "state": "available"}],
                                     "running_jobs": [], "suites": []})
    repository.heartbeat("proxy", {"devices": [{
        "serial": "PROXY", "state": "available", "transport": "adb_proxy",
        "properties": {"adb_proxy_source_worker_id": "source", "adb_proxy_source_serial": "PHYSICAL"},
    }], "running_jobs": [], "suites": []})
    if reservation:
        repository.reserve_devices("proxy", ["proxy:PROXY"], owner_id="owner", source_id="run")
    payload = device_action_claim_payload(repository, "proxy", ["proxy:PROXY"], "operation", "owner")
    payload["devices"] = ["proxy:PROXY"]
    assert {token["device_id"] for token in payload["lease_tokens"]} == {"proxy:PROXY"}
    runtime = WorkerRuntime(WorkerConfig(worker_id="proxy", controller_url="http://127.0.0.1",
                                         token="synthetic", data_root=tmp_path / "worker"))
    runtime.validate_fencing({"command_type": "device_action", "payload": payload})
    assert repository.claims.active_claim("source:PHYSICAL") is not None
    with pytest.raises(ValueError, match="already claimed"):
        repository.acquire_device_operation_claim("source", ["source:PHYSICAL"], owner_id="other",
                                                   source_type="operation", source_id="other")
    foreign = {**payload["lease_tokens"][0], "device_id": "source:UNRELATED"}
    with pytest.raises(ValueError, match="do not match"):
        runtime.validate_fencing({"command_type": "device_action", "payload": {
            **payload, "lease_tokens": [*payload["lease_tokens"], foreign],
        }})
