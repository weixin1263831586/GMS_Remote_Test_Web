from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

import pytest

from features.build.executor import (
    BuildExecutionError,
    LocalBuildBackend,
    SshTmuxBuildBackend,
    build_command_from_template,
)
from features.build.repository import BuildStore
from features.build.service import BuildService


def test_environment_exports_before_initialization_and_rejects_shell_fragments(tmp_path):
    template = {"workspace": str(tmp_path), "command": "./build.sh",
                "init_commands": ["source build/envsetup.sh", "lunch rk-userdebug"]}
    server = {"workspace_root": str(tmp_path)}
    prepared = build_command_from_template(template, server, {"environment": {"BUILD_NUMBER": "202610"}})
    assert prepared.init_commands == [
        "export BUILD_NUMBER=202610", "source build/envsetup.sh", "lunch rk-userdebug",
    ]
    for env in ({"BUILD_NUMBER": "202610; id"}, {"PATH": "/tmp"}, {"BASH_ENV": "/tmp/a"},
                {"BUILD_NUMBER": 202610}, ["BUILD_NUMBER=202610"]):
        with pytest.raises(BuildExecutionError):
            build_command_from_template(template, server, {"environment": env})
    template["environment_schema"] = {"BUILD_LABEL": {"choices": ["a b"]}}
    assert build_command_from_template(template, server, {"environment": {"BUILD_LABEL": "a b"}}).init_commands[0] == "export BUILD_LABEL='a b'"


def terminal_job(tmp_path, *, status="failed", closed=True):
    # Local filesystem/shell stands in for the SSH transport.
    workspace = tmp_path / "sdk"
    workspace.mkdir()
    config = tmp_path / "servers.json"
    config.write_text(json.dumps({
        "servers": [{"id": "remote", "backend": "ssh", "host": "build.example",
                     "username": "builder", "workspace_root": str(workspace)}],
        "templates": [{"id": "demo", "workspace": str(workspace), "command": "false"}],
    }))
    service = BuildService(store=BuildStore(tmp_path / "build" / "build.sqlite3"), config_path=config)
    service.backends["ssh"] = LocalBuildBackend()
    job = service.create_job({"server_id": "remote", "template_id": "demo",
                              "owner": "owner", "actor_id": "owner",
                              "parameters": {"environment": {"BUILD_NUMBER": "202610"}}}, start=False)
    claimed = service.store.claim_queued_job(job["id"], server_id="remote", max_concurrent=1)
    paths = SshTmuxBuildBackend._launch_paths(job["id"], str(workspace))
    log = Path(paths["log_path"])
    log.parent.mkdir()
    contents = {"log": b"compile error\n\xff\x00", "sh": b"#!/bin/bash\nfalse\n",
                "rc": b"1\n", "done": b"2026-12-15T10:00:00+08:00\n"}
    for suffix, content in contents.items():
        if suffix != "done" or closed:
            log.with_suffix("." + suffix).write_bytes(content)
    other = log.parent / "other.log"
    other.write_text("another job")
    service.store.update_job(job["id"], expected_status="running",
                             expected_generation=claimed["attempt_generation"],
                             expected_token=claimed["execution_token"],
                             status=status, remote_session=paths["session"], remote_log_path=str(log),
                             remote_log_binding_json=json.dumps(
                                 service._log_archive._binding(service._get_server("remote"))))
    return service, job["id"], log, contents, other


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
def test_terminal_archive_keeps_exact_bytes_and_survives_restart(tmp_path, status):
    service, job_id, log, contents, other = terminal_job(tmp_path, status=status)
    result = service.poll_job(job_id)
    assert result["status"] == status
    assert result["log_archive"]["state"] == "pending"
    assert all(log.with_suffix("." + suffix).read_bytes() == data
               for suffix, data in contents.items())
    assert service.reconcile_log_archives() == 1
    result = service.get_job(job_id)
    assert result["status"] == status
    assert result["log_archive"]["state"] == "cleaned"
    assert result["parameters"]["environment"] == {"BUILD_NUMBER": "202610"}
    assert result["log_archive"]["sha256"] == hashlib.sha256(contents["log"]).hexdigest()
    assert all(not log.with_suffix("." + suffix).exists() for suffix in contents)
    assert other.read_text() == "another job"
    restarted = BuildService(store=service.store, config_path=service.config.config_path)
    page = restarted.read_log_page(job_id, include_digest=True)
    assert base64.b64decode(page["content"]) == contents["log"]
    assert page["coverage"]["source_complete"]
    archive, digest = restarted.archived_log_download(job_id)
    assert archive.read_bytes() == contents["log"]
    assert digest == hashlib.sha256(contents["log"]).hexdigest()
    assert restarted.poll_job(job_id)["log_archive"]["state"] == "cleaned"


