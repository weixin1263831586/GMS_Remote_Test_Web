"""本地 Git 仓库只读 provider（local_git）。

从 :mod:`source_provider` 拆出独立模块，供同包内的 ``ssh_git`` provider
（:mod:`source_ssh_git`）复用 result_id 签名与分段读取语义而不形成循环
import；``source_provider`` 保持原有的公共导出面（re-export）。
"""

from __future__ import annotations

import hashlib
import io
import os
import subprocess
import tempfile
from typing import Any, BinaryIO

from foundation.proc.processes import run_checked_command, run_output_file
from foundation.storage.files import evidence_byte_page, sha256_stream

from .source_byte_cache import CachedBlob, byte_cache_key, source_byte_cache
from .source_git_search import grep_matches
from .source_manifest import (
    WorkspaceManifest,
    is_workspace_manifest,
    manifest_conflict,
    manifest_identity,
    manifest_token_payload,
    read_workspace_manifest,
)
from .source_provider_contract import (
    _COMMIT_RE,
    GIT_TIMEOUT_SECONDS,
    MAX_BLOB_BYTES,
    SEARCH_DEFAULT_LIMIT,
    SEARCH_MAX_LIMIT,
    ProviderConfig,
    SourceProviderError,
    _git,
    _make_signed_id,
    _safe_repo_path,
    decode_signed_id,
)


