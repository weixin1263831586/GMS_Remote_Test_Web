"""Claim-release fencing guards across dispatch, heartbeat, job, sync, reservation, watchdog, and staging."""

from __future__ import annotations

import hashlib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from features.cluster.operation_guards import release_current_operation_claim

from .api_hardening_fixture import ClusterApiHardeningFixture
from .test_unified_device_claims import _repository


WORKER = "ats-worker-controller"
DEVICE = f"{WORKER}:ABC"
STAGING_WORKER = "worker-246"
STAGING_DEVICE = f"{STAGING_WORKER}:ABC"


# ---------------------------------------------------------------------------
# Failed dispatch & operation release guards (from test_dispatch_claim_release.py)
# ---------------------------------------------------------------------------

class _DispatchProxy:
    def __init__(self, connection, repository, reuse: bool, successor: dict):
        self._connection = connection
        self._repository = repository
        self._reuse = reuse
        self._successor = successor
        self._terminal = False

    def executemany(self, sql, seq_of_parameters):
        if "UPDATE cluster_worker_devices" in str(sql):
            self._terminal = True
        return self._connection.executemany(sql, seq_of_parameters)

    def execute(self, sql, parameters=()):
        if "UPDATE cluster_worker_devices" in str(sql):
            self._terminal = True
        return self._connection.execute(sql, parameters)

    def __enter__(self):
        self._connection.__enter__()
        return self

    def __exit__(self, exc_type, exc, traceback):
        result = self._connection.__exit__(exc_type, exc, traceback)
        if self._terminal and self._reuse:
            source = f"job:{self._successor['job_id']}"
            self._repository.claims.release(source)
            self._repository.acquire_device_operation_claim(
                WORKER, [DEVICE], owner_id="bob", username="bob",
                source_type="cluster-job", source_id=source,
            )
            self._successor.update(self._repository.claims.active_claim(DEVICE))
        return result

    def __getattr__(self, name):
        return getattr(self._connection, name)


def _compensate(repository, job_id, *, reuse: bool):
    successor = {"job_id": job_id}
    real_connect = repository.connect

    def connect():
        return _DispatchProxy(real_connect(), repository, reuse, successor)

    repository.connect = connect
    assert repository.compensate_failed_dispatch(job_id, RuntimeError("dispatch failed")) is True
    return successor


def test_failed_dispatch_keeps_a_reused_source(tmp_path):
    repository = _repository(tmp_path)
    job = repository.create_job_with_leases({
        "worker_id": WORKER, "owner_id": "alice", "actor_id": "alice", "devices": ["ABC"],
    })
    successor = _compensate(repository, job["id"], reuse=True)
    active = repository.claims.active_claim(DEVICE)
    assert active is not None
    assert active["id"] == successor["id"]
    assert int(active["generation"]) == int(successor["generation"])
    assert active["owner_id"] == "bob"


def test_failed_dispatch_releases_the_claim_it_still_holds(tmp_path):
    repository = _repository(tmp_path)
    job = repository.create_job_with_leases({
        "worker_id": WORKER, "owner_id": "alice", "actor_id": "alice", "devices": ["ABC"],
    })
    _compensate(repository, job["id"], reuse=False)
    assert repository.claims.active_claim(DEVICE) is None
    assert repository.get_job(job["id"])["status"] == "failed"


def test_operation_release_rejects_current_claim_without_source_identity():
    """A persisted claim with missing provenance is never inferred to be ours."""
    class Claims:
        def __init__(self):
            self.releases = []

        def active_claim(self, _device):
            return {"id": "lease-1", "generation": 3, "source_id": None}

        def release_operation_if_current(self, *args, **kwargs):
            self.releases.append((args, kwargs))

    claims = Claims()
    repository = SimpleNamespace(claims=claims)
    release_current_operation_claim(repository, {
        "claim_source_id": "operation:one",
        "lease_tokens": [{"device_id": DEVICE, "lease_id": "lease-1", "generation": 3}],
    })
    assert claims.releases == []


