"""Resumable firmware staging, staging progress, and stale partial cleanup."""

from __future__ import annotations

import os
import time
from contextlib import contextmanager
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from features.automation.artifacts import (
    flash_staging_progress,
    flash_staging_progress_callback,
)
from features.automation.build_artifact_transfer import (
    STAGE_PART_PREFIX,
    _artifact_stage_target,
    _stage_part_path,
    sweep_stale_artifact_staging,
)
from features.automation.execution_fence import issue_fence
from features.automation.models import AutomationRunCreateRequest
from features.automation.repository import AutomationStore
from features.automation.telemetry import run_progress
from features.automation.tests.run_seed import seed_run
from foundation.config import settings


def _flashing_run(tmp_path: Path):
    store = AutomationStore(tmp_path / "automation.sqlite3")
    store.create_run(AutomationRunCreateRequest(
        test_plan={"flash": {"mode": "firmware"}},
    ).to_run_dict("ats_stage"))
    seed_run(store, "ats_stage", status="flashing", current_stage="flashing")
    claimed = store.claim_run("ats_stage", issue_fence)
    return store, claimed


def test_interrupted_ssh_staging_resumes_from_existing_partial(tmp_path):
    from features.automation.executors import HttpAutomationExecutor

    payload = b"firmware-image-bytes"
    job_id, artifact_path = "build-1", "out/update.img"
    progress: list[dict] = []

    class BreakOnce(BytesIO):
        failed = False

        def read(self, size=-1):
            if not self.failed:
                self.failed = True
                raise OSError("simulated transport reset")
            return super().read(size)

    with patch("foundation.config.settings", replace(settings, data_root=tmp_path)):
        target = _artifact_stage_target("run_stage", "update.img")
        part = _stage_part_path(target, job_id, artifact_path, len(payload))
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(payload[:6])

        @contextmanager
        def fake_open(_job_id, _path, *, automation_run_id=None):
            yield BreakOnce(payload), len(payload)

        with patch("features.build.open_build_artifact", fake_open):
            failed = HttpAutomationExecutor()._stage_ssh_build_artifact(
                {"id": "run_stage", "jenkins_build_number": job_id},
                artifact_path, on_progress=progress.append,
            )
        assert failed["success"] is False
        assert part.exists() and part.read_bytes() == payload[:6]
        assert not target.exists()

        class Resumed(BytesIO):
            start = None

            def read(self, size=-1):
                if self.start is None:
                    self.start = self.tell()
                return super().read(size)

        resumed = Resumed(payload)

        @contextmanager
        def resume_open(_job_id, _path, *, automation_run_id=None):
            yield resumed, len(payload)

        with patch("features.build.open_build_artifact", resume_open):
            result = HttpAutomationExecutor()._stage_ssh_build_artifact(
                {"id": "run_stage", "jenkins_build_number": job_id},
                artifact_path, on_progress=progress.append,
            )
        assert result["success"] is True
        assert target.read_bytes() == payload
        assert not part.exists()
        assert resumed.start == 6
        assert progress[-1]["downloaded_bytes"] == len(payload)
        assert progress[-1]["total_bytes"] == len(payload)


def test_staging_progress_callback_is_visible_and_fenced(tmp_path):
    store, run = _flashing_run(tmp_path)
    report = flash_staging_progress_callback(store, run["id"], run["lease_owner"])
    report({"downloaded_bytes": 50, "total_bytes": 100,
            "bytes_per_second": 10, "elapsed_seconds": 5})
    current = store.get_run(run["id"])
    assert flash_staging_progress(current)["percent"] == 50
    live = run_progress(current, SimpleNamespace())
    assert live["available"] is True
    assert live["flash_staging_progress"]["percent"] == 50
    item = store.list_run_page()["items"][0]
    assert item["flash_staging_progress"]["percent"] == 50
    assert "result_json" not in item


def test_staging_progress_callback_refuses_a_lost_claim(tmp_path):
    store, run = _flashing_run(tmp_path)
    report = flash_staging_progress_callback(store, run["id"], run["lease_owner"])
    store.release_claim(run["id"], run["lease_owner"])
    with pytest.raises(RuntimeError, match="cancelled or claim lost"):
        report({"downloaded_bytes": 10, "total_bytes": 100,
                "bytes_per_second": 1, "elapsed_seconds": 1})


