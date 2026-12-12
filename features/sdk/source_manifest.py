"""Pinned workspace manifests for SDK source evidence.

The source providers answer *what code says* (`rev-parse`/`grep`/`show` on one
commit). They cannot answer *what a build workspace is*, because a checked-out
AOSP tree is not one Git repository: either the checkout is a ``repo``
workspace (its ``.repo/manifests`` repository pins every child project) or a
single repository.

Both shapes are pinned to immutable Git objects here, with no filesystem
tracing of the checkout itself:

- ``repo`` workspace: the ``.repo/manifests`` commit plus the blob SHA of
  ``default.xml`` inside it. That pair identifies the manifest that says which
  projects and revisions the workspace was synced from, without copying the
  manifest text or exposing the workspace path;
- single repository: the commit plus its tree object.

Every resolution is fail-closed: an unresolvable revision, a caller-supplied
revision that resolves to a different commit than the one claimed, a missing
manifest blob or a workspace that is neither shape raises
:class:`~features.sdk.source_provider_contract.SourceProviderError` instead of
returning a partial payload. Nothing here reads tracked file content out of the
work tree, so a dirty checkout cannot change what is reported.

Transport is injected (``git`` runner plus a directory probe) so the identical
contract serves a Controller-local workspace and a remote build server reached
over the audited SSH layer.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .source_provider_contract import SourceProviderError


# `repo` keeps its manifest repository here, relative to the workspace root.
MANIFEST_DIR = ".repo/manifests"
MANIFEST_FILE = "default.xml"
WORKSPACE_MODE_REPO = "repo"
WORKSPACE_MODE_SINGLE_REPO = "single_repo"
_EVIDENCE_KIND = "workspace_manifest"

# Where the pinned checkout lives: on the Controller (``local``) or on a
# build host (``ssh``) reached over the audited SSH layer.
BINDING_KIND_LOCAL = "local"
BINDING_KIND_SSH = "ssh"

_OBJECT_RE = re.compile(r"^[0-9a-fA-F]{40}$|^[0-9a-fA-F]{64}$")
_REVISION_RE = re.compile(r"^[A-Za-z0-9_.\/@{}~^-]+$")

# (repository path, git arguments) -> stdout
GitRunner = Callable[[str, tuple[str, ...]], str]
DirProbe = Callable[[str], bool]


@dataclass(frozen=True)
class WorkspaceManifest:
    """Immutable identity of one SDK workspace.

    ``object`` is the pinned Git object that identifies a source revision:
    the manifest repository commit for a ``repo`` workspace, the tree of the
    checked-out commit for a single repository. ``manifest_blob`` is empty for a
    single repository, which has no separate manifest document.
    """

    workspace_mode: str
    revision: str
    object: str
    manifest_blob: str = ""
    manifest_path: str = ""

    def to_payload(self, *, source_id: str = "") -> dict[str, Any]:
        """Public, path-free evidence payload."""
        return {
            "evidence_kind": _EVIDENCE_KIND,
            "source_id": source_id,
            "workspace_mode": self.workspace_mode,
            "revision": self.revision,
            "manifest_commit": self.object,
            "manifest_path": self.manifest_path,
            "manifest_blob": self.manifest_blob,
            # A Git object pin does not prove the actual checkout is clean,
            # nor pin every project, local manifest and generated input.
            "reproducible": False,
            "coverage_complete": False,
        }


def manifest_identity(payload: dict[str, Any]) -> dict[str, Any]:
    """The fields that make two manifest snapshots the same workspace pin."""
    return {
        "source_id": str(payload.get("source_id") or ""),
        "workspace_mode": str(payload.get("workspace_mode") or ""),
        "manifest_commit": str(payload.get("manifest_commit") or ""),
        "manifest_blob": str(payload.get("manifest_blob") or ""),
        "revision": str(payload.get("revision") or ""),
    }


def manifest_token_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Self-describing signed payload for a workspace pin.

    The token repeats ``evidence_kind`` so a verifier can refuse an unrelated
    signed id before it compares any identity field.
    """
    return {"evidence_kind": _EVIDENCE_KIND, **manifest_identity(payload)}