def test_operation_release_rejects_invalid_fence_generations():
    """Invalid tokens and invalid current generations must fail closed."""
    class Claims:
        def __init__(self, current_generation):
            self.current_generation = current_generation
            self.releases = []

        def active_claim(self, _device):
            return {
                "id": "lease-1", "generation": self.current_generation,
                "source_id": "operation:one",
            }

        def release_operation_if_current(self, *args, **kwargs):
            self.releases.append((args, kwargs))

    for token_generation, current_generation in [
        ("invalid", 3), (3, "invalid"), (None, 3),
    ]:
        claims = Claims(current_generation)
        repository = SimpleNamespace(claims=claims)
        release_current_operation_claim(repository, {
            "claim_source_id": "operation:one",
            "lease_tokens": [{
                "device_id": DEVICE, "lease_id": "lease-1",
                "generation": token_generation,
            }],
        })
        assert claims.releases == []


def test_owned_operation_release_retains_valid_fence_path():
    """Hardening must not prevent an exactly matched release."""
    class Claims:
        def __init__(self):
            self.releases = []

        def active_claim(self, _device):
            return {
                "id": "lease-1", "generation": 3,
                "source_id": "operation:one",
            }

        def release_operation_if_current(self, *args, **kwargs):
            self.releases.append((args, kwargs))

    claims = Claims()
    release_current_operation_claim(SimpleNamespace(claims=claims), {
        "claim_source_id": "operation:one",
        "lease_tokens": [{"device_id": DEVICE, "lease_id": "lease-1", "generation": 3}],
    })
    assert len(claims.releases) == 1
    assert claims.releases[0][0] == (DEVICE, "lease-1", 3, "operation:one")


# ---------------------------------------------------------------------------
# Heartbeat lost-claim guards (from test_heartbeat_claim_release.py)
# ---------------------------------------------------------------------------

def _offline_attempt(repository):
    job = repository.create_job_with_leases({
        "worker_id": WORKER, "owner_id": "alice", "actor_id": "alice", "devices": ["ABC"],
    })
    repository.mark_worker_offline(WORKER)
    repository.register_worker({
        "worker_id": WORKER, "name": "local", "hostname": "localhost",
        "address": "127.0.0.1", "agent_version": "1", "max_jobs": 1, "capabilities": {},
    })
    return job


def _heartbeat(repository, job):
    return repository.heartbeat(WORKER, {
        "agent_version": "1",
        "devices": [{"serial": "ABC", "state": "available"}],
        "suites": None,
        "running_jobs": [{
            "worker_job_id": "wj-old",
            "job_id": job["id"],
            "attempt_id": job["current_attempt_id"],
            "status": "running",
            "devices": ["ABC"],
        }],
    })


def test_lost_claim_heartbeat_keeps_a_reused_source(tmp_path):
    repository = _repository(tmp_path)
    job = _offline_attempt(repository)
    source = f"job:{job['id']}"
    repository.claims.release(source, status="expired")
    repository.acquire_device_operation_claim(
        WORKER, [DEVICE], owner_id="bob", username="bob",
        source_type="cluster-job", source_id=source,
    )
    successor = repository.claims.active_claim(DEVICE)
    _heartbeat(repository, job)
    active = repository.claims.active_claim(DEVICE)
    assert active is not None
    assert active["id"] == successor["id"]
    assert int(active["generation"]) == int(successor["generation"])
    assert active["owner_id"] == "bob"


def test_rejected_renew_isolates_the_claim_this_job_still_holds(tmp_path):
    repository = _repository(tmp_path)
    job = _offline_attempt(repository)
    with patch.object(repository, "renew_job_device_claim", return_value=False):
        _heartbeat(repository, job)
    assert repository.claims.active_claim(DEVICE) is None
    assert repository.claims.held_claim(DEVICE)["status"] == "review_required"


# ---------------------------------------------------------------------------
# Failed job insert guards (from test_job_claim_release.py)
# ---------------------------------------------------------------------------

