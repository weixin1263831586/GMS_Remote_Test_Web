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


def test_expired_lease_cannot_release_a_side_effecting_claim():
    registry = DeviceClaimRegistry(None)
    device = _device()
    acquired, (claim,) = registry.acquire(
        [device], owner_id="alice", username="alice",
        source_type="firmware", source_id="burn-1", ttl_seconds=60,
    )
    assert acquired
    _expire(registry, claim["id"])
    token = (device["device_key"], claim["id"], claim["generation"])

    assert not registry.release_lease_if_current(*token, "burn-1")
    assert not registry.release_source_if_current("burn-1", [token])
    assert registry.held_claim(device["device_key"])["status"] == "review_required"


def test_source_release_only_releases_recorded_leases():
    registry = DeviceClaimRegistry(None)
    device = _device()
    later_device = {"device_key": "remote:XYZ", "worker_id": "remote", "serial": "XYZ"}
    acquired, (original,) = registry.acquire(
        [device], owner_id="alice", username="alice",
        source_type="firmware", source_id="burn-1", ttl_seconds=60,
    )
    assert acquired
    acquired, (later,) = registry.acquire(
        [later_device], owner_id="bob", username="bob",
        source_type="firmware", source_id="burn-1", ttl_seconds=60,
    )
    assert acquired

    token = (device["device_key"], original["id"], original["generation"])
    assert registry.release_source_if_current("burn-1", [token])
    assert registry.active_claim(device["device_key"]) is None
    assert registry.active_claim(later_device["device_key"])["id"] == later["id"]


def test_rejected_batch_persists_expiry_without_claiming_free_devices():
    registry = DeviceClaimRegistry(None)
    device = _device()
    free_device = {"device_key": "local:FREE", "worker_id": "local", "serial": "FREE"}
    acquired, (claim,) = registry.acquire(
        [device], owner_id="alice", username="alice",
        source_type="firmware", source_id="burn-1", ttl_seconds=60,
    )
    assert acquired
    _expire(registry, claim["id"])

    acquired, conflicts = registry.acquire(
        [free_device, device], owner_id="bob", username="bob",
        source_type="firmware", source_id="burn-2", ttl_seconds=60,
    )
    assert not acquired
    assert [(item["id"], item["status"]) for item in conflicts] == [(claim["id"], "review_required")]
    rows = registry._connect().execute("SELECT id, status FROM device_claims").fetchall()
    assert [tuple(row) for row in rows] == [(claim["id"], "review_required")]


def test_firmware_alias_group_review_is_atomic_and_fenced():
    registry = DeviceClaimRegistry(None)
    device = _device()
    port = {"device_key": "local:@usb:1-13", "worker_id": "local", "serial": "@usb:1-13"}
    ok, main = registry.acquire([device], owner_id="alice", username="alice",
                                source_type="firmware", source_id="firmware:alice", ttl_seconds=60)
    assert ok
    ok, aliases = registry.acquire([port], owner_id="alice", username="alice",
                                   source_type="firmware", source_id="firmware-aoa:" + main[0]["id"],
                                   ttl_seconds=60, parent_claim=main[0])
    assert ok
    assert aliases[0]["claim_group_id"] == main[0]["claim_group_id"]
    _expire(registry, main[0]["id"])
    assert registry.release_review(device["device_key"], expected_claim=main[0], reviewer_id="admin") is None
    assert registry.held_claim(port["device_key"])["status"] == "review_required"
    snapshot = registry.review_group_snapshot(device["device_key"], expected_claim=main[0])
    assert len(snapshot) == 2
    assert registry.release_review(device["device_key"], expected_claim=main[0],
                                   reviewer_id="admin", expected_group=snapshot[:1]) is None
    released = registry.release_review(device["device_key"], expected_claim=main[0],
                                       reviewer_id="admin", expected_group=snapshot)
    assert len(released["released_claims"]) == 2
    assert registry.held_claim(device["device_key"]) is None
    assert registry.held_claim(port["device_key"]) is None
    assert registry.release_review(device["device_key"], expected_claim=main[0],
                                   reviewer_id="admin", expected_group=snapshot) is None


