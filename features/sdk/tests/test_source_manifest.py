"""Workspace manifest pinning: repo workspace, single repo, and fail-closed paths.

The manifest is the bridge between "the source provider answered from commit X"
and "this build workspace really was synced from those revisions". These tests
drive the real local-Git transport against temporary repositories, so the pin is
produced by the same ``git rev-parse`` calls the production provider makes.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from features.sdk import (
    SourceProviderError,
    pin_workspace_manifest,
    verify_workspace_manifest,
)
from features.sdk.source_manifest import manifest_conflict
from features.sdk.source_provider import ProviderConfig, SourceRegistry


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


def _repo_workspace(root: Path) -> Path:
    """A ``repo`` checkout: the workspace itself is not one Git repository."""
    manifests = root / ".repo" / "manifests"
    manifests.mkdir(parents=True)
    _git(manifests, "init", "-q", "--initial-branch=main")
    _commit(manifests, {"default.xml": "<manifest><project name='a'/></manifest>"}, "pin a")
    (root / "frameworks").mkdir()
    return root


@pytest.fixture()
def registry():
    return SourceRegistry(
        [ProviderConfig(
            source_id="sdk-under-test",
            provider="local_git",
            repo_root="/placeholder",
            default_revision="main",
        )],
        b"manifest-test-secret",
    )


def test_repo_workspace_pins_manifest_commit_and_blob(tmp_path: Path):
    workspace = _repo_workspace(tmp_path / "ws")
    provider = SourceRegistry(
        [ProviderConfig(
            source_id="sdk", provider="local_git", repo_root=str(workspace),
            default_revision="main",
        )],
        b"secret",
    ).get("sdk")

    pin = provider.workspace_manifest()

    manifests = workspace / ".repo" / "manifests"
    assert pin["workspace_mode"] == "repo"
    assert pin["manifest_commit"] == _git(manifests, "rev-parse", "HEAD")
    assert pin["manifest_blob"] == _git(manifests, "rev-parse", "HEAD:default.xml")
    assert pin["manifest_path"] == "default.xml"
    assert pin["reproducible"] is False
    assert pin["coverage_complete"] is False
    # A pin is evidence, not a directory listing: no workspace path is leaked.
    assert str(workspace) not in str(pin)
    assert pin["manifest_id"].startswith("src1_")


def test_single_repo_workspace_pins_commit_and_tree(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "--initial-branch=main")
    commit = _commit(repo, {"README": "sdk"}, "init")
    provider = SourceRegistry(
        [ProviderConfig(
            source_id="sdk", provider="local_git", repo_root=str(repo),
            default_revision="main",
        )],
        b"secret",
    ).get("sdk")

    pin = provider.workspace_manifest()

    assert pin["workspace_mode"] == "single_repo"
    assert pin["manifest_commit"] == commit
    assert pin["manifest_blob"] == _git(repo, "rev-parse", f"{commit}^{{tree}}")


def test_build_workspace_pin_rejects_other_checkout_and_wrong_head(tmp_path: Path, monkeypatch):
    from features import sdk

    repo = tmp_path / "source"
    repo.mkdir()
    _git(repo, "init", "-q", "--initial-branch=main")
    older = _commit(repo, {"README": "older"}, "older")
    head = _commit(repo, {"README": "newer"}, "newer")
    registry = SourceRegistry(
        [ProviderConfig(source_id="sdk", provider="local_git", repo_root=str(repo))],
        b"secret",
    )
    monkeypatch.setattr(sdk, "source_registry", lambda: registry)
    with pytest.raises(SourceProviderError, match="工作目录"):
        sdk.pin_workspace_manifest("sdk", workspace=str(tmp_path))
    with pytest.raises(SourceProviderError, match="commit"):
        sdk.pin_workspace_manifest("sdk", older, workspace=str(repo))
    assert sdk.pin_workspace_manifest("sdk", head, workspace=str(repo))["manifest_commit"] == head


def test_verify_reports_a_moved_manifest_as_conflict(tmp_path: Path):
    workspace = _repo_workspace(tmp_path / "ws")
    provider = SourceRegistry(
        [ProviderConfig(
            source_id="sdk", provider="local_git", repo_root=str(workspace),
            default_revision="main",
        )],
        b"secret",
    ).get("sdk")
    pin = provider.workspace_manifest()

    manifests = workspace / ".repo" / "manifests"
    _commit(manifests, {"default.xml": "<manifest><project name='b'/></manifest>"}, "pin b")

    # The floating label still resolves, so only the immutable objects differ.
    with pytest.raises(SourceProviderError) as ctx:
        provider.verify_workspace_manifest(pin["manifest_id"])
    assert ctx.value.status_code == 409
    assert "manifest" in str(ctx.value)


def test_verify_accepts_a_matching_pin(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "--initial-branch=main")
    _commit(repo, {"README": "sdk"}, "init")
    provider = SourceRegistry(
        [ProviderConfig(
            source_id="sdk", provider="local_git", repo_root=str(repo),
            default_revision="main",
        )],
        b"secret",
    ).get("sdk")

    pin = provider.workspace_manifest()
    verified = provider.verify_workspace_manifest(pin["manifest_id"], "main")

    assert verified["verified"] is True
    assert verified["manifest_commit"] == pin["manifest_commit"]
    assert verified["manifest_blob"] == pin["manifest_blob"]


def test_pin_is_bound_to_its_own_source(tmp_path: Path):
    first = tmp_path / "a"
    second = tmp_path / "b"
    for root in (first, second):
        root.mkdir()
        _git(root, "init", "-q", "--initial-branch=main")
        _commit(root, {"README": "sdk"}, "init")
    secret = b"secret"
    one = SourceRegistry(
        [ProviderConfig(source_id="one", provider="local_git", repo_root=str(first),
                        default_revision="main")],
        secret,
    ).get("one")
    two = SourceRegistry(
        [ProviderConfig(source_id="two", provider="local_git", repo_root=str(second),
                        default_revision="main")],
        secret,
    ).get("two")
    pin = one.workspace_manifest()

    with pytest.raises(SourceProviderError) as ctx:
        two.verify_workspace_manifest(pin["manifest_id"])
    assert ctx.value.status_code == 422
    assert pin["manifest_id"] != two.workspace_manifest()["manifest_id"]


def test_workspace_without_git_fails_closed(tmp_path: Path):
    workspace = tmp_path / "plain"
    workspace.mkdir()
    provider = SourceRegistry(
        [ProviderConfig(
            source_id="sdk", provider="local_git", repo_root=str(workspace),
            default_revision="main",
        )],
        b"secret",
    ).get("sdk")

    with pytest.raises(SourceProviderError) as ctx:
        provider.workspace_manifest()
    assert ctx.value.status_code == 422


def test_revision_labels_that_cannot_be_pinned_are_rejected(tmp_path: Path):
    workspace = _repo_workspace(tmp_path / "ws")
    provider = SourceRegistry(
        [ProviderConfig(
            source_id="sdk", provider="local_git", repo_root=str(workspace),
            default_revision="main",
        )],
        b"secret",
    ).get("sdk")

    for label in ("main..HEAD", "-main", "main --output=/tmp/x"):
        with pytest.raises(SourceProviderError) as ctx:
            provider.workspace_manifest(label)
        assert ctx.value.status_code == 422


def test_missing_manifest_blob_fails_closed(tmp_path: Path):
    manifests = tmp_path / "ws" / ".repo" / "manifests"
    manifests.mkdir(parents=True)
    _git(manifests, "init", "-q", "--initial-branch=main")
    _commit(manifests, {"other.xml": "<manifest/>"}, "no default.xml")
    provider = SourceRegistry(
        [ProviderConfig(
            source_id="sdk", provider="local_git", repo_root=str(tmp_path / "ws"),
            default_revision="main",
        )],
        b"secret",
    ).get("sdk")

    with pytest.raises(SourceProviderError) as ctx:
        provider.workspace_manifest()
    assert ctx.value.status_code == 422


def test_public_surface_needs_an_initialised_runtime():
    # The cross-feature surface must not invent an empty registry: an
    # uninitialised process is a deployment error, not "no manifest".
    with pytest.raises(SourceProviderError) as ctx:
        pin_workspace_manifest("sdk")
    assert ctx.value.status_code == 503
    with pytest.raises(SourceProviderError) as ctx:
        verify_workspace_manifest("src1_abcdefgh_0123456789abcdef")


def test_conflict_names_the_field_that_moved():
    base = {
        "source_id": "sdk", "workspace_mode": "repo",
        "manifest_commit": "a" * 40, "manifest_blob": "b" * 40, "revision": "main",
    }
    assert manifest_conflict(base, dict(base)) == ""
    assert "commit" in manifest_conflict(base, {**base, "manifest_commit": "c" * 40})
    assert "tree" in manifest_conflict(base, {**base, "manifest_blob": "d" * 40})
    assert "形态" in manifest_conflict(base, {**base, "workspace_mode": "single_repo"})
    # A moving label alone is not a conflict; the objects it resolved to are.
    assert manifest_conflict(base, {**base, "revision": "HEAD"}) == ""