def _fail_metadata(repository, *, reuse: bool):
    successor: dict = {}

    def fail(data):
        source = f"job:{data['_job_id']}"
        if reuse:
            repository.claims.release(source)
            repository.acquire_device_operation_claim(
                WORKER, [DEVICE], owner_id="bob", username="bob",
                source_type="cluster-job", source_id=source,
            )
            successor.update(repository.claims.active_claim(DEVICE))
        raise RuntimeError("job metadata failed")

    repository._create_job_with_leases_metadata = fail
    return successor


def test_failed_job_metadata_keeps_a_reused_source(tmp_path):
    repository = _repository(tmp_path)
    successor = _fail_metadata(repository, reuse=True)
    with pytest.raises(RuntimeError, match="job metadata failed"):
        repository.create_job_with_leases({
            "worker_id": WORKER, "owner_id": "alice", "actor_id": "alice",
            "devices": ["ABC"],
        })
    active = repository.claims.active_claim(DEVICE)
    assert active is not None
    assert active["id"] == successor["id"]
    assert int(active["generation"]) == int(successor["generation"])
    assert active["owner_id"] == "bob"


def test_failed_job_metadata_releases_the_claim_it_still_holds(tmp_path):
    repository = _repository(tmp_path)
    _fail_metadata(repository, reuse=False)
    with pytest.raises(RuntimeError, match="job metadata failed"):
        repository.create_job_with_leases({
            "worker_id": WORKER, "owner_id": "alice", "actor_id": "alice",
            "devices": ["ABC"],
        })
    assert repository.claims.active_claim(DEVICE) is None


# ---------------------------------------------------------------------------
# Finished job sync guards (from test_job_sync_claim_release.py)
# ---------------------------------------------------------------------------

class _SyncProxy:
    def __init__(self, connection, repository, reuse: bool, successor: dict):
        self._connection = connection
        self._repository = repository
        self._reuse = reuse
        self._successor = successor
        self._terminal = False

    def executemany(self, sql, seq_of_parameters):
        if "UPDATE cluster_worker_devices" in str(sql):
            self._terminal = True
        return self._connection.executemany(sql, seq_of_parameters)

    def execute(self, sql, parameters=()):
        if "UPDATE cluster_worker_devices" in str(sql):
            self._terminal = True
        return self._connection.execute(sql, parameters)

    def __enter__(self):
        self._connection.__enter__()
        return self

    def __exit__(self, exc_type, exc, traceback):
        result = self._connection.__exit__(exc_type, exc, traceback)
        if self._terminal and self._reuse:
            source = f"job:{self._successor['job_id']}"
            self._repository.claims.release(source)
            self._repository.acquire_device_operation_claim(
                WORKER, [DEVICE], owner_id="bob", username="bob",
                source_type="cluster-job", source_id=source,
            )
            self._successor.update(self._repository.claims.active_claim(DEVICE))
        return result

    def __getattr__(self, name):
        return getattr(self._connection, name)


def _finished_job(repository):
    job = repository.create_job_with_leases({
        "worker_id": WORKER,
        "owner_id": "alice",
        "actor_id": "alice",
        "devices": ["ABC"],
    })
    command = repository.create_command({
        "worker_id": WORKER,
        "command_type": "start_test",
        "actor_id": "alice",
        "job_id": job["id"],
        "attempt_id": job["current_attempt_id"],
        "payload": {},
    })
    completed = repository.ack_command(
        WORKER, command["id"], {"status": "completed", "result": {}, "error": ""},
    )
    return job, completed


def _sync(repository, completed, job_id, *, reuse: bool):
    successor = {"job_id": job_id}
    real_connect = repository.connect

    def connect():
        return _SyncProxy(real_connect(), repository, reuse, successor)

    repository.connect = connect
    repository.sync_job_from_command(completed)
    return successor


def test_finished_job_keeps_a_source_reused_after_commit(tmp_path):
    repository = _repository(tmp_path)
    job, completed = _finished_job(repository)
    successor = _sync(repository, completed, job["id"], reuse=True)
    active = repository.claims.active_claim(DEVICE)
    assert active is not None
    assert active["id"] == successor["id"]
    assert int(active["generation"]) == int(successor["generation"])
    assert active["owner_id"] == "bob"


