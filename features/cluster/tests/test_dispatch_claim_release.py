"""A failed dispatch must not release a source a later claim reused."""

from __future__ import annotations

from .test_unified_device_claims import _repository


WORKER = "ats-worker-controller"
DEVICE = f"{WORKER}:ABC"


class _DispatchProxy:
    def __init__(self, connection, repository, reuse: bool, successor: dict):
        self._connection = connection
        self._repository = repository
        self._reuse = reuse
        self._successor = successor
        self._terminal = False

    def execute(self, sql, parameters=()):
        if "UPDATE device_leases SET status='released'" in str(sql):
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