def test_review_group_does_not_release_other_acquisition_with_same_source():
    registry = DeviceClaimRegistry(None)
    device = _device()
    other = {"device_key": "local:DEF", "worker_id": "local", "serial": "DEF"}
    for target in (device, other):
        ok, rows = registry.acquire([target], owner_id="alice", username="alice",
                                    source_type="firmware", source_id="firmware:alice", ttl_seconds=60)
        assert ok
        _expire(registry, rows[0]["id"])
    first = registry.held_claim(device["device_key"])
    assert registry.release_review(device["device_key"], expected_claim=first, reviewer_id="admin")
    assert registry.held_claim(other["device_key"])["status"] == "review_required"


def test_review_group_refuses_successor_on_previously_released_member():
    registry = DeviceClaimRegistry(None)
    device = _device()
    port = {"device_key": "local:@usb:1-13", "worker_id": "local", "serial": "@usb:1-13"}
    ok, rows = registry.acquire([device, port], owner_id="alice", username="alice",
                                source_type="firmware", source_id="burn", ttl_seconds=60)
    assert ok
    first, second = rows
    assert registry.release_lease_if_current(device["device_key"], first["id"], first["generation"], "burn")
    ok, new = registry.acquire([device], owner_id="bob", username="bob",
                               source_type="firmware", source_id="new-burn", ttl_seconds=60)
    assert ok
    _expire(registry, second["id"])
    assert not registry.review_group_snapshot(port["device_key"], expected_claim=second)
    assert registry.release_review(port["device_key"], expected_claim=second, reviewer_id="admin") is None
    assert registry.held_claim(device["device_key"])["id"] == new[0]["id"]


def test_group_isolation_survives_registry_reopen(tmp_path):
    path = tmp_path / "claims.sqlite3"
    registry = DeviceClaimRegistry(path)
    device = _device()
    port = {"device_key": "local:@usb:1-13", "worker_id": "local", "serial": "@usb:1-13"}
    ok, rows = registry.acquire([device, port], owner_id="alice", username="alice",
                                source_type="firmware", source_id="burn", ttl_seconds=60)
    assert ok
    tokens = [(row["device_key"], row["id"], row["generation"]) for row in rows]
    assert not registry.isolate_recorded_group(tokens[:1], reason="lost receipt")
    assert registry.isolate_recorded_group(tokens, reason="lost receipt")
    restarted = DeviceClaimRegistry(path)
    snapshot = restarted.review_group_snapshot(device["device_key"], expected_claim=rows[0])
    assert len(snapshot) == 2
    assert all(row["status"] == "review_required" for row in snapshot)
    assert restarted.release_review(device["device_key"], expected_claim=rows[0],
                                    reviewer_id="admin", expected_group=snapshot)


def test_legacy_firmware_alias_migration_uses_exact_parent_not_owner(tmp_path):
    path = tmp_path / "claims.sqlite3"
    registry = DeviceClaimRegistry(path)
    device = _device()
    port = {"device_key": "local:@usb:1-13", "worker_id": "local", "serial": "@usb:1-13"}
    other = {"device_key": "local:DEF", "worker_id": "local", "serial": "DEF"}
    ok, main = registry.acquire([device], owner_id="alice", username="alice",
                                source_type="firmware", source_id="firmware:alice", ttl_seconds=60)
    assert ok
    ok, extra = registry.acquire([port], owner_id="alice", username="alice",
                                 source_type="firmware", source_id="firmware-aoa:" + main[0]["id"],
                                 ttl_seconds=60)
    assert ok
    ok, unrelated = registry.acquire([other], owner_id="alice", username="alice",
                                      source_type="firmware", source_id="firmware:alice", ttl_seconds=60)
    assert ok
    # A real v2 database has no group column. Simulate the old schema in a
    # separate connection, then run the production idempotent initializer.
    conn = registry._connect()
    try:
        conn.execute("DROP INDEX idx_device_claim_group")
        conn.execute("ALTER TABLE device_claims DROP COLUMN claim_group_id")
        conn.execute("PRAGMA user_version = 2")
        conn.commit()
        registry._initialize(conn)
    finally:
        registry._close(conn)
    for row in (main[0], extra[0], unrelated[0]):
        registry.mark_review_required(row["source_id"], lease_id=row["id"],
                                      generation=row["generation"])
    snapshot = registry.review_group_snapshot(device["device_key"], expected_claim=main[0])
    assert {row["id"] for row in snapshot} == {main[0]["id"], extra[0]["id"]}
    assert registry.release_review(device["device_key"], expected_claim=main[0],
                                   reviewer_id="admin", expected_group=snapshot)
    assert registry.held_claim(other["device_key"])["id"] == unrelated[0]["id"]