def test_finished_job_releases_the_claim_it_still_holds(tmp_path):
    repository = _repository(tmp_path)
    job, completed = _finished_job(repository)
    _sync(repository, completed, job["id"], reuse=False)
    assert repository.claims.active_claim(DEVICE) is None


# ---------------------------------------------------------------------------
# Reservation & reconciliation guards (from test_reservation_claim_release.py)
# ---------------------------------------------------------------------------

class _InsertProxy:
    def __init__(self, connection, repository, reuse: bool, successor: dict):
        self._connection = connection
        self._repository = repository
        self._reuse = reuse
        self._successor = successor

    def execute(self, sql, parameters=()):
        if "INSERT INTO cluster_device_reservations" in str(sql):
            source = f"reservation:{parameters[1]}"
            if self._reuse:
                self._repository.claims.release(source)
                self._repository.acquire_device_operation_claim(
                    WORKER, [DEVICE], owner_id="bob", username="bob",
                    source_type="cluster-reservation", source_id=source,
                )
                self._successor.update(self._repository.claims.active_claim(DEVICE))
            raise RuntimeError("reservation insert failed")
        return self._connection.execute(sql, parameters)

    def __enter__(self):
        self._connection.__enter__()
        return self

    def __exit__(self, exc_type, exc, traceback):
        return self._connection.__exit__(exc_type, exc, traceback)

    def __getattr__(self, name):
        return getattr(self._connection, name)


def _failing_insert(repository, *, reuse: bool):
    real_connect = repository.connect
    successor: dict = {}

    def connect():
        return _InsertProxy(real_connect(), repository, reuse, successor)

    repository.connect = connect
    return successor


def test_failed_reservation_insert_keeps_a_reused_source(tmp_path):
    repository = _repository(tmp_path)
    successor = _failing_insert(repository, reuse=True)
    with pytest.raises(RuntimeError, match="reservation insert failed"):
        repository.reserve_devices(WORKER, ["ABC"], owner_id="alice", source_id="run-1")
    active = repository.claims.active_claim(DEVICE)
    assert active is not None
    assert active["id"] == successor["id"]
    assert int(active["generation"]) == int(successor["generation"])
    assert active["owner_id"] == "bob"


def test_failed_reservation_insert_releases_the_claim_it_still_holds(tmp_path):
    repository = _repository(tmp_path)
    _failing_insert(repository, reuse=False)
    with pytest.raises(RuntimeError, match="reservation insert failed"):
        repository.reserve_devices(WORKER, ["ABC"], owner_id="alice", source_id="run-1")
    assert repository.claims.active_claim(DEVICE) is None


def _reuse(repository, source: str, *, source_type: str) -> dict:
    repository.claims.release(source)
    repository.acquire_device_operation_claim(
        WORKER, ["ABC"], owner_id="bob", username="bob",
        source_type=source_type, source_id=source,
    )
    return repository.claims.active_claim(DEVICE)


def test_release_reservation_keeps_a_reused_source(tmp_path):
    repository = _repository(tmp_path)
    reservation = repository.reserve_devices(
        WORKER, ["ABC"], owner_id="alice", source_id="run-1",
    )
    successor = _reuse(
        repository, f"reservation:{reservation['id']}", source_type="cluster-reservation",
    )
    repository.release_reservation(reservation["id"])
    active = repository.claims.active_claim(DEVICE)
    assert active is not None
    assert active["id"] == successor["id"]
    assert int(active["generation"]) == int(successor["generation"])
    assert active["owner_id"] == "bob"


def test_release_reservation_releases_the_claim_it_still_holds(tmp_path):
    repository = _repository(tmp_path)
    reservation = repository.reserve_devices(
        WORKER, ["ABC"], owner_id="alice", source_id="run-1",
    )
    repository.release_reservation(reservation["id"])
    assert repository.claims.active_claim(DEVICE) is None