def test_stale_staging_cleanup_keeps_active_resumable_partial(tmp_path):
    with patch("foundation.config.settings", replace(settings, data_root=tmp_path)):
        target = _artifact_stage_target("active_run", "update.img")
        target.parent.mkdir(parents=True, exist_ok=True)
        resumable = _stage_part_path(target, "build-1", "out/update.img", 100)
        resumable.write_bytes(b"active partial")
        legacy_active = target.parent / ".gms-legacy.tmp"
        legacy_active.write_bytes(b"legacy active")
        inactive = _artifact_stage_target("old_run", "update.img")
        inactive.parent.mkdir(parents=True, exist_ok=True)
        stale = inactive.parent / f"{STAGE_PART_PREFIX}old.tmp"
        stale.write_bytes(b"stale partial")
        published = inactive.parent / "update.img"
        published.write_bytes(b"keep published")
        old = time.time() - 3600
        for path in (resumable, legacy_active, stale):
            os.utime(path, (old, old))

        report = sweep_stale_artifact_staging(
            active_run_ids={"active_run"}, max_age_seconds=60,
        )

        assert report["removed_files"] == 2
        assert resumable.read_bytes() == b"active partial"
        assert not legacy_active.exists()
        assert not stale.exists()
        assert inactive.parent.exists()
        assert published.read_bytes() == b"keep published"


def test_resumed_ssh_staging_computes_inline_sha256_matching_full_payload(tmp_path):
    import hashlib

    from features.automation.executors import HttpAutomationExecutor

    payload = b"prefix-bytes-" + b"rest-of-firmware-image-bytes"
    job_id, artifact_path = "build-sha", "out/update.img"
    with patch("foundation.config.settings", replace(settings, data_root=tmp_path)):
        target = _artifact_stage_target("run_sha", "update.img")
        part = _stage_part_path(target, job_id, artifact_path, len(payload))
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(payload[:13])

        @contextmanager
        def resume_open(_job_id, _path, *, automation_run_id=None):
            yield BytesIO(payload), len(payload)

        with patch("features.build.open_build_artifact", resume_open):
            result = HttpAutomationExecutor()._stage_ssh_build_artifact(
                {"id": "run_sha", "jenkins_build_number": job_id},
                artifact_path,
            )
    assert result["success"] is True
    assert result["sha256"] == hashlib.sha256(payload).hexdigest()


def test_ssh_build_stages_artifact_before_device_lock_and_preserves_remote_path(tmp_path):
    from features.automation.executors import StubAutomationExecutor
    from features.automation.orchestrator import AutomationOrchestrator

    class PreStageExecutor(StubAutomationExecutor):
        def needs_controller_artifact_staging(self, run):
            return True

        def stage_build_artifact(self, run, *, on_progress=None):
            return {
                "success": True,
                "controller_staged_artifact": {
                    "firmware_path": str(tmp_path / "update.img"),
                    "size_bytes": 12,
                    "sha256": "a" * 64,
                    "source_artifact_path": run["artifact_path"],
                },
            }

    store = AutomationStore(tmp_path / "automation.sqlite3")
    run_data = AutomationRunCreateRequest(
        artifact_path="/sdk/out/update.img",
        devices=["ABC123"],
        test_plan={"build": {"provider": "ssh", "server_id": "srv-1"}, "flash": {"mode": "firmware"}},
    ).to_run_dict("ats_prestage")
    run_data["jenkins_build_number"] = "job-1"
    store.create_run(run_data)
    seed_run(store, "ats_prestage", status="artifact_ready", current_stage="artifact_ready")

    orch = AutomationOrchestrator(store, PreStageExecutor())
    first = orch.advance_run("ats_prestage")
    assert first["status"] == "artifact_fetching"
    second = orch.advance_run("ats_prestage")
    assert second["status"] == "waiting_device"
    # Original remote path stays intact for same-build vendor_boot checks.
    assert second["artifact_path"] == "/sdk/out/update.img"
    import json
    stored_result = json.loads(second["result_json"])
    assert stored_result["controller_staged_artifact"]["sha256"] == "a" * 64


def test_renew_claim_retries_transient_sqlite_locked_error(tmp_path):
    import sqlite3

    store, run = _flashing_run(tmp_path)
    original_connect = store._connect
    attempts = {"count": 0}

    def flaky_connect():
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise sqlite3.OperationalError("database is locked")
        return original_connect()

    with patch.object(store, "_connect", side_effect=flaky_connect):
        assert store.renew_claim(run["id"], run["lease_owner"]) is True
    assert attempts["count"] == 2
