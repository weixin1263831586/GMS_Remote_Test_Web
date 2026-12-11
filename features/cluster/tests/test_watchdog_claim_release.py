"""A lost-worker watchdog must not release a source a later claim reused."""

from __future__ import annotations

from .test_unified_device_claims import _repository


WORKER = "ats-worker-controller"
DEVICE = f"{WORKER}:ABC"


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