def test_normal_operation_release_cannot_release_another_batch_with_same_source():
    registry = DeviceClaimRegistry(None)
    device = _device()
    alias = {"device_key": "remote:ABC", "worker_id": "remote", "serial": "ABC"}
    other = {"device_key": "local:DEF", "worker_id": "local", "serial": "DEF"}
    ok, rows = registry.acquire([device, alias], owner_id="alice", username="alice",
                                source_type="cluster-device-action", source_id="operation:reused",
                                ttl_seconds=60)
    assert ok
    ok, unrelated = registry.acquire([other], owner_id="alice", username="alice",
                                     source_type="cluster-device-action", source_id="operation:reused",
                                     ttl_seconds=60)
    assert ok
    assert registry.release_operation_if_current(device["device_key"], rows[0]["id"],
                                                 rows[0]["generation"], "operation:reused")
    assert registry.held_claim(device["device_key"]) is None
    assert registry.held_claim(alias["device_key"]) is None
    assert registry.held_claim(other["device_key"])["id"] == unrelated[0]["id"]


def test_normal_operation_release_refuses_partially_isolated_group():
    registry = DeviceClaimRegistry(None)
    device = _device()
    port = {"device_key": "local:@usb:1-13", "worker_id": "local", "serial": "@usb:1-13"}
    ok, rows = registry.acquire([device, port], owner_id="alice", username="alice",
                                source_type="firmware", source_id="burn", ttl_seconds=60)
    assert ok
    _expire(registry, rows[1]["id"])
    assert not registry.release_operation_if_current(device["device_key"], rows[0]["id"],
                                                     rows[0]["generation"], "burn")
    assert registry.held_claim(device["device_key"])["id"] == rows[0]["id"]
    assert registry.held_claim(device["device_key"])["status"] == "review_required"
    assert registry.held_claim(port["device_key"])["status"] == "review_required"


def test_recorded_group_renewal_is_atomic_across_workers_and_extensions():
    registry = DeviceClaimRegistry(None)
    device = _device()
    port = {"device_key": "remote:@usb:1-13", "worker_id": "remote", "serial": "@usb:1-13"}
    ok, main = registry.acquire([device], owner_id="alice", username="alice",
                                source_type="firmware", source_id="burn", ttl_seconds=60)
    assert ok
    ok, extra = registry.acquire([port], owner_id="alice", username="alice",
                                 source_type="firmware", source_id="extension", ttl_seconds=60,
                                 parent_claim=main[0])
    assert ok
    anchors = [(device["device_key"], main[0]["id"], main[0]["generation"])]
    assert registry.renew_recorded_groups(anchors, owner_id="alice", source_id="burn", ttl_seconds=600)
    assert registry.held_claim(device["device_key"])["expires_at"] == registry.held_claim(port["device_key"])["expires_at"]
    _expire(registry, extra[0]["id"])
    original = registry.held_claim(device["device_key"])["expires_at"]
    assert not registry.renew_recorded_groups(anchors, owner_id="alice", source_id="burn", ttl_seconds=900)
    assert registry.held_claim(device["device_key"])["expires_at"] == original
    assert registry.held_claim(port["device_key"])["status"] == "review_required"


def test_transfer_refuses_isolated_alias_without_partial_move():
    registry = DeviceClaimRegistry(None)
    device = _device()
    port = {"device_key": "local:@usb:1-13", "worker_id": "local", "serial": "@usb:1-13"}
    ok, rows = registry.acquire([device, port], owner_id="alice", username="alice",
                                source_type="cluster-reservation", source_id="reservation:1", ttl_seconds=60)
    assert ok
    registry.mark_review_required("reservation:1", lease_id=rows[1]["id"],
                                  generation=rows[1]["generation"])
    assert not registry.transfer("reservation:1", "job:1", source_type="cluster-job",
                                  owner_id="alice", ttl_seconds=600)
    assert registry.held_claim(device["device_key"])["source_id"] == "reservation:1"
    assert registry.held_claim(port["device_key"])["status"] == "review_required"


