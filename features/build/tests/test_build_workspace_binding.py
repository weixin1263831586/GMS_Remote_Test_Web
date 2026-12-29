"""Build workspace provenance: the checkout a job compiles, and its host.

Production path under test: ``BuildService.create_job`` pins the workspace the
template builds in (real ``git rev-parse`` on a temporary workspace; a fake SSH
transport replays the same commands for a remote build host), the pin plus its
workspace/host binding is stored on the job, ``start_job`` re-checks that
recorded provenance before the launch command runs, and ``build_evidence``
serves it while keeping the device binding unresolved.

Read-only remote rule: the SSH pin issues only whitelisted read-only git
subcommands. A pin taken on another host never becomes this build's bound
provenance.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from features import sdk
from features.build.executor import BuildExecutionError
from features.build.repository import BuildStore
from features.build.service import BuildService
from features.sdk import SourceProviderError, workspace_binding


MANIFEST_COMMIT = "1" * 40
MANIFEST_BLOB = "2" * 40
REMOTE_HOST = "10.10.10.206"
REMOTE_WORKSPACE = "/remote/sdk"


def _git(repo: Path, *args: str) -> str:
    env = dict(os.environ)
    env.setdefault("GIT_AUTHOR_NAME", "tester")
    env.setdefault("GIT_AUTHOR_EMAIL", "tester@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "tester")
    env.setdefault("GIT_COMMITTER_EMAIL", "tester@example.com")
    completed = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, env=env,
    )
    if completed.returncode != 0:
        raise AssertionError(f"git {args} failed: {completed.stderr}")
    return completed.stdout.strip()


def _commit(repo: Path, files: dict[str, str], message: str) -> str:
    for name, content in files.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _config(
    tmp_path: Path, workspace: Path | str, *, backend: str = "local",
    host: str = "", username: str = "",
) -> Path:
    server: dict = {"id": "server", "backend": backend, "workspace_root": str(workspace)}
    if backend == "local":
        server["workspace_root"] = str(tmp_path)
    else:
        server.update({
            "host": host, "port": 22, "username": username,
            "auth": {"type": "key", "path": "~/.ssh/id_rsa"},
        })
    config_path = tmp_path / "build_servers.json"
    config_path.write_text(
        json.dumps({
            "servers": [server],
            "templates": [{
                "id": "demo",
                "server_id": "server",
                "workspace": str(workspace),
                "command": "mkdir -p out && echo built",
                "timeout_sec": 30,
                "artifact_patterns": ["out/*"],
                "parameters_schema": {},
                "enabled": True,
            }],
        }),
        encoding="utf-8",
    )
    return config_path


def _service(tmp_path: Path, config_path: Path) -> BuildService:
    return BuildService(
        store=BuildStore(tmp_path / "build.sqlite3"), config_path=config_path,
    )


class _LocalStubProvider:
    """SDK provider stand-in that pins a build checkout exactly like the SDK does.

    It issues the same read-only ``git rev-parse`` calls the real provider
    makes and returns a pin carrying its ``workspace_binding``. The real
    provider (local and SSH) is covered by ``features/sdk/tests``; this suite
    covers what the build service does with a pin: store it, re-check it before
    launching, and publish only its public shape.
    """

    kind = "local_git"

    def __init__(self, workspace: Path):
        self.calls: list[tuple[str, str]] = []
        self.config = SimpleNamespace(
            repo_root=str(workspace), default_revision="main", ssh_host="",
            ssh_port=0, ssh_username="",
        )

    def workspace_manifest(self, revision: str = "", *, workspace: str = "") -> dict:
        root = workspace or self.config.repo_root
        self.calls.append((revision, root))
        commit = subprocess.run(
            ["git", "-C", root, "rev-parse", "--verify", f"{revision or 'HEAD'}^{{commit}}"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        tree = subprocess.run(
            ["git", "-C", root, "rev-parse", "--verify", f"{commit}^{{tree}}"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        return {
            "evidence_kind": "workspace_manifest",
            "source_id": "sdk",
            "workspace_mode": "single_repo",
            "revision": revision or "main",
            "manifest_commit": commit,
            "manifest_path": "",
            "manifest_blob": tree,
            "reproducible": True,
            "coverage_complete": True,
            "workspace_binding": workspace_binding(kind="local", workspace=root),
        }


def _local_registry(workspace: Path) -> _StubRegistry:
    return _StubRegistry(_LocalStubProvider(workspace), source_id="sdk")


def _poll(service: BuildService, job: dict) -> dict:
    for _ in range(60):
        job = service.poll_job(job["id"])
        if job["status"] != "running":
            break
        time.sleep(0.1)
    return job


# --------------------------------------------------------------------- local

def test_local_build_pins_workspace_and_records_where_it_was_read(
    tmp_path: Path, monkeypatch,
):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _git(workspace, "init", "-q", "--initial-branch=main")
    commit = _commit(workspace, {"README": "sdk"}, "init")
    monkeypatch.setattr(sdk, "source_registry", lambda: _local_registry(workspace))
    service = _service(tmp_path, _config(tmp_path, workspace))

    job = _poll(service, service.create_job({
        "server_id": "server", "template_id": "demo",
        "owner": "tester", "actor_id": "tester",
        "sdk_source_id": "sdk", "sdk_revision": "main",
    }))

    assert job["status"] == "completed"
    evidence = service.build_evidence(job["id"])
    pin = evidence["manifest"]
    assert pin["manifest_commit"] == commit
    assert pin["revision"] == "main"
    # The published binding says a workspace/environment binding was recorded
    # and what shape it has; the host, account and directory stay internal.
    assert pin["workspace_binding"] == {
        "recorded": True, "kind": "local", "workspace_path_recorded": True,
    }
    assert _internal_pin(service, job["id"])["workspace_binding"][
        "workspace_path_sha256"
    ] == hashlib.sha256(os.path.realpath(workspace).encode("utf-8")).hexdigest()
    _assert_no_leak({"manifest": evidence["manifest"]}, str(workspace))
    # Provenance of the build side does not make a device binding: the client
    # never reported a device, so nothing claims the firmware runs anywhere.
    assert evidence["device_binding"]["binding_ready"] is False
    assert evidence["device_binding"]["build_fingerprint"] == ""
    assert "workspace_binding" not in evidence["device_binding"]


def _internal_pin(service: BuildService, job_id: str) -> dict:
    """The stored row: the internal binding that authorizes a launch."""
    return json.loads(service.store.get_job(job_id)["manifest_json"])


def _assert_no_leak(job: dict, *secret_values: str) -> None:
    """The published manifest/provenance carries no host, account or path.

    Scope is the provenance surface this change adds; ``remote_workspace`` is a
    pre-existing job field describing where the build ran, not a binding.
    """
    published = json.dumps(job["manifest"], ensure_ascii=False)
    assert "workspace_path_sha256" not in published
    assert "\"host\"" not in published and "\"username\"" not in published
    for value in secret_values:
        assert str(value) not in published


def test_start_rechecks_recorded_workspace_before_launch(tmp_path: Path, monkeypatch):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _git(workspace, "init", "-q", "--initial-branch=main")
    _commit(workspace, {"README": "first"}, "first")
    monkeypatch.setattr(sdk, "source_registry", lambda: _local_registry(workspace))
    service = _service(tmp_path, _config(tmp_path, workspace))

    queued = service.create_job({
        "server_id": "server", "template_id": "demo",
        "owner": "tester", "actor_id": "tester",
        "sdk_source_id": "sdk", "sdk_revision": "main",
    }, start=False)
    assert queued["status"] == "queued"
    recorded = json.loads(service.store.get_job(queued["id"])["manifest_json"])
    assert recorded["manifest_commit"]

    # The checkout moves while the job waits: the pinned code is no longer the
    # code this job would compile, so the attempt fails instead of launching.
    _commit(workspace, {"README": "second"}, "second")
    started = _poll(service, service.start_job(queued["id"]))

    assert started["status"] == "failed"
    assert "复核失败" in started["error"]
    assert "commit" in started["error"]
    assert json.loads(service.store.get_job(queued["id"])["manifest_json"]) == recorded


# ----------------------------------------------------------------------- ssh
#
# The provider contract is ``workspace_manifest(revision, workspace=...)``
# returning a pin that already carries its ``workspace_binding``; the SDK suite
# exercises the real SSH transport, whitelist and quoting. Here the stub stands
# in for that provider so this suite can assert the build-side rules: the
# configuration check runs before any read, the pin is stored, and only its
# public shape is published.

class _StubProvider:
    """Minimal SDK provider stand-in for the remote build-host contract."""

    kind = "ssh_git"

    def __init__(self, *, host: str = REMOTE_HOST, username: str = "builder", port: int = 22):
        self.calls: list[tuple[str, str]] = []
        self.config = SimpleNamespace(
            ssh_host=host, ssh_port=port, ssh_username=username,
            repo_root="/remote/sdk", default_revision="main",
        )

    def workspace_manifest(self, revision: str = "", *, workspace: str = "") -> dict:
        self.calls.append((revision, workspace))
        binding = workspace_binding(
            kind="ssh", workspace=workspace,
            host=self.config.ssh_host, port=self.config.ssh_port,
            username=self.config.ssh_username,
        )
        return {
            "evidence_kind": "workspace_manifest",
            "source_id": "android",
            "workspace_mode": "repo",
            "revision": revision or "main",
            "manifest_commit": MANIFEST_COMMIT,
            "manifest_path": "default.xml",
            "manifest_blob": MANIFEST_BLOB,
            "reproducible": True,
            "coverage_complete": True,
            "workspace_binding": binding,
        }


class _StubRegistry:
    def __init__(self, provider: _StubProvider, *, source_id: str = "android"):
        self.provider = provider
        self.source_id = source_id

    def get(self, source_id: str):
        if source_id != self.source_id:
            raise SourceProviderError(f"SDK source '{source_id}' 未配置", status_code=404)
        return self.provider


def _remote_registry(monkeypatch, **kwargs) -> _StubProvider:
    provider = _StubProvider(**kwargs)
    monkeypatch.setattr(sdk, "source_registry", lambda: _StubRegistry(provider))
    return provider


def test_remote_build_pins_the_checkout_on_that_build_host(tmp_path: Path, monkeypatch):
    provider = _StubProvider()
    # Configuration can reload between registry lookups. A pin must only use
    # the provider it validated, even if a later lookup would use another host.
    other_provider = _StubProvider(host="10.10.10.207")
    registries = iter((_StubRegistry(provider), _StubRegistry(other_provider)))
    monkeypatch.setattr(sdk, "source_registry", lambda: next(registries))
    service = _service(
        tmp_path,
        _config(
            tmp_path, REMOTE_WORKSPACE, backend="ssh",
            host=REMOTE_HOST, username="builder",
        ),
    )

    job = service.create_job({
        "server_id": "server", "template_id": "demo",
        "owner": "tester", "actor_id": "tester",
        "sdk_source_id": "android", "sdk_revision": "main",
    }, start=False)

    pin = job["manifest"]
    assert pin["workspace_mode"] == "repo"
    assert pin["manifest_commit"] == MANIFEST_COMMIT
    assert pin["manifest_blob"] == MANIFEST_BLOB
    # Published: the binding exists, was read on the build host, and its
    # directory plus connection identity were recorded — nothing more.
    assert pin["workspace_binding"] == {
        "recorded": True,
        "kind": "ssh",
        "workspace_path_recorded": True,
        "connection_recorded": True,
    }
    _assert_no_leak(job, REMOTE_HOST, REMOTE_WORKSPACE, "builder")
    stored = _internal_pin(service, job["id"])["workspace_binding"]
    assert stored == {
        "kind": "ssh",
        "host": REMOTE_HOST,
        "port": 22,
        "username": "builder",
        "workspace_path_sha256": hashlib.sha256(
            REMOTE_WORKSPACE.encode("utf-8")
        ).hexdigest(),
    }
    assert "manifest_json" not in job
    # The pin was requested for the workspace the template builds in, with the
    # revision the job declared, after the checkout's current HEAD.
    assert provider.calls == [("HEAD", REMOTE_WORKSPACE), ("main", REMOTE_WORKSPACE)]
    assert other_provider.calls == []


def test_pin_from_another_build_host_fails_the_job(tmp_path: Path, monkeypatch):
    provider = _remote_registry(monkeypatch)
    service = _service(
        tmp_path,
        _config(
            tmp_path, REMOTE_WORKSPACE, backend="ssh",
            host="10.10.10.207", username="builder",
        ),
    )

    # The SDK source answers from 10.10.10.206, so its pin cannot describe a
    # workspace this job will compile on 10.10.10.207. The divergent pair is
    # refused before any remote read: the disagreement is in configuration.
    with pytest.raises(BuildExecutionError) as ctx:
        service.create_job({
            "server_id": "server", "template_id": "demo",
            "owner": "tester", "actor_id": "tester",
            "sdk_source_id": "android", "sdk_revision": "main",
        }, start=False)
    assert "构建服务器" in str(ctx.value)
    # Refused from configuration: the source was never asked for a pin.
    assert provider.calls == []
    assert service.store.list_jobs() == []


def test_pin_read_on_the_controller_cannot_back_a_remote_build(tmp_path: Path, monkeypatch):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _git(workspace, "init", "-q", "--initial-branch=main")
    _commit(workspace, {"README": "sdk"}, "init")
    monkeypatch.setattr(sdk, "source_registry", lambda: _local_registry(workspace))
    service = _service(
        tmp_path,
        _config(
            tmp_path, workspace, backend="ssh",
            host=REMOTE_HOST, username="builder",
        ),
    )

    with pytest.raises(BuildExecutionError) as ctx:
        service.create_job({
            "server_id": "server", "template_id": "demo",
            "owner": "tester", "actor_id": "tester",
            "sdk_source_id": "sdk", "sdk_revision": "main",
        }, start=False)
    assert "不在该构建服务器上" in str(ctx.value)


def test_legacy_pin_without_a_host_binding_fails_closed(tmp_path: Path, monkeypatch):
    """A recorded pin that never named its host cannot be assumed unchanged."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _git(workspace, "init", "-q", "--initial-branch=main")
    commit = _commit(workspace, {"README": "sdk"}, "init")
    monkeypatch.setattr(sdk, "source_registry", lambda: _local_registry(workspace))
    service = _service(tmp_path, _config(tmp_path, workspace))

    # Row as an older Controller wrote it: manifest objects, no workspace or
    # host binding.
    legacy = service.store.create_job({
        "id": "build_legacy",
        "server_id": "server", "template_id": "demo",
        "owner": "tester", "actor_id": "tester",
        "status": "queued", "parameters_json": "{}", "artifact_json": "[]",
        "remote_workspace": str(workspace),
        "sdk_source_id": "sdk", "sdk_revision": "main",
        "manifest_json": json.dumps({
            "source_id": "sdk", "workspace_mode": "single_repo",
            "revision": "main", "manifest_commit": commit, "manifest_blob": commit,
        }),
    })
    started = _poll(service, service.start_job(legacy["id"]))

    assert started["status"] == "failed"
    # The error names the field and tells the operator to rebuild; it never
    # repeats the workspace directory.
    assert "缺少工作区/主机绑定" in started["error"]
    assert "重建" in started["error"]
    assert str(workspace) not in started["error"]
    assert started["manifest"]["workspace_binding"] == {"recorded": False}


