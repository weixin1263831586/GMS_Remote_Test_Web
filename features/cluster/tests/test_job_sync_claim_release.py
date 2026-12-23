"""A finished job must not release a source a later claim reused."""

from __future__ import annotations

from .test_unified_device_claims import _repository


WORKER = "ats-worker-controller"
DEVICE = f"{WORKER}:ABC"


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