def test_no_completion_marker_never_deletes_remote_log(tmp_path):
    service, job_id, log, contents, _ = terminal_job(tmp_path, closed=False)
    assert service.poll_job(job_id)["log_archive"]["state"] == "pending"
    assert service.reconcile_log_archives() == 0
    assert service.get_job(job_id)["log_archive"]["state"] == "pending"
    assert log.read_bytes() == contents["log"]
    with pytest.raises(BuildExecutionError):
        service.delete_job(job_id)


def test_cleanup_failure_publishes_archive_and_retries_without_copying(tmp_path, monkeypatch):
    service, job_id, log, contents, _ = terminal_job(tmp_path)
    cleanup = service._log_archive.cleanup
    def fail(*args):
        raise OSError("simulated SSH failure")
    monkeypatch.setattr(service._log_archive, "cleanup", fail)
    assert service.poll_job(job_id)["log_archive"]["state"] == "pending"
    assert service.reconcile_log_archives() == 0
    assert service.get_job(job_id)["log_archive"]["state"] == "archived"
    assert log.read_bytes() == contents["log"]
    page = service.read_log_page(job_id, include_digest=True)
    assert base64.b64decode(page["content"]) == contents["log"]
    row = service.store.get_job(job_id)
    receipt = json.loads(row["log_archive_json"])
    receipt.pop("retry_at", None)
    service.store.update_job(job_id, log_archive_json=json.dumps(receipt))
    monkeypatch.setattr(service._log_archive, "cleanup", cleanup)
    assert service.reconcile_log_archives() == 1
    assert not log.exists()


def test_failed_transfer_keeps_source(tmp_path, monkeypatch):
    service, job_id, log, contents, _ = terminal_job(tmp_path)
    def fail(*args):
        raise OSError("simulated disk full")
    monkeypatch.setattr(service._log_archive, "archive", fail)
    assert service.poll_job(job_id)["log_archive"]["state"] == "pending"
    assert service.reconcile_log_archives() == 0
    assert service.get_job(job_id)["log_archive"]["state"] == "pending"
    assert log.read_bytes() == contents["log"]


@pytest.mark.parametrize("tamper", ["completion-marker", "script-symlink", "directory-symlink"])
def test_archive_tamper_prevents_remote_cleanup(tmp_path, monkeypatch, tamper):
    service, job_id, log, contents, _ = terminal_job(tmp_path)
    cleanup = service._log_archive.cleanup

    def fail(*args):
        raise OSError("simulated SSH failure before cleanup")

    monkeypatch.setattr(service._log_archive, "cleanup", fail)
    assert service.poll_job(job_id)["log_archive"]["state"] == "pending"
    assert service.reconcile_log_archives() == 0
    assert service.get_job(job_id)["log_archive"]["state"] == "archived"
    job = service.store.get_job(job_id)
    receipt = json.loads(job["log_archive_json"])
    directory = service._log_archive._directory(job)
    if tamper == "completion-marker":
        marker = directory / "build.done"
        marker.write_bytes(b"x" * len(contents["done"]))
        with pytest.raises(BuildExecutionError):
            service.archived_log_download(job_id)
    elif tamper == "script-symlink":
        script = directory / "build.sh"
        target = tmp_path / "outside.sh"
        target.write_bytes(script.read_bytes())
        script.unlink()
        script.symlink_to(target)
    else:
        target = tmp_path / "outside-archive"
        directory.rename(target)
        directory.symlink_to(target, target_is_directory=True)
        with pytest.raises(BuildExecutionError):
            service.archived_log_download(job_id)
    server = service._get_server(job["server_id"])
    with pytest.raises(BuildExecutionError):
        cleanup(service.backends["ssh"], server, job, receipt)
    assert all(log.with_suffix("." + suffix).read_bytes() == data
               for suffix, data in contents.items())


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
def test_terminal_poll_and_cancel_never_run_archive_work(tmp_path, monkeypatch, status):
    service, job_id, log, contents, _ = terminal_job(tmp_path, status=status)

    def unexpected(*args, **kwargs):
        pytest.fail("terminal status read or cancel ran archive work")

    monkeypatch.setattr(service, "_reconcile_log_archive", unexpected)
    monkeypatch.setattr(service, "_seal_log", unexpected)
    for read in (service.poll_job, service.cancel_job, service.get_job):
        result = read(job_id)
        assert result["status"] == status
        assert result["log_archive"]["state"] == "pending"
    assert log.read_bytes() == contents["log"]