class LocalGitProvider:
    """读取指定 commit blob 的本地 Git provider。"""

    kind = "local_git"

    def __init__(self, config: ProviderConfig, secret: bytes):
        self.config = config
        self._secret = secret
        # Per-instance cache namespace token. It is an unforgeable object
        # identity, so two providers built from byte-identical configuration
        # (a reload, removal + re-registration, or a second registry) never
        # observe each other's cached blob bytes. It holds no credential and
        # keeps no reference to the provider, so the shared cache cannot pin
        # this instance.
        self._cache_token = object()

    # -------------------------------------------------------------- helpers

    def resolve_commit(self, revision: str) -> str:
        revision = str(revision or "").strip()
        if not revision:
            if self.config.default_revision:
                revision = self.config.default_revision
            else:
                raise SourceProviderError("revision 不能为空", status_code=422)
        if revision.startswith("-") or ".." in revision:
            raise SourceProviderError("revision 非法", status_code=422)
        commit = _git(self.config.repo_root, "rev-parse", "--verify", f"{revision}^{{commit}}").strip()
        if not commit:
            raise SourceProviderError("revision 无法解析为 commit", status_code=422)
        return commit

    def _verify_repo(self) -> None:
        try:
            _git(self.config.repo_root, "rev-parse", "--show-toplevel")
        except SourceProviderError as exc:
            raise SourceProviderError(
                "配置的 repo_root 不是有效 Git 仓库；请联系管理员检查 sdk_sources 配置",
                status_code=502,
            ) from exc

    def revision_metadata(self, revision: str = "") -> dict[str, Any]:
        self._verify_repo()
        commit = self.resolve_commit(revision)
        subject = _git(self.config.repo_root, "log", "-1", "--format=%s", commit).strip()
        date = _git(self.config.repo_root, "log", "-1", "--format=%cI", commit).strip()
        return {
            "source_id": self.config.source_id,
            "revision": revision or self.config.default_revision,
            "commit": commit,
            "commit_subject": subject[:200],
            "commit_date": date,
            "reproducible": True,
        }

    # -------------------------------------------------------------- search

    def search(
        self,
        revision: str,
        query: str,
        *,
        path_filter: str = "",
        limit: int = SEARCH_DEFAULT_LIMIT,
    ) -> dict[str, Any]:
        if not str(query or "").strip():
            raise SourceProviderError("query 不能为空", status_code=422)
        limit = max(1, min(int(limit or SEARCH_DEFAULT_LIMIT), SEARCH_MAX_LIMIT))
        self._verify_repo()
        commit = self.resolve_commit(revision)
        filter_value = str(path_filter or "").strip().lower()
        # 单进程 git grep 全树匹配只需数秒；逐文件 `git show` 扫描在
        # 真实 SDK 树（约 2 万文件）要分钟级，HTTP 30s 客户端必超时。
        # --fixed-strings/--ignore-case 与旧 Python 匹配的字面量、大小写
        # 不敏感语义一致；-I 跳过二进制。
        matches, scanned, limited = grep_matches(
            self.config.repo_root, commit, str(query),
            path_filter=filter_value, limit=limit, timeout=GIT_TIMEOUT_SECONDS,
        )
        for match in matches:
            match.update(source_id=self.config.source_id, commit=commit)
        return self._search_payload(commit, matches, scanned, limited)

    def _search_payload(
        self, commit: str, matches: list[dict[str, Any]], scanned: int, limited: bool
    ) -> dict[str, Any]:
        for match in matches:
            match["result_id"] = self._make_result_id(match["path"], commit)
        return {
            "source_id": self.config.source_id,
            "commit": commit,
            "reproducible": True,
            "total": len(matches),
            "scanned_files": scanned,
            "limited": bool(limited),
            "matches": matches,
        }

    def _make_result_id(self, path: str, commit: str) -> str:
        return _make_signed_id(
            {
                "source_id": self.config.source_id,
                "commit": commit,
                "path": path,
            },
            self._secret,
        )

    # --------------------------------------------------- workspace manifest

    def _manifest_git(self, repo: str, args: tuple[str, ...]) -> str:
        """Read one manifest Git object locally (read-only, no work tree read)."""
        return _git(repo, *args)

    def _manifest_is_dir(self, path: str) -> bool:
        return os.path.isdir(path)

    def workspace_manifest(self, revision: str = "", *, workspace: str = "") -> dict[str, Any]:
        """Pin a workspace checkout to an immutable manifest identity.

        Answers "which code was this workspace synced from" for a build or a
        device, and hands out a signed ``manifest_id`` that
        :meth:`verify_workspace_manifest` can later re-check. ``workspace``
        defaults to the configured ``repo_root``; a caller that names another
        checkout (a build template's directory) must already have proven that
        path belongs to this source and the same host. A source without a
        configured workspace cannot produce this evidence and fails closed.
        """
        root = str(workspace or "").strip() or str(self.config.repo_root or "").strip()
        if not root:
            raise SourceProviderError(
                "该 SDK 源没有配置工作区（repo_root），无法固定 manifest 版本", status_code=422
            )
        manifest = read_workspace_manifest(
            workspace=root,
            git=self._manifest_git,
            is_dir=self._manifest_is_dir,
            revision=revision,
            default_revision=self.config.default_revision,
        )
        payload = manifest.to_payload(source_id=self.config.source_id)
        payload["manifest_id"] = self._manifest_id(payload)
        payload["android_version"] = self.config.android_version
        return payload

    def verify_workspace_manifest(self, manifest_id: str, revision: str = "") -> dict[str, Any]:
        """Re-resolve the workspace and compare it with a signed manifest pin.

        The pin travels as an HMAC-signed token bound to this source, so it
        cannot be re-pointed at another workspace. ``revision`` is optional: the
        pinned revision label is re-resolved, which means a moved branch is
        reported as a conflict instead of silently confirming.
        """
        payload = decode_signed_id(manifest_id, self._secret)
        if not is_workspace_manifest(payload):
            raise SourceProviderError("manifest_id 不是工作区 manifest 证据", status_code=422)
        expected = manifest_identity(payload)
        if expected["source_id"] != self.config.source_id:
            raise SourceProviderError(
                f"manifest_id 不属于 source '{self.config.source_id}'", status_code=422
            )
        label = str(revision or "").strip() or expected["revision"]
        manifest: WorkspaceManifest = read_workspace_manifest(
            workspace=self.config.repo_root,
            git=self._manifest_git,
            is_dir=self._manifest_is_dir,
            revision=label,
            default_revision=self.config.default_revision,
        )
        current = manifest.to_payload(source_id=self.config.source_id)
        conflict = manifest_conflict(expected, current)
        if conflict:
            raise SourceProviderError(conflict, status_code=409)
        current["manifest_id"] = manifest_id
        current["verified"] = True
        return current

    def _manifest_id(self, payload: dict[str, Any]) -> str:
        return _make_signed_id(manifest_token_payload(payload), self._secret)

    def decode_result_id(self, result_id: str) -> dict[str, str]:
        """校验并解码自包含 result_id；任何失败都是 422，绝不返回载荷。"""
        payload = decode_signed_id(result_id, self._secret)
        if str(payload.get("source_id") or "") != self.config.source_id:
            raise SourceProviderError(
                f"result_id 不属于 source '{self.config.source_id}'", status_code=422
            )
        commit = str(payload.get("commit") or "")
        if not _COMMIT_RE.match(commit):
            raise SourceProviderError("result_id 载荷 commit 非法", status_code=422)
        return {"source_id": self.config.source_id, "commit": commit.lower(),
                "path": str(payload.get("path") or "")}

    def _blob(self, commit: str, path: str) -> bytes | None:
        try:
            completed = run_checked_command(
                ["git", "-C", self.config.repo_root, "show", f"{commit}:{path}"],
                timeout=GIT_TIMEOUT_SECONDS,
                text=False,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            return None
        if completed.code != 0:
            return None
        blob = completed.stdout_bytes
        if len(blob) > MAX_BLOB_BYTES:
            return None
        return blob

    # ---------------------------------------------------------------- read

    def _write_blob(self, commit: str, path: str, output: BinaryIO) -> None:
        argv = ["git", "-C", self.config.repo_root, "cat-file", "blob", f"{commit}:{path}"]
        try:
            completed = run_output_file(argv, output, timeout=GIT_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired as exc:
            raise SourceProviderError("SDK blob read timed out", status_code=504) from exc
        except OSError as exc:
            raise SourceProviderError("SDK blob could not be read", status_code=502) from exc
        if completed.returncode != 0:
            raise SourceProviderError("Git blob unavailable at the requested commit", status_code=404)

    def read_bytes_signed(
        self, result_id: str, *, offset: int, limit: int, expected_sha256: str = "",
        principal: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        """Byte-exact page of one commit-pinned blob.

        ``principal`` is the ``(owner_id, actor_id)`` pair the route resolved
        after its permission gate; it scopes the shared byte cache. Callers
        without a principal (SDK-internal analysis) read uncached.
        """
        decoded = self.decode_result_id(result_id)
        path = _safe_repo_path(decoded["path"])
        commit = decoded["commit"]
        cache_key = byte_cache_key(self._cache_namespace(), principal, commit, path)
        cached = source_byte_cache.get(cache_key) if cache_key is not None else None
        # A hit still has to answer the caller's checksum contract: pages of a
        # different revision must keep failing with 409.
        if cached is not None:
            if expected_sha256 and cached.sha256 != expected_sha256:
                raise SourceProviderError("SDK blob checksum differs from the prior page", status_code=409)
            page = evidence_byte_page(
                io.BytesIO(cached.data), offset=offset, limit=limit, sha256=cached.sha256,
            )
            return self._byte_read_payload(path, commit, cached.sha256, page)
        try:
            with tempfile.TemporaryFile() as output:
                self._write_blob(commit, path, output)
                output.seek(0)
                checksum = sha256_stream(output)
                if expected_sha256 and checksum != expected_sha256:
                    raise SourceProviderError("SDK blob checksum differs from the prior page", status_code=409)
                page = evidence_byte_page(output, offset=offset, limit=limit, sha256=checksum)
                # Only the whole blob is cacheable; beyond the admission cap the
                # page above is still delivered from the spool.
                total = int(page["coverage"]["total"] or 0)
                blob: bytes | None = None
                if cache_key is not None and source_byte_cache.admits(total):
                    output.seek(0)
                    blob = output.read(total)
        except OSError as exc:
            raise SourceProviderError("SDK evidence storage unavailable", status_code=503) from exc
        if blob is not None and len(blob) == total:
            source_byte_cache.store(cache_key, CachedBlob(blob, checksum))
        return self._byte_read_payload(path, commit, checksum, page)

    def _byte_read_payload(
        self, path: str, commit: str, checksum: str, page: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "source_id": self.config.source_id,
            "commit": commit,
            "reproducible": True,
            "path": path,
            "blob_sha256": checksum,
            **page,
        }

    def _cache_namespace(self) -> tuple[Any, ...]:
        """Identity of *this* provider for the shared blob-byte cache.

        The per-instance token makes the namespace exact: a reload, removal and
        re-registration, or a second provider configured identically all get a
        fresh namespace, so old bytes are unreachable. The remaining fields are
        the public routing metadata that decides which blob the provider would
        serve; credentials are deliberately absent (they are never stored in the
        process-wide cache).
        """
        config = self.config
        return (
            self._cache_token,
            self.kind,
            config.source_id,
            config.repo_root,
            config.ssh_host,
            str(config.ssh_port),
            config.ssh_username,
            "\n".join(config.repos),
            "discover" if config.discover_repos else "manifest",
        )

    def read_signed(
        self, result_id: str, *, offset: int = 0, limit: int = 400
    ) -> dict[str, Any]:
        """解码自包含 result_id 后按 commit blob 分段读取（唯一 read 入口）。"""
        decoded = self.decode_result_id(result_id)
        safe_path = _safe_repo_path(decoded["path"])
        commit = decoded["commit"]
        blob = self._blob(commit, safe_path)
        if blob is None:
            raise SourceProviderError("文件不存在或超过读取上限", status_code=404)
        blob_hash = hashlib.sha256(blob).hexdigest()
        text = blob.decode("utf-8", errors="replace")
        lines = text.splitlines()
        window = lines[offset:offset + limit]
        return {
            "source_id": self.config.source_id,
            "commit": commit,
            "reproducible": True,
            "path": safe_path,
            "blob_sha256": blob_hash,
            "total_lines": len(lines),
            "offset": offset,
            "returned_lines": len(window),
            "next_offset": offset + limit if offset + limit < len(lines) else None,
            "truncated": offset + limit < len(lines),
            "lines": [
                {"line": offset + index + 1, "text": line}
                for index, line in enumerate(window)
            ],
        }