def is_workspace_manifest(payload: dict[str, Any]) -> bool:
    return str(payload.get("evidence_kind") or "") == _EVIDENCE_KIND


def requested_revision(revision: str, default_revision: str) -> str:
    """Return the revision label to resolve, rejecting anything non-reproducible.

    A label is only *resolved* here; the returned manifest commit is what makes
    the result reproducible. Labels that a shell or Git would interpret
    (leading dash, revision range, whitespace) are refused before any transport
    call.
    """
    label = str(revision or "").strip() or str(default_revision or "").strip() or "HEAD"
    if not _REVISION_RE.fullmatch(label) or label.startswith("-") or ".." in label:
        raise SourceProviderError("revision 非法", status_code=422)
    return label


def _pin_object(git: GitRunner, repo: str, expression: str, *, label: str) -> str:
    """Resolve one Git expression to an immutable object id."""
    try:
        stdout = git(repo, ("rev-parse", "--verify", expression))
    except SourceProviderError as exc:
        if exc.status_code in (404, 422):
            raise SourceProviderError(
                f"{label} 无法解析为不可变 Git 对象（{exc}）", status_code=422
            ) from exc
        raise
    value = str(stdout or "").strip()
    if not _OBJECT_RE.fullmatch(value):
        raise SourceProviderError(f"{label} 未返回不可变 Git 对象", status_code=422)
    return value.lower()


def read_workspace_manifest(
    *,
    workspace: str,
    git: GitRunner,
    is_dir: DirProbe,
    revision: str = "",
    default_revision: str = "",
) -> WorkspaceManifest:
    """Pin one workspace to immutable Git objects, or fail closed.

    ``workspace`` is admin-configured (provider ``repo_root`` or a build job's
    recorded workspace), never a client-supplied path.
    """
    root = str(workspace or "").strip().rstrip("/")
    if not root.startswith("/"):
        raise SourceProviderError("SDK 工作区路径无效", status_code=422)
    label = requested_revision(revision, default_revision)
    manifests_dir = f"{root}/{MANIFEST_DIR}"
    if is_dir(manifests_dir):
        commit = _pin_object(
            git, manifests_dir, f"{label}^{{commit}}", label="manifest 仓库 revision"
        )
        blob = _pin_object(
            git, manifests_dir, f"{commit}:{MANIFEST_FILE}", label="manifest 文件"
        )
        return WorkspaceManifest(
            workspace_mode=WORKSPACE_MODE_REPO,
            revision=label,
            object=commit,
            manifest_blob=blob,
            manifest_path=MANIFEST_FILE,
        )
    commit = _pin_object(git, root, f"{label}^{{commit}}", label="SDK 工作区 revision")
    tree = _pin_object(git, root, f"{commit}^{{tree}}", label="SDK 工作区 tree")
    return WorkspaceManifest(
        workspace_mode=WORKSPACE_MODE_SINGLE_REPO,
        revision=label,
        object=commit,
        manifest_blob=tree,
    )


def manifest_conflict(expected: dict[str, Any], current: dict[str, Any]) -> str:
    """Describe how two workspace pins disagree; empty when they agree.

    The revision *label* alone is not a conflict: a floating label is expected
    to move, and the conflict is that the immutable objects it resolved to
    differ.
    """
    before = manifest_identity(expected)
    after = manifest_identity(current)
    if before["source_id"] != after["source_id"]:
        return "工作区 manifest 属于另一个 SDK 源"
    if before["workspace_mode"] != after["workspace_mode"]:
        return (
            "SDK 工作区形态已变化"
            f"（{before['workspace_mode'] or 'unknown'} → {after['workspace_mode'] or 'unknown'}）"
        )
    for field, message in (
        ("manifest_commit", "manifest 仓库 commit 已变化"),
        ("manifest_blob", "manifest 文件/工作区 tree 已变化"),
    ):
        if before[field] != after[field]:
            return f"{message}（{before[field] or 'empty'} → {after[field] or 'empty'}）"
    return ""


