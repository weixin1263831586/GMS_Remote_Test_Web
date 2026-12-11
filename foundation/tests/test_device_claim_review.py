"""Expired physical locks stay isolated until a reviewer confirms release."""

import pytest

from foundation.device_claims import DeviceClaimRegistry
from foundation.device_locks import DeviceLockManager


def _device():
    return {"device_key": "local:ABC", "worker_id": "local", "serial": "ABC"}


def _expire(registry, claim_id):
    conn = registry._connect()
    conn.execute(
        "UPDATE device_claims SET expires_at=? WHERE id=?",
        ("2000-01-01T00:00:00Z", claim_id),
    )
    conn.commit()


def test_expired_firmware_lock_blocks_until_acknowledged_review():
    registry = DeviceClaimRegistry(None)
    device = _device()
    ok, records = registry.acquire(
        [device], owner_id="alice", username="alice",
        source_type="firmware", source_id="burn-1", ttl_seconds=60,
    )
    assert ok
    _expire(registry, records[0]["id"])

    again, conflicts = registry.acquire(
        [device], owner_id="bob", username="bob",
        source_type="firmware", source_id="burn-2", ttl_seconds=60,
    )
    assert again is False
    assert conflicts[0]["status"] == "review_required"
    assert conflicts[0]["id"] == records[0]["id"]

    with pytest.raises(ValueError, match="reviewer"):
        registry.review_release(device["device_key"], expected_claim=conflicts[0], reviewer_id="")
    released = registry.review_release(
        device["device_key"], expected_claim=conflicts[0], reviewer_id="admin",
    )
    assert released["status"] == "reviewed"
    assert released["reviewer_id"] == "admin"

    ok, taken = registry.acquire(
        [device], owner_id="bob", username="bob",
        source_type="firmware", source_id="burn-2", ttl_seconds=60,
    )
    assert ok
    assert taken[0]["status"] == "active"


def test_expired_passive_cluster_reservation_does_not_enter_review():
    registry = DeviceClaimRegistry(None)
    device = _device()
    ok, records = registry.acquire(
        [device], owner_id="alice", username="alice",
        source_type="cluster-reservation", source_id="res:1", ttl_seconds=60,
    )
    assert ok
    _expire(registry, records[0]["id"])
    ok, taken = registry.acquire(
        [device], owner_id="bob", username="bob",
        source_type="cluster-reservation", source_id="res:2", ttl_seconds=60,
    )
    assert ok
    assert taken[0]["id"] != records[0]["id"]


def test_expired_cluster_job_lock_requires_review():
    registry = DeviceClaimRegistry(None)
    device = _device()
    ok, records = registry.acquire(
        [device], owner_id="alice", username="alice",
        source_type="cluster-job", source_id="job:1", ttl_seconds=60,
    )
    assert ok
    _expire(registry, records[0]["id"])
    ok, conflicts = registry.acquire(
        [device], owner_id="bob", username="bob",
        source_type="cluster-job", source_id="job:2", ttl_seconds=60,
    )
    assert ok is False
    assert conflicts[0]["status"] == "review_required"


def test_manager_requires_explicit_acknowledgement():
    locks = DeviceLockManager(db_path=None, local_worker_id="local")
    assert locks.lock_devices(
        ["ABC"], "alice", source_id="burn-1", source_type="firmware",
    )[0]
    claim = locks.registry.held_claim("local:ABC")
    _expire(locks.registry, claim["id"])
    refused, message = locks.review_release_device(
        "ABC", reviewer_id="admin", acknowledge_unconfirmed=False,
    )
    assert refused is False
    assert "审核确认" in message
    forced, forced_message = locks.force_unlock_device("ABC")
    assert forced is False
    assert "审核" in forced_message
    released, released_message = locks.review_release_device(
        "ABC", reviewer_id="admin", acknowledge_unconfirmed=True,
    )
    assert released is True
    assert "审核释放" in released_message
    assert locks.get_lock_status("ABC") is None


def test_stale_quarantine_cannot_isolate_new_generation():
    registry = DeviceClaimRegistry(None)
    device = _device()
    ok, old = registry.acquire(
        [device], owner_id="alice", username="alice",
        source_type="cluster-reservation", source_id="res:1", ttl_seconds=60,
    )
    assert ok
    assert registry.release("res:1") == 1
    ok, new = registry.acquire(
        [device], owner_id="alice", username="alice",
        source_type="cluster-reservation", source_id="res:1", ttl_seconds=60,
    )
    assert ok
    assert registry.mark_review_required(
        "res:1", lease_id=old[0]["id"], generation=old[0]["generation"],
    ) == 0
    assert registry.held_claim(device["device_key"])["id"] == new[0]["id"]
    assert registry.held_claim(device["device_key"])["status"] == "active"
