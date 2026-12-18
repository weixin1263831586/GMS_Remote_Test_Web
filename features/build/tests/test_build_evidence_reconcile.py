"""Remote build artifact digests are sealed in the background, not on poll."""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

import pytest

from features.build.executor import LocalBuildBackend
from features.build.repository import BuildStore
from features.build.service import BuildService


class _CompletedPollBackend(LocalBuildBackend):
    """Remote stand-in: poll reports completed with the registered artifacts."""

    def __init__(self, artifacts):
        self.artifacts = artifacts
        self.poll_calls = 0

    def poll(self, **kwargs):
        self.poll_calls += 1
        return {"status": "completed", "artifacts": list(self.artifacts)}


def _remote_service(tmp_path: Path, artifacts: list[dict]):
    workspace = tmp_path / "sdk"
    workspace.mkdir()
    config = tmp_path / "servers.json"
    config.write_text(json.dumps({
        "servers": [{"id": "remote", "backend": "ssh", "host": "build.example",
                     "username": "builder", "workspace_root": str(workspace)}],
        "templates": [{"id": "demo", "workspace": str(workspace), "command": "./build.sh"}],
    }))
    service = BuildService(
        store=BuildStore(tmp_path / "build" / "build.sqlite3"), config_path=config,
    )
    backend = _CompletedPollBackend(artifacts)
    service.backends["ssh"] = backend
    job = service.create_job(
        {"server_id": "remote", "template_id": "demo", "owner": "tester",
         "actor_id": "tester"},
        start=False,
    )
    claimed = service.store.claim_queued_job(job["id"], server_id="remote", max_concurrent=1)
    service.store.update_job(
        job["id"],
        expected_status="running",
        expected_generation=claimed["attempt_generation"],
        expected_token=claimed["execution_token"],
        remote_session="build-session",
        remote_log_path=str(workspace / ".logs" / "build.log"),
    )
    return service, job["id"], backend


def test_completion_poll_defers_remote_artifact_hashing(tmp_path, monkeypatch):
    image = tmp_path / "update.img"
    image.write_bytes(b"firmware bytes")
    digest = hashlib.sha256(image.read_bytes()).hexdigest()
    artifacts = [{"path": str(image), "size": image.stat().st_size}]
    service, job_id, backend = _remote_service(tmp_path, artifacts)

    def unexpected(*args, **kwargs):
        pytest.fail("completion poll streamed an artifact over SSH")

    with monkeypatch.context() as patch:
        patch.setattr(service, "open_build_artifact", unexpected)
        result = service.poll_job(job_id)

    assert result["status"] == "completed"
    assert result["evidence_seal"]["state"] == "pending"
    assert result["artifacts"][0].get("sha256") is None
    assert backend.poll_calls == 1

    assert service.reconcile_build_evidence() == 1
    sealed = service.get_job(job_id)
    assert sealed["evidence_seal"]["state"] == "sealed"
    assert sealed["artifacts"][0]["sha256"] == digest


def test_remote_digest_is_sealed_on_the_build_server_without_sftp(tmp_path, monkeypatch):
    image = tmp_path / "update.img"
    image.write_bytes(b"firmware bytes")
    digest = hashlib.sha256(image.read_bytes()).hexdigest()
    artifacts = [{"path": str(image), "size": image.stat().st_size}]
    service, job_id, _backend = _remote_service(tmp_path, artifacts)
    assert service.poll_job(job_id)["evidence_seal"]["state"] == "pending"

    def unexpected(*args, **kwargs):
        pytest.fail("ssH artifact sealing streamed the artifact instead of hashing on the server")

    with monkeypatch.context() as patch:
        patch.setattr(service, "open_build_artifact", unexpected)
        assert service.reconcile_build_evidence() == 1
    sealed = service.get_job(job_id)
    assert sealed["evidence_seal"]["state"] == "sealed"
    assert sealed["artifacts"][0]["sha256"] == digest


def test_remote_digest_refuses_a_size_mismatch(tmp_path):
    image = tmp_path / "update.img"
    image.write_bytes(b"firmware bytes")
    artifacts = [{"path": str(image), "size": image.stat().st_size + 1}]
    service, job_id, _backend = _remote_service(tmp_path, artifacts)
    assert service.poll_job(job_id)["evidence_seal"]["state"] == "pending"

    assert service.reconcile_build_evidence() == 0
    job = service.get_job(job_id)
    assert job["artifacts"][0].get("sha256") is None
    assert job["evidence_seal"]["state"] == "incomplete"


def test_unreadable_artifact_records_incomplete_and_stops_after_max_attempts(tmp_path):
    missing = tmp_path / "missing-update.img"
    artifacts = [{"path": str(missing), "size": 10}]
    service, job_id, _backend = _remote_service(tmp_path, artifacts)
    assert service.poll_job(job_id)["evidence_seal"]["state"] == "pending"

    assert service.reconcile_build_evidence(max_attempts=1) == 0
    job = service.get_job(job_id)
    assert job["evidence_seal"]["state"] == "incomplete"
    assert job["evidence_seal"]["missing"] == 1
    assert job["evidence_seal"]["attempts"] == 1

    # The exhausted job is skipped rather than retried on every pass.
    assert service.reconcile_build_evidence(max_attempts=1) == 0
    assert service.get_job(job_id)["evidence_seal"]["attempts"] == 1


def test_background_sealing_runs_without_blocking_caller(tmp_path):
    image = tmp_path / "update.img"
    image.write_bytes(b"firmware bytes")
    artifacts = [{"path": str(image), "size": image.stat().st_size}]
    service, job_id, _backend = _remote_service(tmp_path, artifacts)
    assert service.poll_job(job_id)["evidence_seal"]["state"] == "pending"

    assert service.start_build_evidence_sealing() is True
    deadline = time.time() + 5
    while time.time() < deadline:
        if service.get_job(job_id)["evidence_seal"]["state"] == "sealed":
            break
        time.sleep(0.05)
    assert service.get_job(job_id)["evidence_seal"]["state"] == "sealed"
