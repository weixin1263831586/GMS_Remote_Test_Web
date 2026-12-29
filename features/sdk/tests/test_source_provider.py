"""SDK local_git provider 测试。

用临时 git 仓库验证：
- revision 解析为 commit，read 返回解析后 commit 和 blob 哈希；
- 同一 symbol 在两个 revision 有差异时，各自返回正确内容；
- 未配置 source 404；symlink/路径逃逸/`.git` 被拒绝；result_id 签名校验。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import unittest
import unittest.mock
from pathlib import Path
from tempfile import TemporaryDirectory

from features.sdk.source_provider import (
    CodesearchProvider,
    ProviderConfig,
    SourceProviderError,
    SourceRegistry,
    load_provider_configs,
)


def _run_git(repo: Path, *args: str) -> str:
    env = dict(os.environ)
    env.setdefault("GIT_AUTHOR_NAME", "tester")
    env.setdefault("GIT_AUTHOR_EMAIL", "tester@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "tester")
    env.setdefault("GIT_COMMITTER_EMAIL", "tester@example.com")
    completed = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=env,
    )
    if completed.returncode != 0:
        raise AssertionError(f"git {args} failed: {completed.stderr}")
    return completed.stdout.strip()


class LocalGitProviderTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.repo = self.root / "sdk-repo"
        self.repo.mkdir(parents=True)
        _run_git(self.repo, "init", "-q", "--initial-branch=main")
        source_dir = self.repo / "framework" / "base"
        source_dir.mkdir(parents=True)
        (source_dir / "Service.java").write_text(
            "class Service {\n  void run() { /* v1 */ }\n}\n",
            encoding="utf-8",
        )
        _run_git(self.repo, "add", ".")
        _run_git(self.repo, "commit", "-q", "-m", "v1")
        self.commit_v1 = _run_git(self.repo, "rev-parse", "HEAD")
        (source_dir / "Service.java").write_text(
            "class Service {\n  void run() { /* v2 fixed */ }\n}\n",
            encoding="utf-8",
        )
        _run_git(self.repo, "add", ".")
        _run_git(self.repo, "commit", "-q", "-m", "v2")
        self.commit_v2 = _run_git(self.repo, "rev-parse", "HEAD")

        self.registry = SourceRegistry(
            [ProviderConfig(
                source_id="android-test",
                provider="local_git",
                repo_root=str(self.repo),
                default_revision="main",
            )],
            b"test-secret",
        )
        self.provider = self.registry.get("android-test")

    def tearDown(self):
        self.directory.cleanup()

    def test_unconfigured_source_404(self):
        with self.assertRaises(SourceProviderError) as ctx:
            self.registry.get("nope")
        self.assertEqual(ctx.exception.status_code, 404)

    def test_revision_resolves_to_commit(self):
        metadata = self.provider.revision_metadata("main")
        self.assertEqual(metadata["commit"], self.commit_v2)
        metadata_v1 = self.provider.revision_metadata(self.commit_v1[:8])
        self.assertEqual(metadata_v1["commit"], self.commit_v1)

    def test_revision_rejects_unknown(self):
        with self.assertRaises(SourceProviderError) as ctx:
            self.provider.resolve_commit("definitely-not-a-ref")
        self.assertEqual(ctx.exception.status_code, 422)

    def test_search_and_read_bound_to_revision(self):
        result_v1 = self.provider.search(self.commit_v1, "v1")
        self.assertEqual(result_v1["commit"], self.commit_v1)
        self.assertEqual(len(result_v1["matches"]), 1)
        match = result_v1["matches"][0]
        self.assertEqual(match["path"], "framework/base/Service.java")
        self.assertEqual(match["line"], 2)

        result_v2 = self.provider.search(self.commit_v1, "v2 fixed")
        self.assertEqual(result_v2["total"], 0)
        result_v2_hit = self.provider.search("main", "v2 fixed")
        self.assertEqual(result_v2_hit["total"], 1)

        # read 只接受对应 commit 的 result_id（不再要求 path/commit 参数）
        read_v1 = self.provider.read_signed(
            match["result_id"], offset=0, limit=10
        )
        self.assertEqual(read_v1["commit"], self.commit_v1)
        self.assertEqual(read_v1["path"], "framework/base/Service.java")
        self.assertIn("v1", read_v1["lines"][1]["text"])
        self.assertTrue(read_v1["blob_sha256"])
        self.assertEqual(read_v1["total_lines"], 3)

        # result_id 绑定对应 commit，篡改签名载荷必须被拒绝。
        with self.assertRaises(SourceProviderError):
            self.provider.read_signed(
                match["result_id"].replace(match["result_id"][-4:], "0000"),
                offset=0, limit=10,
            )

    def test_result_id_is_self_describing_opaque(self):
        result = self.provider.search(self.commit_v1, "v1")
        match = result["matches"][0]
        # result_id 不泄漏路径明文
        self.assertNotIn("Service.java", match["result_id"])
        # registry 层：跨 provider 读取只凭 result_id
        read = self.registry.read_signed(match["result_id"], offset=0, limit=10)
        self.assertEqual(read["source_id"], "android-test")
        self.assertEqual(read["commit"], self.commit_v1)

    def test_byte_pages_reconstruct_large_git_blob_and_check_revision_hash(self):
        path = "large.log"
        line = "完整日志\r\n".encode()
        # Larger than both the legacy blob cap and one SSH executor capture.
        original = line * (1024 * 1024) + b"\x00\xfffinal-without-newline"
        (self.repo / path).write_bytes(original)
        _run_git(self.repo, "add", path)
        _run_git(self.repo, "commit", "-q", "-m", "large evidence")
        commit = _run_git(self.repo, "rev-parse", "HEAD")
        result_id = self.provider._make_result_id(path, commit)
        checksum = hashlib.sha256(original).hexdigest()

        chunks = []
        offset = 0
        while offset is not None:
            page = self.registry.read_signed(
                result_id, unit="bytes", offset=offset, limit=262144, expected_sha256=checksum,
            )
            coverage = page["coverage"]
            assert page["blob_sha256"] == checksum
            assert page["commit"] == commit
            assert coverage["start"] == offset
            assert coverage["total"] == len(original)
            assert coverage["source_complete"]
            assert not coverage["response_complete"]
            chunks.append(base64.b64decode(page["content"], validate=True))
            offset = coverage["next_offset"]
        assert b"".join(chunks) == original

        with self.assertRaises(SourceProviderError) as conflict:
            self.registry.read_signed(result_id, unit="bytes", expected_sha256="0" * 64)
        assert conflict.exception.status_code == 409

    def test_result_id_rejects_foreign_source(self):
        from features.sdk.source_provider import ProviderConfig, SourceRegistry

        other = SourceRegistry(
            [ProviderConfig(
                source_id="other-source",
                provider="local_git",
                repo_root=str(self.repo),
            )],
            b"test-secret",
        )
        result = self.provider.search(self.commit_v1, "v1")
        with self.assertRaises(SourceProviderError):
            other.read_signed(result["matches"][0]["result_id"])

    def test_read_rejects_git_internals(self):
        result = self.provider.search(self.commit_v1, "v1")
        # 构造一个指向 .git/config 的伪造 result_id：先造正牌再看防线。
        # .git 路径在签发时不会被拒绝，但读取时会被拒绝。
        forged = self.provider._make_result_id(".git/config", self.commit_v1)
        with self.assertRaises(SourceProviderError) as ctx:
            self.provider.read_signed(forged)
        self.assertEqual(ctx.exception.status_code, 422)
        # 正牌 result_id 不受影响
        self.provider.read_signed(result["matches"][0]["result_id"])

    def test_byte_pages_reuse_one_transfer_per_principal(self):
        """Paging a blob touches Git once; another principal loads its own copy."""
        import base64

        from features.sdk import source_local_git as module
        from features.sdk.source_byte_cache import source_byte_cache

        source_byte_cache.clear()
        self.addCleanup(source_byte_cache.clear)
        result_id = self.provider._make_result_id(
            "framework/base/Service.java", self.commit_v1
        )
        calls: list[str] = []
        original = module.LocalGitProvider._write_blob

        def counting(provider, commit, path, output):
            calls.append(path)
            return original(provider, commit, path, output)

        principal = ("owner-a", "actor-a")
        with unittest.mock.patch.object(module.LocalGitProvider, "_write_blob", counting):
            pages = [
                self.registry.read_signed(
                    result_id, unit="bytes", offset=offset, limit=8, principal=principal,
                )
                for offset in (0, 8, 16)
            ]
            other_owner = self.registry.read_signed(
                result_id, unit="bytes", offset=0, limit=8,
                principal=("owner-b", "actor-a"),
            )
            internal = self.registry.read_signed(result_id, unit="bytes", offset=0, limit=8)

        self.assertEqual(len(calls), 3)  # one paged load, one other owner, one uncached
        self.assertEqual({page["blob_sha256"] for page in pages}, {pages[0]["blob_sha256"]})
        self.assertEqual(other_owner["blob_sha256"], pages[0]["blob_sha256"])
        self.assertEqual(internal["blob_sha256"], pages[0]["blob_sha256"])
        self.assertEqual(
            b"".join(base64.b64decode(page["content"]) for page in pages),
            b"class Service {\n  void run() { /* v1 */ }\n}\n"[:24],
        )

        # A checksum from another revision keeps failing 409 even on a hit.
        with self.assertRaises(SourceProviderError) as conflict:
            self.registry.read_signed(
                result_id, unit="bytes", offset=0, limit=8,
                expected_sha256="0" * 64, principal=principal,
            )
        self.assertEqual(conflict.exception.status_code, 409)

    def test_byte_cache_is_partitioned_by_provider_instance(self):
        """A reload/re-registration with identical public config must reload bytes."""
        from features.sdk.source_byte_cache import source_byte_cache

        source_byte_cache.clear()
        self.addCleanup(source_byte_cache.clear)
        result_id = self.provider._make_result_id(
            "framework/base/Service.java", self.commit_v1
        )
        principal = ("owner-a", "actor-a")
        first = self.registry.read_signed(
            result_id, unit="bytes", offset=0, limit=8, principal=principal,
        )
        self.assertTrue(source_byte_cache.total_bytes())

        # Same source id, same repository root, same credentials: only the
        # provider instance differs. That is still a different servable source.
        rebuilt = SourceRegistry(
            [ProviderConfig(
                source_id="android-test",
                provider="local_git",
                repo_root=str(self.repo),
                default_revision="main",
            )],
            b"test-secret",
        )
        changed = rebuilt.get("android-test")
        self.assertNotEqual(
            changed._cache_namespace(), self.provider._cache_namespace()
        )
        self.assertEqual(
            changed._cache_namespace()[1:], self.provider._cache_namespace()[1:]
        )
        reloaded = rebuilt.read_signed(
            result_id, unit="bytes", offset=0, limit=8, principal=principal,
        )
        self.assertEqual(reloaded["blob_sha256"], first["blob_sha256"])
        self.assertEqual(reloaded["commit"], self.commit_v1)

        # The namespace carries no credential and no provider reference, so the
        # process-wide cache cannot pin an instance or leak a secret.
        namespace = changed._cache_namespace()
        self.assertNotIn(id(changed), namespace)
        for item in namespace[1:]:
            self.assertIsInstance(item, str)
        self.assertNotIn("test-secret", repr(namespace))

    def test_byte_cache_stays_within_its_gross_byte_budget(self):
        from features.sdk.source_byte_cache import (
            CachedBlob,
            SourceByteCache,
            byte_cache_key,
        )

        cache = SourceByteCache(max_entry_bytes=32, max_total_bytes=64, max_entries=8)
        key = lambda index: byte_cache_key(("ns",), ("owner", "actor"), "c" * 40, f"f{index}")  # noqa: E731
        for index in range(5):
            cache.store(key(index), CachedBlob(b"x" * 32, "sha"))
        self.assertLessEqual(cache.total_bytes(), 64)
        self.assertIsNone(cache.get(key(0)))  # oldest reservation was evicted
        self.assertIsNotNone(cache.get(key(4)))
        # Beyond the per-entry admission cap nothing is stored at all.
        cache.store(byte_cache_key(("ns",), ("owner", "actor"), "c" * 40, "big"),
                    CachedBlob(b"y" * 33, "sha"))
        self.assertIsNone(cache.get(byte_cache_key(("ns",), ("owner", "actor"), "c" * 40, "big")))

    def test_byte_cache_respects_total_budget_and_access_order(self):
        from features.sdk.source_byte_cache import CachedBlob, SourceByteCache

        cache = SourceByteCache(max_entry_bytes=64, max_total_bytes=32, max_entries=8)
        blob = CachedBlob(b"x" * 16, "sha")
        cache.store(("oversized",), CachedBlob(b"x" * 33, "sha"))
        self.assertIsNone(cache.get(("oversized",)))
        self.assertEqual(cache.total_bytes(), 0)
        cache.store(("a",), blob)
        cache.store(("b",), blob)
        self.assertIsNotNone(cache.get(("a",)))
        cache.store(("c",), blob)
        self.assertIsNone(cache.get(("b",)))
        self.assertIsNotNone(cache.get(("a",)))
        self.assertIsNotNone(cache.get(("c",)))
        self.assertEqual(cache.total_bytes(), 32)

    def test_byte_cache_key_requires_a_principal(self):
        from features.sdk.source_byte_cache import byte_cache_key

        self.assertIsNone(byte_cache_key(("ns",), None, "c" * 40, "f"))
        self.assertIsNone(byte_cache_key(("ns",), ("", "actor"), "c" * 40, "f"))
        self.assertIsNone(byte_cache_key(("ns",), ("owner", ""), "c" * 40, "f"))
        self.assertIsNotNone(byte_cache_key(("ns",), ("owner", "actor"), "c" * 40, "f"))

    def test_read_rejects_tampered_result_id(self):
        with self.assertRaises(SourceProviderError) as ctx:
            self.provider.read_signed("src_tampered")
        self.assertEqual(ctx.exception.status_code, 422)

    def test_search_path_filter(self):
        result = self.provider.search("main", "Service", path_filter="no/such/dir")
        self.assertEqual(result["total"], 0)
        result = self.provider.search("main", "Service", path_filter="framework")
        self.assertEqual(result["total"], 1)

    def test_search_preserves_special_filenames_and_signed_reads(self):
        names = ["vendor:chip.c", "tab\tfile.c", "new\nline.c", "中文.c"]
        for name in names:
            (self.repo / "framework" / name).write_text("special_filename_marker\n", encoding="utf-8")
        _run_git(self.repo, "add", ".")
        _run_git(self.repo, "commit", "-q", "-m", "special filenames")
        result = self.provider.search("main", "special_filename_marker")
        self.assertEqual({item["path"] for item in result["matches"]}, {"framework/" + n for n in names})
        for match in result["matches"]:
            self.assertEqual(match["line"], 1)
            read = self.provider.read_signed(match["result_id"])
            self.assertEqual(read["lines"][0]["text"], "special_filename_marker")


class SdkReadByteCacheApiTests(unittest.TestCase):
    """The read route partitions the shared byte cache by its resolved principal."""

    def setUp(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from features.auth import CurrentUser
        from features.sdk import source_api, source_provider
        from features.sdk.source_byte_cache import source_byte_cache

        source_byte_cache.clear()
        self.addCleanup(source_byte_cache.clear)
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.repo = Path(self.directory.name)
        _run_git(self.repo, "init", "-q", "--initial-branch=main")
        (self.repo / "evidence.log").write_text("line one\nline two\nline three\n", encoding="utf-8")
        _run_git(self.repo, "add", ".")
        _run_git(self.repo, "commit", "-q", "-m", "evidence")
        self.commit = _run_git(self.repo, "rev-parse", "HEAD")

        source_provider.configure_source_registry(
            [ProviderConfig(source_id="api-src", provider="local_git", repo_root=str(self.repo))],
            b"test",
        )
        self.result_id = source_provider.source_registry().get("api-src")._make_result_id(
            "evidence.log", self.commit
        )

        app = FastAPI()

        @app.middleware("http")
        async def authenticate(request, call_next):
            scopes = request.headers.get("x-test-scopes", "sdk.read")
            request.state.current_user = CurrentUser(
                id=request.headers.get("x-test-actor", "agent:token-1"),
                username="owner",
                role="agent_service",
                extra_permissions=frozenset(scopes.split(",")),
                resource_owner_id=request.headers.get("x-test-owner", "owner-a"),
            )
            request.state.auth_method = "session"
            return await call_next(request)

        app.include_router(source_api.router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def _read(self, offset: int, headers: dict | None = None):
        return self.client.get(
            "/api/sdk/read",
            params={"result_id": self.result_id, "unit": "bytes", "offset": offset, "limit": 8},
            headers=headers or {},
        )

    def test_unscoped_caller_gets_no_page_and_touches_no_cache(self):
        from features.sdk.source_byte_cache import source_byte_cache

        response = self._read(0, {"x-test-scopes": "devices.read"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(source_byte_cache.total_bytes(), 0)

    def test_pages_share_one_transfer_within_a_principal(self):
        from features.sdk import source_local_git as module

        calls: list[str] = []
        original = module.LocalGitProvider._write_blob

        def counting(provider, commit, path, output):
            calls.append(path)
            return original(provider, commit, path, output)

        with unittest.mock.patch.object(module.LocalGitProvider, "_write_blob", counting):
            first = self._read(0)
            second = self._read(8)
            same_principal = self._read(16)
            other_owner = self._read(0, {"x-test-owner": "owner-b"})
            other_token = self._read(0, {"x-test-actor": "agent:token-2"})

        for response in (first, second, same_principal, other_owner, other_token):
            self.assertEqual(response.status_code, 200)
        self.assertEqual(len(calls), 3)  # paged pair + other owner + other token
        self.assertEqual(
            {response.json()["data"]["blob_sha256"]
             for response in (first, second, same_principal, other_owner, other_token)},
            {first.json()["data"]["blob_sha256"]},
        )


class SdkApiTests(unittest.TestCase):
    """source_api HTTP 层：scope 与未配置 provider 的降级。"""

    def setUp(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from features.auth import CurrentUser
        from features.sdk import source_api, source_provider

        source_provider.configure_source_registry(
            [
                ProviderConfig(
                    source_id="android-test",
                    provider="local_git",
                    repo_root="/nonexistent",
                )
            ],
            b"test",
        )
        app = FastAPI()

        @app.middleware("http")
        async def authenticate(request, call_next):
            role = request.headers.get("x-test-role", "agent")
            scopes = request.headers.get("x-test-scopes", "sdk.read")
            extra = frozenset(scopes.split(",")) if role == "agent" else frozenset()
            request.state.current_user = CurrentUser(
                id="agent:token-1" if role == "agent" else "owner",
                username="owner",
                role=role if role != "agent" else "agent_service",
                resource_owner_id="owner",
                extra_permissions=extra,
            )
            request.state.auth_method = "session"
            return await call_next(request)

        app.include_router(source_api.router)
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()

    def test_requires_scope(self):
        response = self.client.get(
            "/api/sdk/sources", headers={"x-test-scopes": "devices.read"}
        )
        self.assertEqual(response.status_code, 403)

    def test_lists_sources_without_repo_root(self):
        response = self.client.get("/api/sdk/sources", headers={})
        self.assertEqual(response.status_code, 200)
        sources = response.json()["data"]["sources"]
        self.assertEqual(sources[0]["source_id"], "android-test")
        self.assertNotIn("repo_root", sources[0])
        self.assertEqual(sources[0]["repo_root_exposed"], False)

    def test_search_reports_invalid_repo_as_502(self):
        response = self.client.get(
            "/api/sdk/search",
            params={"source": "android-test", "revision": "main", "query": "x"},
            headers={},
        )
        self.assertEqual(response.status_code, 502)

    def test_exact_search_checks_scope_and_rejects_a_provider_without_repo_scoping(self):
        params = {
            "source": "android-test", "revision": "main", "query": "x",
            "path": "frameworks/base/Test.java", "repo_scope": "frameworks/base",
        }
        url = "/api/sdk/search/exact"
        self.assertEqual(self.client.get(url, params=params, headers={"x-test-scopes": "devices.read"}).status_code, 403)
        response = self.client.get(url, params=params)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["code"], "INVALID_SEMANTICS")




class CodesearchProviderTests(unittest.TestCase):
    """codesearch（OpenGrok /api/v1）provider：本地 HTTP 桩验证契约。"""

    def setUp(self):
        from features.sdk.source_provider import CodesearchProvider

        self.provider = CodesearchProvider(
            ProviderConfig(
                source_id="rk-aosp17",
                provider="codesearch",
                base_url="https://codesearch.example.test/source",
                project="Android17",
                token="token-xyz",
                default_revision="r38",
            ),
            b"test-secret",
        )

    @staticmethod
    def _search_payload():
        return {
            "time": 15,
            "resultCount": 28,
            "results": {
                "/Android17/external/ltp/testcases/kernel/syscalls/listmount/listmount04.c": [
                    {"line": "<b>TFAIL</b>: invalid spare", "lineNumber": "130",
                     "tag": None},
                    {"line": "another hit", "lineNumber": "131", "tag": None},
                ],
                "/Android17/fs/namespace.c": [
                    {"line": "case <b>EBADF</b>:", "lineNumber": "5000",
                     "tag": None},
                ],
            },
        }

    def test_revision_metadata_has_no_commit(self):
        metadata = self.provider.revision_metadata("")
        self.assertEqual(metadata["revision"], "r38")
        self.assertEqual(metadata["commit"], "")
        with self.assertRaises(SourceProviderError):
            CodesearchProvider(
                ProviderConfig(
                    source_id="s", provider="codesearch",
                    base_url="https://x", project="P", token="t",
                ),
                b"k",
            ).revision_metadata("")

    def test_search_parses_results_and_signs_ids(self):
        captured = {}

        def fake_request(path, params):
            captured["path"] = path
            captured["params"] = params
            return json.dumps(self._search_payload()).encode()

        with unittest.mock.patch.object(self.provider, "_request", fake_request):
            result = self.provider.search("r38", "listmount", limit=10)
        self.assertEqual(captured["path"], "/api/v1/search")
        self.assertEqual(captured["params"]["projects"], "Android17")
        self.assertEqual(captured["params"]["full"], "listmount")
        self.assertEqual(result["total"], 28)
        first = result["matches"][0]
        self.assertEqual(
            first["path"],
            "external/ltp/testcases/kernel/syscalls/listmount/listmount04.c",
        )
        self.assertEqual(first["line"], 130)
        self.assertNotIn("<b>", first["snippet"])  # 高亮标签已剥离
        self.assertTrue(first["result_id"].startswith("src1_"))
        # 单文件命中最多 CODESEARCH_MAX_HITS_PER_FILE 条，之后才是下一文件
        self.assertEqual(result["matches"][1]["path"],
                         first["path"])
        self.assertEqual(result["matches"][2]["path"], "fs/namespace.c")

    def test_search_rejects_empty_query(self):
        with self.assertRaises(SourceProviderError) as ctx:
            self.provider.search("r38", "  ")
        self.assertEqual(ctx.exception.status_code, 422)

    def test_malformed_results_hits_map_to_502_not_500(self):
        """上游畸形 results（hits 非 list）必须 502 而非 TypeError→500。"""
        def fake_request(path, params):
            return json.dumps({"results": {"/P/a.c": 42}}).encode()

        with unittest.mock.patch.object(self.provider, "_request", fake_request), \
                self.assertRaises(SourceProviderError) as ctx:
            self.provider.search("r38", "q")
        self.assertEqual(ctx.exception.status_code, 502)

    def test_non_ascii_result_id_maps_to_422_not_500(self):
        """非 ASCII result_id 必须 422 而非 UnicodeEncodeError→500。"""
        with self.assertRaises(SourceProviderError) as ctx:
            self.provider.read_signed("src1_路径非ASCII_abcdef0123456789")
        self.assertEqual(ctx.exception.status_code, 422)

    def test_github_style_paths_are_not_rejected_as_git_dir(self):
        """.github/ 前缀路径不受 .git 目录过滤误伤。"""
        from features.sdk.source_provider_contract import _safe_repo_path

        self.assertEqual(_safe_repo_path(".github/workflows/x.yml"),
                         ".github/workflows/x.yml")
        with self.assertRaises(SourceProviderError):
            _safe_repo_path(".git/config")
        with self.assertRaises(SourceProviderError):
            _safe_repo_path("a/.git/HEAD")

    def test_read_signed_fetches_project_path(self):
        captured = {}

        def fake_request(path, params):
            captured["path"] = path
            captured["params"] = params
            return b"line one\nline two\nline three\n"

        result_id = self.provider._make_result_id(
            "external/ltp/testcases/kernel/syscalls/listmount/listmount04.c",
            "r38",
        )
        with unittest.mock.patch.object(self.provider, "_request", fake_request):
            read = self.provider.read_signed(result_id, limit=2)
        self.assertEqual(captured["path"], "/api/v1/file/content")
        self.assertEqual(
            captured["params"]["path"],
            "/Android17/external/ltp/testcases/kernel/syscalls/listmount/listmount04.c",
        )
        self.assertEqual(read["total_lines"], 3)
        self.assertEqual([item["text"] for item in read["lines"]],
                         ["line one", "line two"])
        self.assertTrue(read["truncated"])

    def test_result_id_cannot_cross_providers(self):
        other = CodesearchProvider(
            ProviderConfig(
                source_id="other", provider="codesearch",
                base_url="https://x", project="P", token="t",
            ),
            b"test-secret",
        )
        foreign = other._make_result_id("a.c", "r1")
        with self.assertRaises(SourceProviderError) as ctx:
            self.provider.read_signed(foreign)
        self.assertEqual(ctx.exception.status_code, 422)

    def test_registry_dispatches_by_provider_kind(self):
        registry = SourceRegistry([self.provider.config], b"test-secret")
        listing = registry.list_sources()
        self.assertEqual(listing[0]["provider"], "codesearch")
        # registry 内部自建 provider 实例，须在类上打桩
        with unittest.mock.patch.object(
            CodesearchProvider, "_request", return_value=b"a\n"
        ):
            read = registry.read_signed(
                self.provider._make_result_id("a.c", "r38"))
        self.assertEqual(read["source_id"], "rk-aosp17")
        self.assertEqual(read["path"], "a.c")


class LoadProviderConfigsTests(unittest.TestCase):
    def test_codesearch_provider_requires_base_url_project_token(self):
        base = {"source_id": "rk", "provider": "codesearch"}
        self.assertEqual(load_provider_configs(
            {"sdk_sources": {"providers": [dict(base)]}}), [])
        self.assertEqual(load_provider_configs(
            {"sdk_sources": {"providers": [
                dict(base, base_url="https://x", project="P")]}}), [])
        self.assertEqual(load_provider_configs(
            {"sdk_sources": {"providers": [
                dict(base, base_url="https://x", project="P", token="t")]}}),
            [ProviderConfig(source_id="rk", provider="codesearch",
                            base_url="https://x", project="P", token="t")])
        # token_env 环境变量缺失时同样拒绝
        self.assertEqual(load_provider_configs(
            {"sdk_sources": {"providers": [
                dict(base, base_url="https://x", project="P",
                     token_env="NOT_SET_VAR")]}}), [])
        os.environ["TEST_CS_TOKEN_XYZ"] = "tok"
        try:
            loaded = load_provider_configs(
                {"sdk_sources": {"providers": [
                    dict(base, base_url="https://x", project="P",
                         token_env="TEST_CS_TOKEN_XYZ")]}})
        finally:
            os.environ.pop("TEST_CS_TOKEN_XYZ", None)
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0].token, "tok")
        # 非法 token_env 名（防注入）被拒绝
        self.assertEqual(load_provider_configs(
            {"sdk_sources": {"providers": [
                dict(base, base_url="https://x", project="P",
                     token_env="A-B")]}}), [])
        # 明文 token 允许（管理员配置文件本身受 0600 保护），示例推荐 token_env
        loaded_plain = load_provider_configs(
            {"sdk_sources": {"providers": [
                dict(base, base_url="https://x", project="P", token="t")]}})
        self.assertEqual(len(loaded_plain), 1)
        self.assertEqual(loaded_plain[0].token, "t")

    def test_local_git_still_loaded(self):
        loaded = load_provider_configs({"sdk_sources": {"providers": [
            {"source_id": "g", "provider": "local_git",
             "repo_root": "/srv/git", "default_revision": "main"},
            {"source_id": "u", "provider": "unknown", "repo_root": "/x"},
        ]}})
        self.assertEqual([item.source_id for item in loaded], ["g"])

    def test_android_version_flows_to_registry_listing(self):
        """android_version 从配置项到 list_sources 端到端可见。

        回归：用户经「添加SDK」注册时填写的
        Android 版本此前在 ProviderConfig 丢失，管理页「Android 版本」
        列恒为空。三种 provider 都必须透传该展示字段。
        """
        loaded = load_provider_configs({"sdk_sources": {"providers": [
            {"source_id": "loc", "provider": "local_git",
             "repo_root": "/srv/a17", "android_version": "17"},
            {"source_id": "ssh", "provider": "ssh_git",
             "repo_root": "/srv/a16", "ssh_host": "10.0.0.1",
             "ssh_username": "u", "ssh_password": "p",
             "android_version": "16"},
            {"source_id": "cs", "provider": "codesearch",
             "base_url": "https://x", "project": "P", "token": "t",
             "android_version": "15"},
        ]}})
        self.assertEqual([item.android_version for item in loaded],
                         ["17", "16", "15"])
        registry = SourceRegistry(loaded, b"k")
        listing = {item["source_id"]: item for item in registry.list_sources()}
        self.assertEqual(listing["loc"]["android_version"], "17")
        self.assertEqual(listing["ssh"]["android_version"], "16")
        self.assertEqual(listing["cs"]["android_version"], "15")


class RegistryStateTests(unittest.TestCase):
    """未初始化 ≠ 确认无 source（三态）。"""

    def setUp(self):
        from features.sdk import source_provider

        self.sp = source_provider
        self._saved = source_provider._REGISTRY
        source_provider._REGISTRY = None

    def tearDown(self):
        self.sp._REGISTRY = self._saved

    def test_uninitialized_is_distinct_from_unavailable(self):
        self.assertEqual(self.sp.registry_state(), "UNINITIALIZED")
        # 未初始化时 availability 返回 None（fail-safe，不得据此降级）。
        self.assertIsNone(self.sp.sdk_sources_available())
        # 未初始化读取 registry 必须显式失败（503），不允许惰性 b"" 兜底
        # 把 UNINITIALIZED 静默转成 UNAVAILABLE。
        with self.assertRaises(self.sp.SourceProviderError) as ctx:
            self.sp.source_registry()
        self.assertEqual(ctx.exception.status_code, 503)
        # 失败后状态不被污染，仍是 UNINITIALIZED。
        self.assertEqual(self.sp.registry_state(), "UNINITIALIZED")
        # 初始化空配置 → 明确 UNAVAILABLE。
        self.sp.configure_source_registry([], b"")
        self.assertEqual(self.sp.registry_state(), "UNAVAILABLE")
        self.assertIs(self.sp.sdk_sources_available(), False)

    def test_available_when_configured(self):
        self.sp.configure_source_registry(
            [self.sp.ProviderConfig(source_id="s", provider="local_git", repo_root="/x")],
            b"k",
        )
        self.assertEqual(self.sp.registry_state(), "AVAILABLE")
        self.assertIs(self.sp.sdk_sources_available(), True)

    def test_initialize_source_runtime_marks_registry(self):
        state = self.sp.initialize_source_runtime({})
        self.assertIn(state, {"AVAILABLE", "UNAVAILABLE"})
        self.assertNotEqual(self.sp.registry_state(), "UNINITIALIZED")

    def test_initialize_source_runtime_reads_real_config(self):
        """回归：默认配置曾导入不存在的 foundation.config_manager，
        异常被吞后空配置把部署真实配置的 source 误标成 UNAVAILABLE。"""
        from foundation import config as foundation_config

        original = foundation_config.config_manager.load_config
        foundation_config.config_manager.load_config = lambda: {
            "sdk_sources": {"providers": [
                {"source_id": "boot", "provider": "local_git", "repo_root": "/x"},
            ]},
        }
        try:
            state = self.sp.initialize_source_runtime()
        finally:
            foundation_config.config_manager.load_config = original
        self.assertEqual(state, "AVAILABLE")
        self.assertIs(self.sp.sdk_sources_available(), True)

    def test_initialize_source_runtime_failure_propagates(self):
        """初始化失败必须显式抛错，registry 保持 UNINITIALIZED（不是 UNAVAILABLE）。"""
        from foundation import config as foundation_config

        def _boom():
            raise RuntimeError("config backend down")

        original = foundation_config.config_manager.load_config
        foundation_config.config_manager.load_config = _boom
        try:
            with self.assertRaises(RuntimeError):
                self.sp.initialize_source_runtime()
        finally:
            foundation_config.config_manager.load_config = original
        self.assertEqual(self.sp.registry_state(), "UNINITIALIZED")
        self.assertIsNone(self.sp.sdk_sources_available())



def test_indexed_source_search_uses_android_project_and_exact_location():
    from features.sdk.source_codesearch import search_indexed_source

    config = {"opengrok": {
        "base_url": "https://source.invalid",
        "default_project": "Android16",
        "project_mapping": {"15": "Android15"},
    }}
    response = subprocess.CompletedProcess(
        [], 0, stdout="[definition] framework/base/Test.java\nproject: Android15\n"
    )
    with unittest.mock.patch(
        "features.sdk.source_codesearch.ConfigManager"
    ) as manager, unittest.mock.patch(
        "features.sdk.source_codesearch.run_codesearch_process",
        return_value=response,
    ) as run:
        manager.return_value.load_config.return_value = config
        hits = search_indexed_source(
            "android.Test", {"file_name": "Test", "file_type": "java", "line_number": 12},
            android_version="15",
        )
    assert hits[0]["path"] == "framework/base/Test.java"
    assert hits[0]["url"] == "https://source.invalid/xref/Android15/framework/base/Test.java#12"
    assert hits[0]["is_exact_location"] is True
    assert run.call_args.args[0][-2:] == ["--project", "Android15"]


if __name__ == "__main__":
    unittest.main()
