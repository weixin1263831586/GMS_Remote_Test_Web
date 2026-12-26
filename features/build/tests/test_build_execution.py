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
from foundation.storage.database import open_write_sqlite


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


def test_open_build_artifact_allows_monotonic_sha256_seal_during_read(tmp_path: Path):
    """Background digest sealing on an unsealed artifact does not abort streaming."""
    import hashlib

    service, job = _completed_local_job(tmp_path, automation_run_id="ats_run_1")
    artifact = dict(job["artifacts"][0])
    artifact_path = artifact["path"]
    digest = hashlib.sha256(Path(artifact_path).read_bytes()).hexdigest()

    with service.open_build_artifact(
        job["id"], artifact_path, automation_run_id="ats_run_1"
    ) as (stream, size):
        assert stream.read() == b"firmware\n"
        assert size == len(b"firmware\n")
        _mutate_stored_job(
            service,
            "UPDATE build_jobs SET artifact_json = ? WHERE id = ?",
            (json.dumps([{**artifact, "sha256": digest}]), job["id"]),
        )


def test_open_build_artifact_rejects_digest_or_metadata_mutation_during_read(tmp_path: Path):
    """Changing an existing sha256 or non-digest metadata still aborts the read."""
    service, job = _completed_local_job(tmp_path, automation_run_id="ats_run_1")
    artifact = dict(job["artifacts"][0])
    artifact_path = artifact["path"]
    _mutate_stored_job(
        service,
        "UPDATE build_jobs SET artifact_json = ? WHERE id = ?",
        (json.dumps([{**artifact, "sha256": "a" * 64}]), job["id"]),
    )

    with pytest.raises(BuildArtifactConflictError, match="artifact record"), service.open_build_artifact(
        job["id"], artifact_path, automation_run_id="ats_run_1"
    ) as (stream, _size):
        assert stream.read() == b"firmware\n"
        _mutate_stored_job(
            service,
            "UPDATE build_jobs SET artifact_json = ? WHERE id = ?",
            (json.dumps([{**artifact, "sha256": "b" * 64}]), job["id"]),
        )


@pytest.mark.parametrize("keep_patch", [True, False])
def test_inplace_gerrit_build_uses_selected_workspace_and_serializes_concurrent_jobs(
    tmp_path: Path, monkeypatch, keep_patch: bool,
):
    from features.build import gerrit_workspace as gw
    from features.build import service as build_service_mod

    sdk = tmp_path / "sdk_main"
    sdk.mkdir()
    config_path = tmp_path / "build_servers.json"
    config_path.write_text(
        json.dumps(
            {
                "servers": [
                    {
                        "id": "ssh-1",
                        "backend": "ssh",
                        "host": "builder.example",
                        "username": "builder",
                        "workspace_root": str(tmp_path),
                        "gerrit_fetch_base": "ssh://gerrit.example",
                        "gerrit_patch_builds": True,
                        "max_concurrent_jobs": 2,
                    }
                ],
                "templates": [
                    {
                        "id": "rk-android-build",
                        "server_id": "ssh-1",
                        "workspace": str(sdk),
                        "command": "echo ok",
                        "timeout_sec": 30,
                        "artifact_patterns": ["rockdev/Image-*/update.img"],
                        "parameters_schema": {"workspace": {"type": "path"}},
                        "enabled": True,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    identity = {
        "schema_version": 1,
        "workspace_mode": "single_repo",
        "projects": [{
            "project": "android", "repo_path": ".",
            "base_commit": "a" * 40, "remote_sha256": "c" * 64, "remote_verified": True,
        }],
    }
    patch = {
        "change_id": "123", "patchset": "1",
        "project": "android", "branch": "main", "commit": "b" * 40,
    }
    service = BuildService(store=BuildStore(tmp_path / "build.sqlite3"), config_path=config_path)
    monkeypatch.setattr(service, "_resolve_patch_projects", lambda *args, **kwargs: identity)
    monkeypatch.setattr(service, "_check_patch_compatibility", lambda *args, **kwargs: {"status": "compatible", "patches": [{"tree": "d" * 40}]})
    monkeypatch.setattr(
        service,
        "_pin_workspace_manifest",
        lambda source_id, revision, workspace, server: {
            "source_id": "sdk-1", "workspace": workspace,
            "workspace_mode": "single_repo", "manifest_commit": "a" * 40,
        },
    )
    monkeypatch.setattr(service, "_recheck_workspace_manifest", lambda *args, **kwargs: None)
    monkeypatch.setattr("features.sdk.validate_workspace_source", lambda *args, **kwargs: None)
    monkeypatch.setattr(gw, "gerrit_fetch_base", lambda server: "ssh://gerrit.example")
    monkeypatch.setattr(build_service_mod, "gerrit_fetch_base", lambda server: "ssh://gerrit.example")
    launched: list[dict] = []

    class FakeSshBackend:
        def start(self, *, server, job_id, prepared, init_commands, timeout_sec):
            launched.append({"job_id": job_id, "prepared": prepared, "init_commands": init_commands})
            return {"session": f"sess_{job_id}", "log_path": f"{prepared.workspace}/.gms_build_logs/{job_id}.log"}

    monkeypatch.setattr(service, "_backend", lambda server: FakeSshBackend())

    job1 = service.create_job(
        {
            "server_id": "ssh-1",
            "template_id": "rk-android-build",
            "sdk_source_id": "sdk-1",
            "parameters": {"workspace": str(sdk)},
            "source_type": "automation",
            "source_key": "ats:1",
            "owner": "alice",
            "actor_id": "automation:run1",
            "automation_run_id": "run1",
        },
        gerrit_patch=patch,
        gerrit_keep_patch=keep_patch,
    )
    assert job1["status"] == "running"
    assert job1["remote_workspace"] == str(sdk)
    manifest1 = json.loads(service.store.get_job(job1["id"])["manifest_json"])
    assert manifest1["gerrit_workspace_mode"] == "in_place"
    assert manifest1["gerrit_keep_patch"] is keep_patch
    assert len(launched) == 1
    assert launched[0]["prepared"].workspace == str(sdk)
    assert bool(launched[0]["prepared"].exit_trap_commands) is (not keep_patch)

    # A second job targeting the same SDK workspace stays queued even though max_concurrent_jobs=2.
    job2 = service.create_job(
        {
            "server_id": "ssh-1",
            "template_id": "rk-android-build",
            "sdk_source_id": "sdk-1",
            "parameters": {"workspace": str(sdk)},
            "source_type": "automation",
            "source_key": "ats:2",
            "owner": "alice",
            "actor_id": "automation:run2",
            "automation_run_id": "run2",
        },
        gerrit_patch=patch,
        gerrit_keep_patch=True,
    )
    assert job2["status"] == "queued"
    assert job2["remote_workspace"] == str(sdk)
    assert service.start_queued_jobs() == 0

    running1 = service.store.get_job(job1["id"])
    service.store.update_job(
        job1["id"],
        status="completed",
        expected_status="running",
        expected_generation=running1["attempt_generation"],
        expected_token=running1["execution_token"],
    )
    assert service.start_queued_jobs() == 1
    assert service.store.get_job(job2["id"])["status"] == "running"