def test_expired_reservation_keeps_a_reused_source(tmp_path):
    repository = _repository(tmp_path)
    reservation = repository.reserve_devices(
        WORKER, ["ABC"], owner_id="alice", source_id="run-1",
    )
    with repository.connect() as conn:
        conn.execute(
            "UPDATE cluster_device_reservations SET expires_at=? WHERE reservation_id=?",
            ("2000-01-01T00:00:00Z", reservation["id"]),
        )
        conn.commit()
    successor = _reuse(
        repository, f"reservation:{reservation['id']}", source_type="cluster-reservation",
    )
    repository.reconcile_claims()
    active = repository.claims.active_claim(DEVICE)
    assert active is not None
    assert active["id"] == successor["id"]
    assert int(active["generation"]) == int(successor["generation"])
    assert active["owner_id"] == "bob"


def test_expired_reservation_releases_the_claim_it_still_holds(tmp_path):
    repository = _repository(tmp_path)
    reservation = repository.reserve_devices(
        WORKER, ["ABC"], owner_id="alice", source_id="run-1",
    )
    with repository.connect() as conn:
        conn.execute(
            "UPDATE cluster_device_reservations SET expires_at=? WHERE reservation_id=?",
            ("2000-01-01T00:00:00Z", reservation["id"]),
        )
        conn.commit()
    repository.reconcile_claims()
    assert repository.claims.active_claim(DEVICE) is None


def test_reconcile_terminal_job_keeps_a_reused_source(tmp_path):
    repository = _repository(tmp_path)
    job = repository.create_job_with_leases({
        "worker_id": WORKER, "owner_id": "alice", "actor_id": "alice", "devices": ["ABC"],
    })
    with repository.connect() as conn:
        conn.execute("UPDATE cluster_jobs SET status='completed' WHERE id=?", (job["id"],))
        conn.commit()
    successor = _reuse(repository, f"job:{job['id']}", source_type="cluster-job")
    repository.reconcile_claims()
    active = repository.claims.active_claim(DEVICE)
    assert active is not None
    assert active["id"] == successor["id"]
    assert int(active["generation"]) == int(successor["generation"])
    assert active["owner_id"] == "bob"


def _converted_reservation(repository) -> tuple[dict, dict]:
    reservation = repository.reserve_devices(
        WORKER, ["ABC"], owner_id="alice", source_id="run-1",
    )
    job = repository.create_job_with_leases({
        "worker_id": WORKER, "owner_id": "alice", "actor_id": "alice",
        "devices": ["ABC"], "device_reservation_id": reservation["id"],
        "automation_run_id": "run-1",
    })
    assert repository.get_reservation(reservation["id"])["status"] == "converted"
    return reservation, job


def test_converted_reservation_refuses_release_while_job_lease_is_active(tmp_path):
    """已转 Job 的预约清理必须与 active 共享围栏：活跃租约时拒绝并保留占用。"""
    repository = _repository(tmp_path)
    reservation, job = _converted_reservation(repository)
    with pytest.raises(ValueError, match="仍由集群任务占用"):
        repository.release_reservation(reservation["id"], expected_source_id="run-1")
    assert repository.get_reservation(reservation["id"])["status"] == "converted"
    claim = repository.claims.active_claim(DEVICE)
    assert claim is not None
    assert claim["source_id"] == f"job:{job['id']}"
    assert claim["owner_id"] == "alice"


def test_converted_reservation_refuses_release_with_an_unfinished_command(tmp_path):
    """Job 租约已不存在但关联命令未完结时，converted 预约清理同样必须拒绝。"""
    repository = _repository(tmp_path)
    reservation, job = _converted_reservation(repository)
    repository.claims.release(f"job:{job['id']}")
    repository.create_command({
        "worker_id": WORKER, "command_type": "device_action",
        "actor_id": "alice", "initial_status": "running",
        "payload": {"owner_id": "alice", "reservation_id": reservation["id"]},
    })
    with pytest.raises(ValueError, match="尚未结束"):
        repository.release_reservation(reservation["id"])
    assert repository.get_reservation(reservation["id"])["status"] == "converted"


