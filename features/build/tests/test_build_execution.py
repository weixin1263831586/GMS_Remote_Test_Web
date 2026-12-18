"""End-to-end build execution tests: local backend, concurrency, passwords."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest

from features.build.executor import BuildExecutionError
from features.build.repository import BuildStore
from features.build.service import (
    BuildArtifactConflictError,
    BuildNotFoundError,
    BuildService,
)
from foundation.database import open_write_sqlite


def test_local_build_job_completes_and_discovers_artifact(tmp_path: Path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_path = tmp_path / "build_servers.json"
    config_path.write_text(
        json.dumps(
            {
                "servers": [
                    {
                        "id": "local",
                        "backend": "local",
                        "workspace_root": str(tmp_path),
                    }
                ],
                "templates": [
                    {
                        "id": "demo",
                        "server_id": "local",
                        "workspace": str(workspace),
                        "command": "mkdir -p out && echo firmware > out/update.img && echo done",
                        "timeout_sec": 30,
                        "artifact_patterns": ["out/*.img"],
                        "parameters_schema": {},
                        "enabled": True,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    service = BuildService(
        store=BuildStore(tmp_path / "build.sqlite3"),
        config_path=config_path,
    )

    job = service.create_job({"server_id": "local", "template_id": "demo", "owner": "tester", "actor_id": "tester"})
    for _ in range(20):
        job = service.poll_job(job["id"])
        if job["status"] != "running":
            break
        time.sleep(0.2)

    assert job["status"] == "completed"
    assert job["artifacts"][0]["path"].endswith("out/update.img")
    assert "done" in service.tail_log(job["id"], lines=20)


def test_poll_excludes_stale_backup_images_from_before_the_launch(tmp_path: Path):
    """A pre-launch backup `Image-*/update.img` must not shadow the fresh image.

    A broad `Image-*/update.img` glob also matches manually kept backup
    directories such as `Image-<product>-before-keymint-fix-<date>`. The
    launch script is the freshness baseline, so only outputs written during
    this attempt are discovered and the flash stage sees exactly one
    `update.img`.
    """
    workspace = tmp_path / "workspace"
    stale_dir = workspace / "rockdev" / "Image-rk3588_a17-before-keymint-fix-20261026-163853"
    stale_dir.mkdir(parents=True)
    stale = stale_dir / "update.img"
    stale.write_bytes(b"stale backup")
    yesterday = time.time() - 86_400
    os.utime(stale, (yesterday, yesterday))

    config_path = tmp_path / "build_servers.json"
    config_path.write_text(
        json.dumps(
            {
                "servers": [
                    {
                        "id": "local",
                        "backend": "local",
                        "workspace_root": str(tmp_path),
                    }
                ],
                "templates": [
                    {
                        "id": "demo",
                        "server_id": "local",
                        "workspace": str(workspace),
                        "command": (
                            "mkdir -p rockdev/Image-rk3588_a17"
                            " && echo firmware > rockdev/Image-rk3588_a17/update.img"
                        ),
                        "timeout_sec": 30,
                        "artifact_patterns": ["rockdev/Image-*/update.img"],
                        "parameters_schema": {},
                        "enabled": True,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    service = BuildService(
        store=BuildStore(tmp_path / "build.sqlite3"),
        config_path=config_path,
    )

    job = service.create_job({"server_id": "local", "template_id": "demo", "owner": "tester", "actor_id": "tester"})
    for _ in range(20):
        job = service.poll_job(job["id"])
        if job["status"] != "running":
            break
        time.sleep(0.2)

    assert job["status"] == "completed"
    assert [item["path"] for item in job["artifacts"]] == [
        str(workspace / "rockdev" / "Image-rk3588_a17" / "update.img")
    ]


def test_poll_narrowes_image_wildcard_to_the_products_this_build_made(tmp_path: Path):
    """`Image-*` matches only the product directory this build produced.

    A build step can refresh sibling backup directories (for example a
    repack that touches `Image-<product>-before-keymint-fix-<date>`), so a
    freshness filter alone cannot separate them. The lunch result is
    authoritative in `out/target/product/<product>`, and the wildcard is
    resolved to that product's `Image-<product>` directory only.
    """
    workspace = tmp_path / "workspace"
    backup_dir = workspace / "rockdev" / "Image-rk3588_a17-before-keymint-fix-20261026-163853"
    backup_dir.mkdir(parents=True)
    (backup_dir / "update.img").write_bytes(b"stale backup")

    config_path = tmp_path / "build_servers.json"
    config_path.write_text(
        json.dumps(
            {
                "servers": [
                    {
                        "id": "local",
                        "backend": "local",
                        "workspace_root": str(tmp_path),
                    }
                ],
                "templates": [
                    {
                        "id": "demo",
                        "server_id": "local",
                        "workspace": str(workspace),
                        "command": (
                            "touch rockdev/Image-rk3588_a17-before-keymint-fix-20261026-163853/update.img"
                            " && mkdir -p out/target/product/rk3588_a17 rockdev/Image-rk3588_a17"
                            " && echo x > out/target/product/rk3588_a17/build.prop"
                            " && echo firmware > rockdev/Image-rk3588_a17/update.img"
                        ),
                        "timeout_sec": 30,
                        "artifact_patterns": ["rockdev/Image-*/update.img"],
                        "parameters_schema": {},
                        "enabled": True,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    service = BuildService(
        store=BuildStore(tmp_path / "build.sqlite3"),
        config_path=config_path,
    )

    job = service.create_job({"server_id": "local", "template_id": "demo", "owner": "tester", "actor_id": "tester"})
    for _ in range(20):
        job = service.poll_job(job["id"])
        if job["status"] != "running":
            break
        time.sleep(0.2)

    assert job["status"] == "completed"
    assert [item["path"] for item in job["artifacts"]] == [
        str(workspace / "rockdev" / "Image-rk3588_a17" / "update.img")
    ]


def test_separate_workers_start_a_queued_job_only_once(tmp_path: Path):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    config_path = tmp_path / 'build_servers.json'
    config_path.write_text(
        json.dumps({
            'servers': [{
                'id': 'local',
                'backend': 'local',
                'workspace_root': str(tmp_path),
            }],
            'templates': [{
                'id': 'demo',
                'server_id': 'local',
                'workspace': str(workspace),
                'command': 'true',
                'parameters_schema': {},
                'enabled': True,
            }],
        }),
        encoding='utf-8',
    )
    db_path = tmp_path / 'build.sqlite3'
    creator = BuildService(store=BuildStore(db_path), config_path=config_path)
    job = creator.create_job(
        {'server_id': 'local', 'template_id': 'demo', 'owner': 'tester', 'actor_id': 'tester'},
        start=False,
    )

    class CountingBackend:
        def __init__(self):
            self.calls = 0
            self.lock = threading.Lock()

        def start(self, **_kwargs):
            with self.lock:
                self.calls += 1
            return {'session': 'session', 'log_path': '/tmp/build.log'}

    backend = CountingBackend()
    services = [
        BuildService(store=BuildStore(db_path), config_path=config_path)
        for _ in range(2)
    ]
    for service in services:
        service.backends['local'] = backend
    barrier = threading.Barrier(2)

    def start(service):
        barrier.wait()
        service.start_job(job['id'])

    threads = [threading.Thread(target=start, args=(service,)) for service in services]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert backend.calls == 1
    assert creator.get_job(job['id'])['status'] == 'running'


def test_concurrent_workers_respect_server_capacity(tmp_path: Path):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    config_path = tmp_path / 'build_servers.json'
    config_path.write_text(
        json.dumps({
            'servers': [{
                'id': 'local', 'backend': 'local',
                'workspace_root': str(tmp_path), 'max_concurrent_jobs': 1,
            }],
            'templates': [{
                'id': 'demo', 'server_id': 'local',
                'workspace': str(workspace), 'command': 'true',
                'parameters_schema': {}, 'enabled': True,
            }],
        }),
        encoding='utf-8',
    )
    db_path = tmp_path / 'build.sqlite3'
    creator = BuildService(store=BuildStore(db_path), config_path=config_path)
    jobs = [
        creator.create_job({'server_id': 'local', 'template_id': 'demo', 'owner': 'tester', 'actor_id': 'tester'}, start=False)
        for _ in range(2)
    ]

    class CountingBackend:
        def __init__(self):
            self.calls = 0
            self.lock = threading.Lock()

        def start(self, **kwargs):
            with self.lock:
                self.calls += 1
            return {
                'session': kwargs['job_id'],
                'log_path': f"/tmp/{kwargs['job_id']}.log",
            }

    backend = CountingBackend()
    services = [
        BuildService(store=BuildStore(db_path), config_path=config_path)
        for _ in range(2)
    ]
    for service in services:
        service.backends['local'] = backend
    barrier = threading.Barrier(2)

    def start(index):
        barrier.wait()
        services[index].start_job(jobs[index]['id'])

    threads = [threading.Thread(target=start, args=(index,)) for index in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    statuses = [creator.get_job(job['id'])['status'] for job in jobs]
    assert backend.calls == 1
    assert sorted(statuses) == ['queued', 'running']


def test_runtime_password_is_removed_when_start_fails(tmp_path: Path):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    config_path = tmp_path / 'build_servers.json'
    config_path.write_text(
        json.dumps({
            'servers': [{
                'id': 'local', 'backend': 'local',
                'workspace_root': str(tmp_path),
            }],
            'templates': [{
                'id': 'demo', 'server_id': 'local',
                'workspace': str(workspace), 'command': 'true',
                'parameters_schema': {}, 'enabled': True,
            }],
        }),
        encoding='utf-8',
    )
    service = BuildService(
        store=BuildStore(tmp_path / 'build.sqlite3'),
        config_path=config_path,
    )

    class FailingBackend:
        @staticmethod
        def start(**_kwargs):
            raise RuntimeError('cannot connect')

    service.backends['local'] = FailingBackend()
    job = service.create_job({
        'server_id': 'local',
        'template_id': 'demo',
        'server_password': 'secret',
        'owner': 'tester', 'actor_id': 'tester',
    })

    assert job['status'] == 'failed'
    assert service._runtime_passwords.get(job['id']) == ""


def test_runtime_password_persists_encrypted_with_ttl(tmp_path: Path, monkeypatch):
    """runtime password 加密落盘 + TTL，跨进程/重启可 poll。

    进程内 dict 会因多 Uvicorn worker 或 Controller 重启而丢失，使密码
    认证的远端 tmux 构建无法再 poll/cancel。改为加密落盘（明文不落库）
    并带硬 TTL；此处验证跨实例可读、明文不落盘、pop 后清除。
    """
    from features.build.runtime_passwords import RuntimePasswordStore

    store_path = tmp_path / "runtime_passwords.json"
    first = RuntimePasswordStore(store_path)
    first.set("job-1", "s3cr3t-password")

    raw = store_path.read_text(encoding="utf-8")
    assert "s3cr3t-password" not in raw  # 明文绝不落盘
    assert oct(store_path.stat().st_mode)[-3:] == "600"

    # 另一个进程/实例（独立对象）可读到同一密码。
    second = RuntimePasswordStore(store_path)
    assert second.get("job-1") == "s3cr3t-password"

    # 过期即不可读（无解密尝试）。
    expired = RuntimePasswordStore(store_path)
    with monkeypatch.context() as clock:
        clock.setattr("features.build.runtime_passwords.time.time", lambda: 10**12)
        assert expired.get("job-1") == ""

    second.pop("job-1")
    assert RuntimePasswordStore(store_path).get("job-1") == ""


def _completed_local_job(tmp_path: Path, **request_extra) -> tuple[BuildService, dict]:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    config_path = tmp_path / "build_servers.json"
    config_path.write_text(
        json.dumps(
            {
                "servers": [
                    {
                        "id": "local",
                        "backend": "local",
                        "workspace_root": str(tmp_path),
                    }
                ],
                "templates": [
                    {
                        "id": "demo",
                        "server_id": "local",
                        "workspace": str(workspace),
                        "command": "mkdir -p out && echo firmware > out/update.img && echo done",
                        "timeout_sec": 30,
                        "artifact_patterns": ["out/*.img"],
                        "parameters_schema": {},
                        "enabled": True,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    service = BuildService(
        store=BuildStore(tmp_path / "build.sqlite3"),
        config_path=config_path,
    )
    job = service.create_job(
        {"server_id": "local", "template_id": "demo", "owner": "tester", "actor_id": "tester",
         "source_key": "test-build", **request_extra}
    )
    for _ in range(20):
        job = service.poll_job(job["id"])
        if job["status"] not in ("running", "queued"):
            break
        time.sleep(0.2)
    assert job["status"] == "completed"
    assert job["artifacts"], "demo build must discover out/update.img"
    return service, job


def test_open_build_artifact_streams_completed_job_artifact(tmp_path: Path):
    service, job = _completed_local_job(tmp_path)
    artifact_path = job["artifacts"][0]["path"]

    with service.open_build_artifact(job["id"], artifact_path) as (stream, size):
        data = stream.read()

    assert data == b"firmware\n"
    assert size == len(data)


def test_open_build_artifact_enforces_completion_ownership_and_allowlist(tmp_path: Path):
    service, job = _completed_local_job(tmp_path, automation_run_id="ats_run_1")
    artifact_path = job["artifacts"][0]["path"]

    # Job owned by another automation run must not be readable.
    with pytest.raises(BuildExecutionError, match="another automation run"), service.open_build_artifact(
        job["id"], artifact_path, automation_run_id="ats_run_2"
    ):
        pass

    # Paths the job never reported as artifacts stay unreadable even when
    # the file exists on the build server.
    with pytest.raises(BuildExecutionError, match="not part of the completed build job"), service.open_build_artifact(
        job["id"], artifact_path + ".shadow", automation_run_id="ats_run_1"
    ):
        pass

    # Owning run and listed path stream fine.
    with service.open_build_artifact(
        job["id"], artifact_path, automation_run_id="ats_run_1"
    ) as (stream, size):
        assert stream.read() == b"firmware\n"
        assert size > 0

    # Incomplete jobs expose nothing.
    queued = service.create_job(
        {"server_id": "local", "template_id": "demo", "owner": "tester", "actor_id": "tester"}, start=False
    )
    with pytest.raises(BuildExecutionError, match="not completed"), service.open_build_artifact(
        queued["id"], artifact_path
    ):
        pass

    with pytest.raises(BuildNotFoundError), service.open_build_artifact("build_missing", artifact_path):
        pass


def _mutate_stored_job(service: BuildService, sql: str, params: tuple) -> None:
    """Change a stored job the way another Controller process could mid-read."""
    connection = open_write_sqlite(service.store.db_path)
    try:
        connection.execute(sql, params)
        connection.commit()
    finally:
        connection.close()


def test_open_build_artifact_requires_the_exact_run_binding(tmp_path: Path):
    """An ATS request never opens a build no run owns; None stays internal."""
    service, job = _completed_local_job(tmp_path)
    artifact_path = job["artifacts"][0]["path"]

    with pytest.raises(
        BuildExecutionError, match="not bound to an automation run"
    ), service.open_build_artifact(
        job["id"], artifact_path, automation_run_id="ats_run_1"
    ):
        pass

    # The unbound build is still the internal, non-ATS opening.
    with service.open_build_artifact(job["id"], artifact_path) as (stream, size):
        assert stream.read() == b"firmware\n"
        assert size == len(b"firmware\n")


def test_open_build_artifact_verifies_the_registered_size(tmp_path: Path):
    """A file that grew or shrank after completion is not the built artifact."""
    service, job = _completed_local_job(tmp_path, automation_run_id="ats_run_1")
    artifact_path = Path(job["artifacts"][0]["path"])
    assert job["artifacts"][0]["size"] == len(b"firmware\n")

    artifact_path.write_bytes(b"firmware\nextra\n")
    with pytest.raises(BuildArtifactConflictError, match="recorded 9, found 15"), service.open_build_artifact(
        job["id"], str(artifact_path), automation_run_id="ats_run_1"
    ):
        pass

    artifact_path.write_bytes(b"fw")
    with pytest.raises(BuildArtifactConflictError, match="recorded"), service.open_build_artifact(
        job["id"], str(artifact_path), automation_run_id="ats_run_1"
    ):
        pass


def test_open_build_artifact_reads_a_record_without_a_registered_size(tmp_path: Path):
    """A record written before sizes were kept is read at its present size."""
    service, job = _completed_local_job(tmp_path, automation_run_id="ats_run_1")
    artifact_path = job["artifacts"][0]["path"]
    _mutate_stored_job(
        service,
        "UPDATE build_jobs SET artifact_json = ? WHERE id = ?",
        (json.dumps([{"path": artifact_path}]), job["id"]),
    )

    with service.open_build_artifact(
        job["id"], artifact_path, automation_run_id="ats_run_1"
    ) as (stream, size):
        assert stream.read() == b"firmware\n"
        assert size == len(b"firmware\n")


@pytest.mark.parametrize(
    ("sql", "match"),
    [
        (
            "UPDATE build_jobs SET attempt_generation = attempt_generation + 1 WHERE id = ?",
            "attempt generation",
        ),
        (
            "UPDATE build_jobs SET status = 'failed' WHERE id = ?",
            "left the completed state",
        ),
        (
            "UPDATE build_jobs SET automation_run_id = 'ats_other' WHERE id = ?",
            "automation run binding",
        ),
        (
            "UPDATE build_jobs SET artifact_json = '[]' WHERE id = ?",
            "artifact record",
        ),
    ],
)
def test_open_build_artifact_rejects_a_context_change_during_the_read(
    tmp_path: Path, sql: str, match: str
):
    """Bytes are only handed on while the authorizing job is unchanged."""
    service, job = _completed_local_job(tmp_path, automation_run_id="ats_run_1")
    artifact_path = job["artifacts"][0]["path"]

    with pytest.raises(BuildArtifactConflictError, match=match), service.open_build_artifact(
        job["id"], artifact_path, automation_run_id="ats_run_1"
    ) as (stream, _size):
        assert stream.read() == b"firmware\n"
        _mutate_stored_job(service, sql, (job["id"],))


def test_open_build_artifact_does_not_invent_a_generation_for_a_legacy_job(
    tmp_path: Path,
):
    """A job stored without a recorded generation still reads, and still fences."""
    service, job = _completed_local_job(tmp_path, automation_run_id="ats_run_1")
    artifact_path = job["artifacts"][0]["path"]
    # A record written before generations were kept reads as the stored value,
    # never as a generation invented in this read.
    _mutate_stored_job(
        service,
        "UPDATE build_jobs SET attempt_generation = 0 WHERE id = ?",
        (job["id"],),
    )

    with service.open_build_artifact(
        job["id"], artifact_path, automation_run_id="ats_run_1"
    ) as (stream, size):
        assert stream.read() == b"firmware\n"
        assert size == len(b"firmware\n")

    with pytest.raises(BuildArtifactConflictError, match="attempt generation"), service.open_build_artifact(
        job["id"], artifact_path, automation_run_id="ats_run_1"
    ) as (stream, _size):
        assert stream.read() == b"firmware\n"
        _mutate_stored_job(
            service,
            "UPDATE build_jobs SET attempt_generation = 1 WHERE id = ?",
            (job["id"],),
        )


def test_open_build_artifact_keeps_a_reader_error_as_its_own(tmp_path: Path):
    """A reader that fails gets its own exception, not a revalidation verdict."""
    service, job = _completed_local_job(tmp_path, automation_run_id="ats_run_1")
    artifact_path = job["artifacts"][0]["path"]

    with pytest.raises(RuntimeError, match="reader stopped"), service.open_build_artifact(
        job["id"], artifact_path, automation_run_id="ats_run_1"
    ) as (_stream, _size):
        _mutate_stored_job(
            service,
            "UPDATE build_jobs SET status = 'failed' WHERE id = ?",
            (job["id"],),
        )
        raise RuntimeError("reader stopped")

@pytest.mark.parametrize("claim_first", [False, True])
def test_queued_patch_evidence_migration_is_fenced_across_store_restart(tmp_path, claim_first):
    path = tmp_path / "build.sqlite3"
    first = BuildStore(path)
    manifest = {"gerrit_patch": {"change_id": "123", "patchset": "1"}}
    job = first.create_job({
        "id": "build_legacy", "server_id": "ssh", "template_id": "demo",
        "owner": "alice", "actor_id": "automation:run1", "status": "queued",
        "automation_run_id": "run1", "source_key": "automation-build:run1",
        "manifest_json": json.dumps(manifest),
    })
    identity = {"projects": [{"project": "android", "repo_path": "device/common"}]}
    compatibility = {"status": "compatible", "patches": []}
    restarted = BuildStore(path)
    if claim_first:
        assert restarted.claim_queued_job(job["id"], server_id="ssh", max_concurrent=1)
        with pytest.raises(ValueError, match="changed during"):
            first.migrate_queued_patch_evidence(job, identity, compatibility)
        assert json.loads(restarted.get_job(job["id"])["manifest_json"]) == manifest
    else:
        migrated = restarted.migrate_queued_patch_evidence(job, identity, compatibility)
        assert json.loads(migrated["manifest_json"]) == {
            **manifest, "project_identity": identity, "patch_compatibility": compatibility,
        }
        with pytest.raises(ValueError, match="changed during"):
            first.migrate_queued_patch_evidence(job, identity, compatibility)
        claimed = first.claim_queued_job(job["id"], server_id="ssh", max_concurrent=1)
        assert json.loads(claimed["manifest_json"])["project_identity"] == identity
        with pytest.raises(ValueError, match="immutable"):
            restarted.update_job(job["id"], manifest_json="{}")