def workspace_binding(
    *, kind: str, workspace: str, host: str = "", port: int = 0, username: str = "",
) -> dict[str, Any]:
    """Which host and directory the pinned checkout was read from.

    The manifest objects say *what* code the workspace holds; this says *where*
    they were read, so a pin taken on one build host is never accepted for a
    job launched elsewhere. This record is internal comparison evidence: the
    path appears only as a digest and the connection identity stays inside the
    stored job. Callers that publish evidence go through
    :func:`public_workspace_binding`, which reports that a binding exists and
    its shape, never the host, account or directory.
    """
    kind = str(kind or "")
    if kind not in (BINDING_KIND_LOCAL, BINDING_KIND_SSH):
        raise SourceProviderError("未知的工作区绑定类型", status_code=422)
    root = str(workspace or "").strip()
    if not root.startswith("/"):
        raise SourceProviderError("工作区路径无效", status_code=422)
    if kind == BINDING_KIND_LOCAL:
        # Both sides of a local comparison name the same directory, so
        # symlinked or differently written paths cannot fake a conflict.
        root = os.path.realpath(root)
    else:
        root = root.rstrip("/")
    binding: dict[str, Any] = {
        "kind": kind,
        "workspace_path_sha256": hashlib.sha256(root.encode("utf-8")).hexdigest(),
    }
    if kind == BINDING_KIND_SSH:
        host = str(host or "").strip()
        port = int(port or 0)
        username = str(username or "").strip()
        if not host or port <= 0 or not username:
            raise SourceProviderError("远端工作区绑定缺少构建主机或登录账号", status_code=422)
        binding["host"] = host
        binding["port"] = port
        binding["username"] = username
    return binding


def public_workspace_binding(binding: Any) -> dict[str, Any]:
    """The publishable shape of a workspace binding.

    Build job and evidence responses may say *that* the pin was taken from a
    Controller-local checkout or from the build host, and that the workspace
    directory and connection were recorded. They must not disclose the host,
    the login account or the directory, and nothing here claims the build ran,
    compiled this tree or reached any device.
    """
    record = binding if isinstance(binding, dict) else {}
    kind = str(record.get("kind") or "")
    if kind not in (BINDING_KIND_LOCAL, BINDING_KIND_SSH):
        return {"recorded": False}
    published: dict[str, Any] = {
        "recorded": True,
        "kind": kind,
        "workspace_path_recorded": bool(record.get("workspace_path_sha256")),
    }
    if kind == BINDING_KIND_SSH:
        published["connection_recorded"] = bool(
            record.get("host") and record.get("port") and record.get("username")
        )
    return published


def workspace_binding_conflict(
    expected: dict[str, Any], current: dict[str, Any]
) -> str:
    """Describe why a recorded pin cannot describe the current build workspace.

    Empty means the same checkout on the same host. A pin recorded without a
    binding (or a workspace whose host cannot be determined now) is reported
    rather than assumed unchanged: the manifest objects alone cannot prove the
    build compiled that tree. Messages name the field that moved and never
    repeat the host, account or directory values, because a job error is shown
    to callers.
    """
    before = expected.get("workspace_binding") if isinstance(expected, dict) else None
    after = current.get("workspace_binding") if isinstance(current, dict) else None
    if not isinstance(before, dict) or not before:
        return (
            "记载的工作区 manifest 缺少工作区/主机绑定（该任务早于工作区绑定记录），"
            "无法确认构建环境；请重建该任务以记录构建环境后再启动"
        )
    if not isinstance(after, dict) or not after:
        return "当前无法确认构建工作区所属环境"
    for field, message in (
        ("kind", "工作区绑定类型已变化"),
        ("host", "构建主机已变化"),
        ("port", "构建主机端口已变化"),
        ("username", "构建主机登录账号已变化"),
        ("workspace_path_sha256", "构建工作目录已变化"),
    ):
        if str(before.get(field) or "") != str(after.get(field) or ""):
            return message
    return ""