def test_running_to_terminal_poll_defers_log_io(tmp_path, monkeypatch):
    service, job_id, log, contents, _ = terminal_job(tmp_path, status="running")
    monkeypatch.setattr(service.backends["ssh"], "poll",
                        lambda **kwargs: {"status": "failed", "error": "compile error"})

    def unexpected(*args, **kwargs):
        pytest.fail("terminal transition ran log I/O")

    with monkeypatch.context() as patch:
        patch.setattr(service, "_reconcile_log_archive", unexpected)
        patch.setattr(service, "_seal_log", unexpected)
        result = service.poll_job(job_id)
        assert result["status"] == "failed"
        assert result["log_archive"]["state"] == "pending"
        assert log.read_bytes() == contents["log"]
    # A fresh service discovers the durable terminal row without a UI poll.
    restarted = BuildService(store=service.store, config_path=service.config.config_path)
    restarted.backends["ssh"] = LocalBuildBackend()
    assert restarted.reconcile_log_archives() == 1
    assert restarted.get_job(job_id)["log_archive"]["state"] == "cleaned"
    assert not log.exists()


def test_low_disk_capacity_keeps_remote_bundle_and_recovers_after_restart(tmp_path, monkeypatch):
    import shutil
    from types import SimpleNamespace

    service, job_id, log, contents, other = terminal_job(tmp_path)
    contents["log"] = b"compile output\n" * 400000
    log.write_bytes(contents["log"])
    directory = service._log_archive._directory(service.store.get_job(job_id))
    directory.mkdir(parents=True)
    partial = directory / ".build-archive-abandoned.part"
    partial.write_bytes(b"partial transfer")
    with monkeypatch.context() as patch:
        patch.setattr(shutil, "disk_usage", lambda _path: SimpleNamespace(free=0))
        assert service.reconcile_log_archives() == 0
    assert not partial.exists()
    assert service.get_job(job_id)["status"] == "failed"
    assert service.get_job(job_id)["log_archive"]["state"] == "pending"
    assert all(log.with_suffix("." + suffix).read_bytes() == data
               for suffix, data in contents.items())
    row = service.store.get_job(job_id)
    receipt = json.loads(row["log_archive_json"])
    receipt.pop("retry_at")
    service.store.update_job(job_id, log_archive_json=json.dumps(receipt))
    restarted = BuildService(store=service.store, config_path=service.config.config_path)
    restarted.backends["ssh"] = LocalBuildBackend()
    assert restarted.reconcile_log_archives() == 1
    archive, digest = restarted.archived_log_download(job_id)
    assert archive.read_bytes() == contents["log"]
    assert digest == hashlib.sha256(contents["log"]).hexdigest()
    assert not log.exists()
    assert other.read_text() == "another job"


def test_unbound_historical_log_is_preserved_without_remote_access(tmp_path, monkeypatch):
    service, job_id, log, contents, _ = terminal_job(tmp_path)
    service.store.update_job(job_id, remote_log_binding_json="")

    def unexpected(*args, **kwargs):
        pytest.fail("unbound historical log must not be opened or deleted automatically")

    monkeypatch.setattr(service._log_archive, "archive", unexpected)
    monkeypatch.setattr(service._log_archive, "cleanup", unexpected)
    monkeypatch.setattr(service, "_seal_log", unexpected)
    assert service.reconcile_log_archives() == 0
    assert service.get_job(job_id)["log_archive"]["state"] == "unsupported"
    assert all(log.with_suffix("." + suffix).read_bytes() == data
               for suffix, data in contents.items())


def test_storage_sweep_keeps_orphan_evidence_and_skips_active_job_lock(tmp_path):
    import os
    import time

    service, job_id, log, contents, _ = terminal_job(tmp_path)
    directory = service._log_archive._directory(service.store.get_job(job_id))
    directory.mkdir(parents=True)
    old = time.time() - 25 * 3600
    active_part = directory / ".build-archive-active.part"
    active_part.write_bytes(b"active")
    os.utime(active_part, (old, old))
    orphan = service._log_archive._directory({"id": "missing-job", "attempt_generation": 1})
    orphan.mkdir(parents=True)
    evidence = orphan / "build.log"
    evidence.write_bytes(contents["log"])
    part = orphan / "tmpabcdefgh"
    part.write_bytes(b"interrupted")
    os.utime(part, (old, old))
    with service._launch_lock(job_id) as acquired:
        assert acquired
        result = service.sweep_log_archive_storage()
        assert active_part.exists()
    assert result["removed_parts"] == 1
    assert result["freed_bytes"] == len(b"interrupted")
    assert result["orphan_attempts"] == 1
    assert result["orphan_bytes"] == len(contents["log"])
    assert not part.exists()
    assert evidence.read_bytes() == contents["log"]
    assert log.read_bytes() == contents["log"]