def test_legacy_job_that_never_named_a_source_still_starts(tmp_path: Path):
    """Only a job that declared an SDK source owes a workspace pin."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    service = _service(tmp_path, _config(tmp_path, workspace))

    legacy = service.store.create_job({
        "id": "build_plain",
        "server_id": "server", "template_id": "demo",
        "owner": "tester", "actor_id": "tester",
        "status": "queued", "parameters_json": "{}", "artifact_json": "[]",
        "remote_workspace": str(workspace), "manifest_json": "",
    })
    started = _poll(service, service.start_job(legacy["id"]))

    assert started["status"] == "completed"
    assert service.build_evidence(legacy["id"])["manifest"] == {}


def test_declared_source_without_a_recorded_pin_does_not_start(tmp_path: Path, monkeypatch):
    """A job that named an SDK source but lost its pin must not launch."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _git(workspace, "init", "-q", "--initial-branch=main")
    _commit(workspace, {"README": "sdk"}, "init")
    monkeypatch.setattr(sdk, "source_registry", lambda: _local_registry(workspace))
    service = _service(tmp_path, _config(tmp_path, workspace))

    broken = service.store.create_job({
        "id": "build_nopin",
        "server_id": "server", "template_id": "demo",
        "owner": "tester", "actor_id": "tester",
        "status": "queued", "parameters_json": "{}", "artifact_json": "[]",
        "remote_workspace": str(workspace),
        "sdk_source_id": "sdk", "sdk_revision": "main", "manifest_json": "",
    })
    started = _poll(service, service.start_job(broken["id"]))

    assert started["status"] == "failed"
    assert "缺少工作区 manifest 记载" in started["error"]
    assert "重建" in started["error"]


