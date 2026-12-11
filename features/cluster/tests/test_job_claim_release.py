"""A failed job insert must not release a source a later claim reused."""

from __future__ import annotations

import pytest

from .test_unified_device_claims import _repository


WORKER = "ats-worker-controller"
DEVICE = f"{WORKER}:ABC"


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
