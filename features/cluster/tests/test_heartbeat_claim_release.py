"""A lost job claim must not be released over a source a later claim reused."""

from __future__ import annotations

from unittest.mock import patch

from .test_unified_device_claims import _repository


WORKER = "ats-worker-controller"
DEVICE = f"{WORKER}:ABC"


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
