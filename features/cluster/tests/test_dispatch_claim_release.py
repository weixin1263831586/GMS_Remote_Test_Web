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
    from types import SimpleNamespace

    from features.cluster.operation_guards import release_current_operation_claim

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
    from types import SimpleNamespace

    from features.cluster.operation_guards import release_current_operation_claim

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
    from types import SimpleNamespace

    from features.cluster.operation_guards import release_current_operation_claim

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