def test_converted_reservation_releases_cleanly_after_the_job_ends(tmp_path):
    """Job 终结且无活跃租约/未完结命令时，converted 预约仍安全返回 False。"""
    repository = _repository(tmp_path)
    reservation, job = _converted_reservation(repository)
    repository.claims.release(f"job:{job['id']}")
    with repository.connect() as conn:
        conn.execute("UPDATE cluster_jobs SET status='completed' WHERE id=?", (job["id"],))
        conn.commit()
    assert repository.release_reservation(
        reservation["id"], expected_source_id="run-1"
    ) is False


# ---------------------------------------------------------------------------
# Lost-worker watchdog guards (from test_watchdog_claim_release.py)
# ---------------------------------------------------------------------------

def _lost_job(repository):
    job = repository.create_job_with_leases({
        "worker_id": WORKER, "owner_id": "alice", "actor_id": "alice", "devices": ["ABC"],
    })
    repository.mark_worker_offline(WORKER)
    return job


def test_watchdog_keeps_a_reused_source(tmp_path):
    repository = _repository(tmp_path)
    job = _lost_job(repository)
    source = f"job:{job['id']}"
    repository.claims.release(source, status="expired")
    repository.acquire_device_operation_claim(
        WORKER, [DEVICE], owner_id="bob", username="bob",
        source_type="cluster-job", source_id=source,
    )
    successor = repository.claims.active_claim(DEVICE)
    assert repository.fail_abandoned_worker_lost_jobs(0) == [job["id"]]
    active = repository.claims.active_claim(DEVICE)
    assert active is not None
    assert active["id"] == successor["id"]
    assert int(active["generation"]) == int(successor["generation"])
    assert active["owner_id"] == "bob"


def test_watchdog_releases_the_claim_it_still_holds(tmp_path):
    repository = _repository(tmp_path)
    job = _lost_job(repository)
    assert repository.fail_abandoned_worker_lost_jobs(0) == [job["id"]]
    assert repository.claims.active_claim(DEVICE) is None
    assert repository.get_job(job["id"])["status"] == "failed"


# ---------------------------------------------------------------------------
# Staging API claim-release guards (from test_staging_claim_release.py)
# ---------------------------------------------------------------------------

