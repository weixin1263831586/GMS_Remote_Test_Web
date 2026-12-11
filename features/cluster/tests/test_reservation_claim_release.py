"""A failed reservation insert must not release a source a later claim reused."""

from __future__ import annotations

import pytest

from .test_unified_device_claims import _repository


WORKER = "ats-worker-controller"
DEVICE = f"{WORKER}:ABC"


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