def test_expiry_isolates_cross_source_extension_but_not_other_group():
    registry = DeviceClaimRegistry(None)
    device = _device()
    port = {"device_key": "remote:@usb:1-13", "worker_id": "remote", "serial": "@usb:1-13"}
    other = {"device_key": "local:DEF", "worker_id": "local", "serial": "DEF"}
    ok, main = registry.acquire([device], owner_id="alice", username="alice",
                                source_type="firmware", source_id="burn", ttl_seconds=60)
    assert ok
    ok, extra = registry.acquire([port], owner_id="alice", username="alice",
                                 source_type="firmware", source_id="extension", ttl_seconds=60,
                                 parent_claim=main[0])
    assert ok
    ok, unrelated = registry.acquire([other], owner_id="alice", username="alice",
                                     source_type="firmware", source_id="burn", ttl_seconds=60)
    assert ok
    _expire(registry, extra[0]["id"])
    assert registry.held_claim(device["device_key"])["status"] == "review_required"
    assert registry.held_claim(port["device_key"])["status"] == "review_required"
    assert registry.held_claim(other["device_key"])["id"] == unrelated[0]["id"]
    assert registry.held_claim(other["device_key"])["status"] == "active"


def test_unconfirmed_original_anchor_isolates_extension_after_restart(tmp_path):
    path = tmp_path / "claims.sqlite3"
    registry = DeviceClaimRegistry(path)
    device = _device()
    port = {"device_key": "local:@usb:1-13", "worker_id": "local", "serial": "@usb:1-13"}
    ok, main = registry.acquire([device], owner_id="alice", username="alice",
                                source_type="firmware", source_id="burn", ttl_seconds=60)
    assert ok
    ok, _ = registry.acquire([port], owner_id="alice", username="alice",
                             source_type="firmware", source_id="extension", ttl_seconds=60,
                             parent_claim=main[0])
    assert ok
    registry = DeviceClaimRegistry(path)
    assert registry.isolate_task_anchors(
        [(device["device_key"], main[0]["id"], main[0]["generation"])],
        owner_id="alice", source_id="burn", reason="lost remote response",
    ) == 2
    assert registry.held_claim(port["device_key"])["status"] == "review_required"


def test_partial_legacy_review_keeps_usb_fence_without_inventory(tmp_path):
    path = tmp_path / "claims.sqlite3"
    registry = DeviceClaimRegistry(path)
    device = _device()
    port = {"device_key": "local:@usb:1-13", "worker_id": "local", "serial": "@usb:1-13"}
    ok, main = registry.acquire([device], owner_id="alice", username="alice",
                                source_type="firmware", source_id="firmware:alice", ttl_seconds=60)
    assert ok
    ok, extra = registry.acquire([port], owner_id="alice", username="alice",
                                 source_type="firmware", source_id="firmware-aoa:" + main[0]["id"],
                                 ttl_seconds=60)
    assert ok
    registry.mark_review_required(main[0]["source_id"], lease_id=main[0]["id"],
                                  generation=main[0]["generation"])
    assert registry.release_review(device["device_key"], expected_claim=main[0], reviewer_id="admin")
    registry.mark_review_required(extra[0]["source_id"], lease_id=extra[0]["id"],
                                  generation=extra[0]["generation"])
    conn = registry._connect()
    try:
        conn.execute("DROP INDEX idx_device_claim_group")
        conn.execute("ALTER TABLE device_claims DROP COLUMN claim_group_id")
        conn.execute("PRAGMA user_version = 2")
        conn.commit()
    finally:
        registry._close(conn)
    reopened = DeviceClaimRegistry(path)
    aliases = reopened.historical_isolated_claims([device["device_key"]])[device["device_key"]]
    assert [item["id"] for item in aliases] == [extra[0]["id"]]
    ok, conflicts = reopened.acquire([device], owner_id="bob", username="bob",
                                     source_type="firmware", source_id="new-burn", ttl_seconds=60)
    assert not ok and conflicts[0]["id"] == extra[0]["id"]
    snapshot = reopened.review_group_snapshot(port["device_key"], expected_claim=aliases[0])
    assert [item["id"] for item in snapshot] == [extra[0]["id"]]
    assert reopened.release_review(port["device_key"], expected_claim=aliases[0],
                                   expected_group=snapshot, reviewer_id="admin",
                                   reason="original operation exit verified")
    assert not reopened.historical_isolated_claims([device["device_key"]])[device["device_key"]]
    assert reopened.acquire([device], owner_id="bob", username="bob",
                            source_type="firmware", source_id="new-burn", ttl_seconds=60)[0]