class StagingClaimReleaseTests(ClusterApiHardeningFixture, unittest.TestCase):
    def _steal_source(self, body: dict) -> None:
        source = str((body.get("payload") or {}).get("claim_source_id") or "")
        self.repo.claims.release(source)
        self.repo.acquire_device_operation_claim(
            STAGING_WORKER, [STAGING_DEVICE], owner_id="bob", username="bob",
            source_type="cluster-firmware", source_id=source, ttl_seconds=3600,
        )
        self.successor = dict(self.repo.claims.active_claim(STAGING_DEVICE))
        raise RuntimeError("dispatch failed")

    def _post_reuses_source(self, post) -> None:
        with patch.object(self.repo, "create_command", side_effect=self._steal_source), self.assertRaises(RuntimeError):
            post()
        active = self.repo.claims.active_claim(STAGING_DEVICE)
        self.assertIsNotNone(active)
        self.assertEqual(active["id"], self.successor["id"])
        self.assertEqual(int(active["generation"]), int(self.successor["generation"]))
        self.assertEqual(active["owner_id"], "bob")

    def _post_releases_current_claim(self, post) -> None:
        def fail(_body):
            raise RuntimeError("dispatch failed")

        with patch.object(self.repo, "create_command", side_effect=fail), self.assertRaises(RuntimeError):
            post()
        self.assertIsNone(self.repo.claims.active_claim(STAGING_DEVICE))

    def _firmware(self):
        return self.client.post(
            "/api/cluster/firmware/stage",
            data={"worker_id": STAGING_WORKER, "devices": "ABC"},
            files={"firmware_file": ("update.img", b"firmware")},
        )

    def _gsi_upload(self):
        return self.client.post(
            "/api/cluster/gsi/stage",
            data={"worker_id": STAGING_WORKER, "devices": "ABC"},
            files={"system_file": ("system.img", b"system")},
        )

    def _gsi_local_source(self):
        return self.client.post(
            "/api/cluster/gsi/stage-from-source",
            data={
                "worker_id": STAGING_WORKER, "devices": "ABC",
                "source_worker_id": STAGING_WORKER,
                "system_path": "/srv/gsi/system.img",
            },
        )

    def _gsi_controller_file(self):
        image = Path(self.temp.name) / "system.img"
        image.write_bytes(b"controller-gsi")
        return self.client.post(
            "/api/cluster/gsi/stage-from-source",
            data={
                "worker_id": STAGING_WORKER, "devices": "ABC",
                "source_worker_id": "ats-worker-controller",
                "system_path": str(image),
            },
        )

    def _completed_transfer(self) -> str:
        payload = b"pulled-gsi"
        transfer = self.repo.create_transfer(
            "worker-src", transfer_type="gsi_pull", owner_id="admin-id",
            metadata={"target_worker_id": STAGING_WORKER, "device_id": STAGING_DEVICE, "kind": "system"},
        )
        relative = f"{transfer['id']}/system.img"
        target = self.repo.db_path.parent / "transfers" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        self.repo.update_transfer(
            transfer["id"], status="completed", filename="system.img",
            relative_path=relative, size_bytes=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
        )
        return transfer["id"]

    def _gsi_from_transfer(self):
        return self.client.post(
            "/api/cluster/gsi/stage-from-transfer",
            data={
                "worker_id": STAGING_WORKER, "devices": "ABC",
                "transfer_ids": self._completed_transfer(),
            },
        )

    def test_failed_firmware_stage_keeps_a_reused_source(self):
        self._post_reuses_source(self._firmware)

    def test_failed_gsi_upload_keeps_a_reused_source(self):
        self._post_reuses_source(self._gsi_upload)

    def test_failed_local_gsi_source_keeps_a_reused_source(self):
        self._post_reuses_source(self._gsi_local_source)

    def test_failed_controller_gsi_file_keeps_a_reused_source(self):
        self._post_reuses_source(self._gsi_controller_file)

    def _device_export(self):
        return self.client.post(
            "/api/cluster/devices/export",
            params={
                "worker_id": STAGING_WORKER,
                "device_id": "ABC",
                "path": "/system/app/Settings/Settings.apk",
            },
        )

    def test_failed_transfer_finalize_keeps_a_reused_source(self):
        self._post_reuses_source(self._gsi_from_transfer)

    def test_failed_device_export_keeps_a_reused_source(self):
        self._post_reuses_source(self._device_export)

    def test_failed_device_export_still_releases_the_claim_it_holds(self):
        self._post_releases_current_claim(self._device_export)

    def test_failed_stage_still_releases_the_claim_it_still_holds(self):
        for post in (
            self._firmware, self._gsi_upload, self._gsi_local_source,
            self._gsi_controller_file, self._gsi_from_transfer,
        ):
            with self.subTest(post=post.__name__):
                self._post_releases_current_claim(post)

    def test_manual_gsi_recovery_allows_profile_without_gsi_compatibility(self):
        from features.cluster.transfers import staging

        snapshot = {
            "profile_id": "prof-1",
            "profile_revision": 2,
            "boot_wait_seconds": 60,
            "usb_port_path": "1-13",
            "gsi_compatibility": None,
        }
        intent = staging._gsi_recovery_intent(snapshot)
        self.assertEqual(intent["profile_id"], "prof-1")
        self.assertIsNone(intent["base_command_id"])

        with patch.object(staging, "freeze_manual_gsi_recovery", return_value=snapshot):
            payload = staging._manual_gsi_recovery_payload(
                object(), STAGING_WORKER, STAGING_DEVICE, "prof-1", 60, True,
                files=[], local_sources=[{"kind": "system", "path": "/srv/gsi/system.img"}],
            )
        self.assertEqual(payload["aoa_recovery"], snapshot)
        self.assertEqual(payload["usb_port_path"], "1-13")