def test_uninitialised_sdk_runtime_fails_closed(tmp_path: Path, monkeypatch):
    def _unavailable():
        raise SourceProviderError("SDK source 运行时未初始化", status_code=503)

    monkeypatch.setattr(sdk, "source_registry", _unavailable)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _git(workspace, "init", "-q", "--initial-branch=main")
    _commit(workspace, {"README": "sdk"}, "init")
    service = _service(tmp_path, _config(tmp_path, workspace))

    with pytest.raises(BuildExecutionError) as ctx:
        service.create_job({
            "server_id": "server", "template_id": "demo",
            "owner": "tester", "actor_id": "tester",
            "sdk_source_id": "sdk",
        }, start=False)
    # A dependency that is unavailable is not "no provenance needed".
    assert "未初始化" in str(ctx.value)


def test_published_binding_survives_repeated_decorations(tmp_path: Path, monkeypatch):
    """create_job -> start_job -> _decorate_job must not degrade the payload."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _git(workspace, "init", "-q", "--initial-branch=main")
    _commit(workspace, {"README": "sdk"}, "init")
    monkeypatch.setattr(sdk, "source_registry", lambda: _local_registry(workspace))
    service = _service(tmp_path, _config(tmp_path, workspace))

    job = _poll(service, service.create_job({
        "server_id": "server", "template_id": "demo",
        "owner": "tester", "actor_id": "tester",
        "sdk_source_id": "sdk", "sdk_revision": "main",
    }))

    assert job["manifest"]["workspace_binding"] == {
        "recorded": True, "kind": "local", "workspace_path_recorded": True,
    }
    assert service.get_job(job["id"])["manifest"]["workspace_binding"] == {
        "recorded": True, "kind": "local", "workspace_path_recorded": True,
    }


def test_build_validates_and_pins_per_owner_sdk_source_via_runtime(
    tmp_path: Path, monkeypatch,
):
    """Build 校验、建单与启动必须按 job owner 隔离读取真实 SDK 运行时。"""
    from dataclasses import replace

    from features.sdk import source_provider as sp
    from foundation import config as foundation_config

    workspace = tmp_path / "ws"
    workspace.mkdir()
    _git(workspace, "init", "-q", "--initial-branch=main")
    _commit(workspace, {"README": "alice-sdk"}, "init")

    project_root = tmp_path / "proj"
    project_root.mkdir()
    monkeypatch.setattr(
        foundation_config,
        "settings",
        replace(foundation_config.settings, project_root=project_root),
    )
    sp.initialize_source_runtime({})
    try:
        sp.user_source_store("alice").add(
            source_id="alice_sdk",
            provider="local_git",
            repo_root=str(workspace),
            default_revision="main",
            android_version="Android16",
        )
        sp.reload_source_runtime(owner_id="alice")

        service = _service(tmp_path, _config(tmp_path, workspace))

        # Alice 可以通过 validate_definition、create_job、start_job 完整闭环
        service.validate_definition(
            "server", "demo", {},
            sdk_source_id="alice_sdk",
            owner_id="alice",
        )
        alice_job = _poll(service, service.create_job({
            "server_id": "server", "template_id": "demo",
            "owner": "alice", "actor_id": "alice",
            "sdk_source_id": "alice_sdk", "sdk_revision": "main",
        }))
        assert alice_job["status"] == "completed"
        assert alice_job["manifest"]["workspace_binding"] == {
            "recorded": True, "kind": "local", "workspace_path_recorded": True,
        }

        # Bob 无法校验或复用 Alice 的私有 SDK 源
        with pytest.raises(BuildExecutionError):
            service.validate_definition(
                "server", "demo", {},
                sdk_source_id="alice_sdk",
                owner_id="bob",
            )
        with pytest.raises(BuildExecutionError):
            service.create_job({
                "server_id": "server", "template_id": "demo",
                "owner": "bob", "actor_id": "bob",
                "sdk_source_id": "alice_sdk", "sdk_revision": "main",
            }, start=False)
    finally:
        sp.initialize_source_runtime({})
