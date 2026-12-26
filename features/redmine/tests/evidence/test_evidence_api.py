"""evidence_api HTTP 层测试：scope、owner 隔离、分页、文本分段、图片。"""

from __future__ import annotations

import contextlib
import hashlib
import itertools
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient

from features.auth import CurrentUser
from features.redmine.evidence import api as evidence_api
from features.redmine.evidence import search_api as evidence_search_api
from features.redmine.evidence.api import _snapshot_fresh
from features.redmine.utils import attachment_content_disposition, sanitize_attachment_filename
from foundation.observability import evidence_delivery
from foundation.storage import files as evidence_files


def _make_config_manager(base_url: str):
    from foundation.security.secrets import encrypt_secret

    runtime = {
        "redmine": {"base_url": base_url, "domain": ""},
        "redmine_auth": {
            "username": "tester",
            "encrypted_password": encrypt_secret("pw"),
        },
    }
    manager = SimpleNamespace(
        get_runtime_config=lambda: runtime,
        get_redmine_base_url=lambda: base_url,
        for_owner=lambda owner: SimpleNamespace(
            get_runtime_config=lambda: runtime,
            get_redmine_base_url=lambda: base_url,
        ),
    )
    return manager


@contextlib.contextmanager
def _pinned_copies():
    """Record every private evidence directory the shared pin creates."""
    created = []
    real_scratch_dir = evidence_delivery.make_runtime_scratch_dir

    def recording_scratch_dir(prefix):
        directory = real_scratch_dir(prefix)
        created.append(Path(directory))
        return directory

    with patch.object(
        evidence_delivery, "make_runtime_scratch_dir", side_effect=recording_scratch_dir
    ):
        yield created


def _released(created):
    """Private evidence directories that are still on disk."""
    return [str(path) for path in created if path.exists()]


class EvidenceApiTests(unittest.TestCase):
    def setUp(self):
        self.secret_env = patch.dict(
            "os.environ", {"GMS_SECRET_KEY": Fernet.generate_key().decode("ascii")}
        )
        self.secret_env.start()
        self.directory = TemporaryDirectory()
        self.root = Path(self.directory.name)

        import features.redmine.evidence.store as evidence_store
        import features.redmine.users as redmine_users

        self.users_patch = patch.object(
            redmine_users,
            "owner_redmine_root",
            lambda owner: self.root / "owners" / str(owner),
        )
        self.users_patch.start()
        evidence_store._STORE_CACHE.clear()

        # 预置一个 ready 快照（绕过网络，直接写 store + 文件）。
        from features.redmine.evidence.store import owner_evidence_store

        store = owner_evidence_store("owner-a")
        self.snapshot = store.create_snapshot(issue_id=648526, download_policy="all")
        long_notes = "start\n" + " AssertionError padding " * 400 + "\nend"
        manifest = {
            "issue_id": 648526,
            "subject": "s",
            "description": "desc with AssertionError marker",
            "status": "New",
            "journals": [
                {"id": 1, "user_name": "u", "notes": "first"},
                {"id": 2, "user_name": "u", "notes": long_notes},
                {"id": 3, "user_name": "u", "notes": "third"},
            ],
            "attachments": [],
        }
        store.update_snapshot(
            self.snapshot["snapshot_id"],
            status="ready",
            source_updated_on="2026-09-01T00:00:00Z",
            fetched_at="2026-09-08T00:00:00",
            content_sha256="a" * 64,
            manifest_json=manifest,
            journal_count=3,
            attachment_count=1,
            downloaded_count=1,
            error_json=[],
        )
        # 附件：文本 artifact，含 stored + derived 路径
        artifact = store.create_artifact(
            snapshot_id=self.snapshot["snapshot_id"],
            attachment_id="776656",
            filename="logcat.log",
            original_filename="logcat.log",
            content_type="application/octet-stream",
            kind="log",
            declared_size=32,
        )
        rel = f"648526/{self.snapshot['snapshot_id']}/attachments/{artifact['artifact_id']}/logcat.log"
        target = store.resolve_internal(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = b"AssertionError line one\nline two\n"
        target.write_bytes(payload)
        derived_rel = f"648526/{self.snapshot['snapshot_id']}/derived/{artifact['artifact_id']}.txt"
        store.resolve_internal(derived_rel).parent.mkdir(parents=True, exist_ok=True)
        store.resolve_internal(derived_rel).write_bytes(payload)
        self.artifact_payload = payload
        # 登记摘要必须是原件真实字节的摘要：下载按它核对交付内容。
        self.artifact_digest = hashlib.sha256(payload).hexdigest()
        store.update_artifact(
            artifact["artifact_id"],
            status="ready",
            size_bytes=len(payload),
            sha256=self.artifact_digest,
            stored_path=rel,
            derived_text_path=derived_rel,
        )
        self.artifact_id = artifact["artifact_id"]

        app = FastAPI()

        @app.middleware("http")
        async def authenticate(request, call_next):
            owner = request.headers.get("x-test-owner", "owner-a")
            scopes = request.headers.get("x-test-scopes", "user")
            role = "user" if scopes == "user" else "agent_service"
            extra = frozenset() if role == "user" else frozenset(scopes.split(","))
            request.state.current_user = CurrentUser(
                id=f"agent:{owner}" if role == "agent_service" else owner,
                username=owner, role=role, extra_permissions=extra, resource_owner_id=owner,
            )
            request.state.auth_method = "session" if role == "user" else "agent_token"
            return await call_next(request)

        app.include_router(evidence_api.router)
        app.include_router(evidence_search_api.router)
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        self.users_patch.stop()
        import features.redmine.evidence.store as evidence_store

        evidence_store._STORE_CACHE.clear()
        self.directory.cleanup()
        self.secret_env.stop()

    # ------------------------------------------------------------------ tests

    def test_status_requires_redmine_read_for_agent_tokens(self):
        response = self.client.get(
            f"/api/redmine-agent/evidence/{self.snapshot['snapshot_id']}",
            headers={"x-test-owner": "owner-a", "x-test-scopes": "devices.read"},
        )
        self.assertEqual(response.status_code, 403)

    def test_status_ok_for_owner_and_reports_completeness(self):
        response = self.client.get(
            f"/api/redmine-agent/evidence/{self.snapshot['snapshot_id']}",
            headers={"x-test-owner": "owner-a"},
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["success"])
        data = body["data"]
        self.assertEqual(data["status"], "ready")
        self.assertTrue(data["complete"])
        self.assertEqual(data["journal_count"], 3)
        self.assertEqual(data["completeness"]["requested_downloads"], True)

    def test_cross_owner_snapshot_invisible(self):
        response = self.client.get(
            f"/api/redmine-agent/evidence/{self.snapshot['snapshot_id']}",
            headers={"x-test-owner": "owner-b"},
        )
        self.assertEqual(response.status_code, 404)

    def test_journals_pagination(self):
        url = f"/api/redmine-agent/evidence/{self.snapshot['snapshot_id']}/journals"
        first = self.client.get(url + "?limit=2", headers={"x-test-owner": "owner-a"})
        body = first.json()["data"]
        self.assertEqual(body["total"], 3)
        self.assertEqual(body["returned"], 2)
        self.assertEqual(body["next_cursor"], "2")
        self.assertFalse(body["truncated"])
        second = self.client.get(
            url + "?limit=2&cursor=2", headers={"x-test-owner": "owner-a"}
        )
        body2 = second.json()["data"]
        self.assertEqual(body2["returned"], 1)
        self.assertIsNone(body2["next_cursor"])
        self.assertEqual(body2["journals"][0]["notes"], "third")

    def test_long_journal_notes_untruncated(self):
        url = f"/api/redmine-agent/evidence/{self.snapshot['snapshot_id']}/journals"
        response = self.client.get(url + "?limit=3", headers={"x-test-owner": "owner-a"})
        journals = response.json()["data"]["journals"]
        self.assertIn("AssertionError padding", journals[1]["notes"])
        self.assertGreater(len(journals[1]["notes"]), 2000)

    def test_artifact_text_windowing(self):
        url = f"/api/redmine-agent/artifacts/{self.artifact_id}/text"
        response = self.client.get(url + "?offset=0&limit=10", headers={"x-test-owner": "owner-a"})
        data = response.json()["data"]
        self.assertEqual(data["returned_chars"], 10)
        self.assertTrue(data["truncated"])

    def test_cross_owner_artifact_invisible(self):
        response = self.client.get(
            f"/api/redmine-agent/artifacts/{self.artifact_id}/text",
            headers={"x-test-owner": "owner-b"},
        )
        self.assertEqual(response.status_code, 404)

    def test_numeric_attachment_id_resolves_to_artifact(self):
        # 模型偶尔把 Redmine 数字附件 ID 当 art_* 证据 ID 传入；服务端
        # 解析别名（2026-09-24 晨报批次真实用例），跨 owner 仍不可见。
        url = "/api/redmine-agent/artifacts/776656/text?offset=0&limit=10"
        ok = self.client.get(url, headers={"x-test-owner": "owner-a"})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["data"]["returned_chars"], 10)
        cross = self.client.get(url, headers={"x-test-owner": "owner-b"})
        self.assertEqual(cross.status_code, 404)

    def test_unknown_numeric_attachment_id_error_is_actionable(self):
        url = "/api/redmine-agent/artifacts/999999/text"
        response = self.client.get(url, headers={"x-test-owner": "owner-a"})
        self.assertEqual(response.status_code, 404)
        self.assertIn("gms-rt-redmine-attachments", response.json()["error"])

    def test_nonexistent_artifact_id_still_404(self):
        url = "/api/redmine-agent/artifacts/art_does_not_exist/text"
        response = self.client.get(url, headers={"x-test-owner": "owner-a"})
        self.assertEqual(response.status_code, 404)

    def test_search_returns_evidence_refs(self):
        url = f"/api/redmine-agent/evidence/{self.snapshot['snapshot_id']}/search"
        response = self.client.get(
            url + "?q=AssertionError", headers={"x-test-owner": "owner-a"}
        )
        data = response.json()["data"]
        self.assertGreaterEqual(data["total"], 2)
        kinds = {item["kind"] for item in data["matches"]}
        self.assertIn("description", kinds)
        self.assertIn("journal", kinds)
        self.assertIn("artifact", kinds)

    def test_search_reports_incomplete_archive_index(self):
        from features.redmine.evidence.store import owner_evidence_store

        store = owner_evidence_store("owner-a")
        artifact = store.create_artifact(
            snapshot_id=self.snapshot["snapshot_id"],
            attachment_id="zip-limited",
            filename="limited.zip",
            original_filename="limited.zip",
            content_type="application/zip",
            kind="archive",
        )
        store.update_artifact(
            artifact["artifact_id"],
            status="ready",
            derived_status="partial",
            error="zip 文本成员数超过上限，检索索引不完整",
        )
        response = self.client.get(
            f"/api/redmine-agent/evidence/{self.snapshot['snapshot_id']}/search?q=none",
            headers={"x-test-owner": "owner-a"},
        )
        data = response.json()["data"]
        self.assertFalse(data["index_complete"])
        self.assertEqual(data["index_warnings"][0]["filename"], "limited.zip")

    def test_search_scans_stored_path_when_derived_text_missing(self):
        """空 derived_text_path 不得阻断 stored_path 扫描（真机 #648526 缺陷）。

        把 artifact 的 derived_text_path 清空：如果搜索把空候选当 break，
        stored_path 里的独有关键词就会 0 命中。
        """
        from features.redmine.evidence.store import owner_evidence_store

        store = owner_evidence_store("owner-a")
        store.update_artifact(self.artifact_id, derived_text_path="")
        url = f"/api/redmine-agent/evidence/{self.snapshot['snapshot_id']}/search"
        response = self.client.get(
            url + "?q=line%20two", headers={"x-test-owner": "owner-a"}
        )
        data = response.json()["data"]
        kinds = {item["kind"] for item in data["matches"]}
        self.assertIn("artifact", kinds)

    def test_search_cites_zip_member_with_line(self):
        """zip 内容可检索（端点级）：archive 派生文本命中给出 zip!/member 行级引用。"""
        from features.redmine.evidence.service import zip_member_block
        from features.redmine.evidence.store import owner_evidence_store

        store = owner_evidence_store("owner-a")
        artifact = store.create_artifact(
            snapshot_id=self.snapshot["snapshot_id"],
            attachment_id="776657",
            filename="tradefed-logs.zip",
            original_filename="tradefed-logs.zip",
            content_type="application/zip",
            kind="archive",
            declared_size=128,
        )
        derived_rel = (
            f"648526/{self.snapshot['snapshot_id']}/derived/{artifact['artifact_id']}.txt"
        )
        derived_path = store.resolve_internal(derived_rel)
        derived_path.parent.mkdir(parents=True, exist_ok=True)
        derived_path.write_text(
            zip_member_block("logs/logcat.txt", "noise line\nget_ad_selection_data bind ok\n"),
            encoding="utf-8",
        )
        store.update_artifact(
            artifact["artifact_id"],
            status="ready",
            size_bytes=128,
            sha256="c" * 64,
            stored_path=derived_rel,
            derived_text_path=derived_rel,
            detected_content_type="application/zip",
        )
        url = f"/api/redmine-agent/evidence/{self.snapshot['snapshot_id']}/search"
        response = self.client.get(
            url + "?q=get_ad_selection_data", headers={"x-test-owner": "owner-a"}
        )
        matches = response.json()["data"]["matches"]
        self.assertTrue(matches)
        entry = matches[0]
        self.assertEqual(
            entry["path"], "attachment:tradefed-logs.zip!logs/logcat.txt"
        )
        self.assertEqual(entry["line"], 2)
        self.assertEqual(entry["zip_member"], "logs/logcat.txt")

    def test_search_requires_artifacts_read_own_for_agent_tokens(self):
        """搜索返回原文片段，与 artifact 读取端点同界。

        只带 redmine.read 的 Agent 不能再借搜索逐窗口提取无权读取的
        附件内容；两个 scope 都带或人类会话（user 角色）照常放行。
        """
        url = f"/api/redmine-agent/evidence/{self.snapshot['snapshot_id']}/search"
        denied = self.client.get(
            url + "?q=AssertionError",
            headers={"x-test-owner": "owner-a",
                     "x-test-scopes": "redmine.read"},
        )
        self.assertEqual(denied.status_code, 403)
        allowed = self.client.get(
            url + "?q=AssertionError",
            headers={"x-test-owner": "owner-a",
                     "x-test-scopes": "redmine.read,artifacts.read_own"},
        )
        self.assertEqual(allowed.status_code, 200)

    def test_artifact_text_window_keeps_total_chars_semantics(self):
        """流式窗口读取：窗口内容正确、窗口填满即停止读取（不为统计
        扫完整文件）；total_chars=-1 表示后续内容未计数，truncated 如实。"""
        url = f"/api/redmine-agent/artifacts/{self.artifact_id}/text"
        payload = b"AssertionError line one\nline two\n"
        first = self.client.get(url + "?offset=0&limit=10", headers={"x-test-owner": "owner-a"})
        data = first.json()["data"]
        self.assertEqual(data["text"], payload[:10].decode("utf-8"))
        self.assertEqual(data["total_chars"], -1)  # 窗口填满后提前停止计数
        self.assertTrue(data["truncated"])
        second = self.client.get(url + "?offset=10&limit=100", headers={"x-test-owner": "owner-a"})
        data = second.json()["data"]
        self.assertEqual(data["text"], payload[10:].decode("utf-8"))
        self.assertEqual(data["total_chars"], len(payload.decode("utf-8")))
        self.assertFalse(data["truncated"])

    def test_artifact_text_exactly_window_length_is_not_truncated(self):
        """审核 P2 回归：文本恰好等于 offset+limit 时不得误报 truncated。

        窗口读满即停的优化在"恰好收尾"时无法区分读完与还有后续，必须
        多探测一个字符；否则客户端按 truncated 翻页只会拿到空窗口。
        """
        from features.redmine.evidence.store import owner_evidence_store

        store = owner_evidence_store("owner-a")
        artifact = store.create_artifact(
            snapshot_id=self.snapshot["snapshot_id"],
            attachment_id="776659",
            filename="exact.log",
            original_filename="exact.log",
            content_type="text/plain",
            kind="log",
        )
        rel = f"648526/{self.snapshot['snapshot_id']}/attachments/{artifact['artifact_id']}/exact.log"
        target = store.resolve_internal(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(("x" * 20).encode("utf-8"))
        store.update_artifact(artifact["artifact_id"], status="ready", stored_path=rel)
        url = f"/api/redmine-agent/artifacts/{artifact['artifact_id']}/text"

        page = self.client.get(url + "?offset=0&limit=20", headers={"x-test-owner": "owner-a"})
        data = page.json()["data"]
        self.assertEqual(data["text"], "x" * 20)
        self.assertEqual(data["total_chars"], 20)  # 读完恰好收尾：精确计数
        self.assertFalse(data["truncated"])
        self.assertEqual(data["returned_chars"], 20)

        # 有第 21 个字符时同样窗口必须如实报 truncated
        target.write_bytes(("x" * 21).encode("utf-8"))
        page = self.client.get(url + "?offset=0&limit=20", headers={"x-test-owner": "owner-a"})
        data = page.json()["data"]
        self.assertEqual(data["text"], "x" * 20)
        self.assertTrue(data["truncated"])

    def test_artifact_text_falls_back_to_gb18030(self):
        """utf-8 失败回退 gb18030（replace），中文日志可读。"""
        from features.redmine.evidence.store import owner_evidence_store

        store = owner_evidence_store("owner-a")
        artifact = store.create_artifact(
            snapshot_id=self.snapshot["snapshot_id"],
            attachment_id="776658",
            filename="gblog.log",
            original_filename="gblog.log",
            content_type="text/plain",
            kind="log",
        )
        rel = f"648526/{self.snapshot['snapshot_id']}/attachments/{artifact['artifact_id']}/gblog.log"
        target = store.resolve_internal(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes("进程死亡 PID=1234".encode("gb18030"))
        store.update_artifact(
            artifact["artifact_id"], status="ready", stored_path=rel
        )
        response = self.client.get(
            f"/api/redmine-agent/artifacts/{artifact['artifact_id']}/text",
            headers={"x-test-owner": "owner-a"},
        )
        data = response.json()["data"]
        self.assertIn("进程死亡", data["text"])
        self.assertEqual(data["total_chars"], len("进程死亡 PID=1234"))

    def test_search_covers_zip_members_beyond_one_megabyte(self):
        """回归：v2 成员帧逐成员全文匹配，成员体越过旧
        1MiB 前缀窗口的命中同样可见。"""
        from features.redmine.evidence.service import zip_member_block
        from features.redmine.evidence.store import owner_evidence_store

        store = owner_evidence_store("owner-a")
        artifact = store.create_artifact(
            snapshot_id=self.snapshot["snapshot_id"],
            attachment_id="776659",
            filename="big-logs.zip",
            original_filename="big-logs.zip",
            content_type="application/zip",
            kind="archive",
        )
        derived_rel = (
            f"648526/{self.snapshot['snapshot_id']}/derived/{artifact['artifact_id']}.txt"
        )
        derived_path = store.resolve_internal(derived_rel)
        derived_path.parent.mkdir(parents=True, exist_ok=True)
        big_member = "x" * (1024 * 1024 + 128) + "process died at the very end\n"
        derived_path.write_text(
            zip_member_block("logs/logcat.txt", big_member),
            encoding="utf-8",
        )
        store.update_artifact(
            artifact["artifact_id"],
            status="ready",
            stored_path=derived_rel,
            derived_text_path=derived_rel,
            detected_content_type="application/zip",
        )
        url = f"/api/redmine-agent/evidence/{self.snapshot['snapshot_id']}/search"
        response = self.client.get(
            url + "?q=process%20died%20at%20the%20very%20end",
            headers={"x-test-owner": "owner-a"},
        )
        data = response.json()["data"]
        self.assertTrue(data["coverage_complete"])
        matches = [
            m for m in data["matches"] if m.get("zip_member") == "logs/logcat.txt"
        ]
        self.assertTrue(matches)
        self.assertIn("process died at the very end", matches[0]["snippet"])

    def test_batch_search_matches_per_query_and_reports_coverage(self):
        """批量端点：一次请求多关键词各自命中、独立截断、覆盖诚实。"""
        url = f"/api/redmine-agent/evidence/{self.snapshot['snapshot_id']}/search/batch"
        response = self.client.post(
            url,
            json={"queries": ["AssertionError", "line two", "nomatch"],
                  "per_query_limit": 5},
            headers={"x-test-owner": "owner-a"},
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        by_query = {row["query"]: row for row in data["queries"]}
        self.assertGreaterEqual(by_query["AssertionError"]["total"], 3)
        self.assertGreaterEqual(by_query["line two"]["total"], 1)
        self.assertFalse(by_query["nomatch"]["truncated"])
        self.assertTrue(data["coverage_complete"])
        self.assertGreaterEqual(data["scanned_bytes"], 1)
        self.assertEqual(data["scanned_bytes"], data["total_bytes"])
        # fixture 的 journal notes 含数百个 AssertionError（预算被耗尽
        # 属预期截断）；artifact 命中用 line two 断言。
        self.assertLessEqual(len(by_query["AssertionError"]["matches"]), 5)
        self.assertTrue(by_query["AssertionError"]["truncated"])
        kinds = {m["kind"] for m in by_query["line two"]["matches"]}
        self.assertIn("artifact", kinds)

    def test_batch_search_requires_artifacts_scope_and_validates_body(self):
        url = f"/api/redmine-agent/evidence/{self.snapshot['snapshot_id']}/search/batch"
        denied = self.client.post(
            url,
            json={"queries": ["AssertionError"]},
            headers={"x-test-owner": "owner-a", "x-test-scopes": "redmine.read"},
        )
        self.assertEqual(denied.status_code, 403)
        empty = self.client.post(
            url,
            json={"queries": ["   "]},
            headers={"x-test-owner": "owner-a"},
        )
        self.assertEqual(empty.status_code, 422)
        unknown = self.client.post(
            url,
            json={"queries": ["a"], "bogus": True},
            headers={"x-test-owner": "owner-a"},
        )
        self.assertEqual(unknown.status_code, 422)

    def test_latest_endpoint_resolves_newest_snapshot_for_issue(self):
        """issue-show 双参数——latest 端点按 issue 解析。"""
        from features.redmine.evidence.store import owner_evidence_store

        store = owner_evidence_store("owner-a")
        store.create_snapshot(issue_id=648526, download_policy="none")
        second = store.create_snapshot(issue_id=648526, download_policy="none")
        store.update_snapshot(
            second["snapshot_id"], status="ready", content_sha256="d" * 64
        )
        response = self.client.get(
            "/api/redmine-agent/issues/648526/evidence/latest",
            headers={"x-test-owner": "owner-a"},
        )
        data = response.json()["data"]
        self.assertEqual(data["snapshot_id"], second["snapshot_id"])
        self.assertEqual(data["status"], "ready")
        self.assertTrue(data["ready"])

    def test_latest_endpoint_404_with_fetch_hint_when_no_snapshot(self):
        response = self.client.get(
            "/api/redmine-agent/issues/999999/evidence/latest",
            headers={"x-test-owner": "owner-a"},
        )
        self.assertEqual(response.status_code, 404)
        self.assertIn("issue-fetch", response.json()["error"])

    def test_artifact_download_streams_original(self):
        with _pinned_copies() as created:
            response = self.client.get(
                f"/api/redmine-agent/artifacts/{self.artifact_id}/download",
                headers={"x-test-owner": "owner-a"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, self.artifact_payload)
        # ETag 与 X-Evidence-SHA256 描述实际交付的原件字节，而不是登记值本身。
        self.assertEqual(response.headers.get("x-evidence-sha256"), self.artifact_digest)
        self.assertEqual(response.headers.get("etag"), f'"{self.artifact_digest}"')
        self.assertEqual(response.headers.get("cache-control"), "private, no-store")
        self.assertEqual(response.headers.get("accept-ranges"), "bytes")
        # Content-Disposition 保留 Redmine 原始文件名，而不是副本的暂存名。
        self.assertEqual(
            response.headers.get("content-disposition"),
            attachment_content_disposition("logcat.log"),
        )
        self.assertEqual(_released(created), [])

    # --------------------------------------------------- 断点续传（Range）

    # 多字节字符 + 裸二进制字节 + 非法 UTF-8 序列：任何「按字符/文本」
    # 复制的实现都会在这里失真，只有原始字节分段才能重组回原文件。
    RESUME_PAYLOAD = (
        b"\x89PNG\r\n\x1a\n\x00\x01\x02"
        + "中文证据范围续传".encode()
        + b"\xff\xfe\x00end\r\n"
    )

    def _install_download_artifact(
        self, *, sha256: str, payload: bytes,
        original_filename="resume.bin", content_type="application/octet-stream",
    ) -> str:
        """写一个原件 artifact（指定已登记摘要，可为空=旧数据未记录）。"""
        from features.redmine.evidence.store import owner_evidence_store

        store = owner_evidence_store("owner-a")
        artifact = store.create_artifact(
            snapshot_id=self.snapshot["snapshot_id"],
            attachment_id=f"resume-{sha256[:8] or 'unknown'}",
            filename="resume.bin",
            original_filename=original_filename,
            content_type=content_type,
            kind="binary",
            declared_size=len(payload),
        )
        rel = (
            f"648526/{self.snapshot['snapshot_id']}/attachments/"
            f"{artifact['artifact_id']}/resume.bin"
        )
        target = store.resolve_internal(rel)
        self.installed_path = target
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        store.update_artifact(
            artifact["artifact_id"],
            status="ready",
            size_bytes=len(payload),
            sha256=sha256,
            stored_path=rel,
        )
        return artifact["artifact_id"]

    def test_download_byte_range_reconstructs_multibyte_binary_bytes(self):
        """分段下载按原始字节重组：校验和、ETag 与版本绑定到内容身份。"""
        payload = self.RESUME_PAYLOAD
        digest = hashlib.sha256(payload).hexdigest()
        artifact_id = self._install_download_artifact(sha256=digest, payload=payload)
        url = f"/api/redmine-agent/artifacts/{artifact_id}/download"
        owner = {"x-test-owner": "owner-a"}

        full = self.client.get(url, headers=owner)
        self.assertEqual(full.status_code, 200)
        self.assertEqual(full.content, payload)
        self.assertEqual(full.headers.get("x-evidence-sha256"), digest)
        self.assertEqual(full.headers.get("etag"), f'"{digest}"')
        self.assertEqual(full.headers.get("accept-ranges"), "bytes")
        self.assertEqual(full.headers.get("cache-control"), "private, no-store")

        # 11 落在「中」的三字节 UTF-8 序列中间：只允许原始字节搬运。
        cuts = [0, 11, 12, len(payload)]
        parts: list[bytes] = []
        for start, stop in itertools.pairwise(cuts):
            response = self.client.get(
                url,
                headers={
                    **owner,
                    "Range": f"bytes={start}-{stop - 1}",
                    "If-Range": f'"{digest}"',
                },
            )
            self.assertEqual(response.status_code, 206)
            self.assertEqual(response.content, payload[start:stop])
            self.assertEqual(
                response.headers.get("content-range"),
                f"bytes {start}-{stop - 1}/{len(payload)}",
            )
            self.assertEqual(response.headers.get("etag"), f'"{digest}"')
            self.assertEqual(response.headers.get("x-evidence-sha256"), digest)
            self.assertEqual(response.headers.get("cache-control"), "private, no-store")
            parts.append(response.content)

        assembled = b"".join(parts)
        self.assertEqual(assembled, payload)
        self.assertEqual(hashlib.sha256(assembled).hexdigest(), digest)

    def test_download_range_past_eof_returns_416(self):
        payload = self.RESUME_PAYLOAD
        digest = hashlib.sha256(payload).hexdigest()
        artifact_id = self._install_download_artifact(sha256=digest, payload=payload)
        response = self.client.get(
            f"/api/redmine-agent/artifacts/{artifact_id}/download",
            headers={"x-test-owner": "owner-a", "Range": f"bytes={len(payload)}-"},
        )
        self.assertEqual(response.status_code, 416)
        self.assertEqual(
            response.headers.get("content-range"), f"bytes */{len(payload)}"
        )
        self.assertNotIn(payload[:8], response.content)

    def test_download_if_range_mismatch_returns_standard_full_response(self):
        """内容身份变了（If-Range 不匹配）就必须整份重发，不能拼接旧片段。"""
        payload = self.RESUME_PAYLOAD
        digest = hashlib.sha256(payload).hexdigest()
        artifact_id = self._install_download_artifact(sha256=digest, payload=payload)
        response = self.client.get(
            f"/api/redmine-agent/artifacts/{artifact_id}/download",
            headers={
                "x-test-owner": "owner-a",
                "Range": "bytes=0-3",
                "If-Range": f'"{hashlib.sha256(b"stale").hexdigest()}"',
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, payload)
        self.assertIsNone(response.headers.get("content-range"))
        self.assertEqual(response.headers.get("etag"), f'"{digest}"')

    def test_download_cross_owner_range_is_refused_before_range_handling(self):
        """跨 owner 的 Range 请求仍在元数据阶段 404，不泄漏长度或存在性。"""
        payload = self.RESUME_PAYLOAD
        artifact_id = self._install_download_artifact(
            sha256=hashlib.sha256(payload).hexdigest(), payload=payload
        )
        url = f"/api/redmine-agent/artifacts/{artifact_id}/download"
        with _pinned_copies() as created:
            response = self.client.get(
                url,
                headers={
                    "x-test-owner": "owner-b",
                    "Range": "bytes=0-3",
                    "If-Range": f'"{hashlib.sha256(payload).hexdigest()}"',
                },
            )
            denied_scope = self.client.get(
                url,
                headers={
                    "x-test-owner": "owner-a",
                    "x-test-scopes": "redmine.read",
                    "Range": "bytes=0-3",
                },
            )

        self.assertEqual(response.status_code, 404)
        self.assertIsNone(response.headers.get("content-range"))
        self.assertIsNone(response.headers.get("etag"))
        self.assertTrue(response.json()["error"])
        self.assertNotIn(payload[:8], response.content)

        self.assertEqual(denied_scope.status_code, 403)
        self.assertNotIn(payload[:8], denied_scope.content)
        # 权限与归属先于钉住：被拒的请求不复制原件，也不产生需要清理的副本。
        self.assertEqual(created, [])

    def test_download_without_recorded_checksum_binds_the_delivered_bytes(self):
        """旧数据缺校验和：按实际完整交付的原件计算哈希，ETag 绑定真实字节。"""
        payload = self.RESUME_PAYLOAD
        actual = hashlib.sha256(payload).hexdigest()
        artifact_id = self._install_download_artifact(sha256="", payload=payload)
        url = f"/api/redmine-agent/artifacts/{artifact_id}/download"
        owner = {"x-test-owner": "owner-a"}

        with _pinned_copies() as created:
            response = self.client.get(url, headers=owner)
            # 续传绑定到同一真实摘要，而不是 mtime+size 元数据 ETag。
            resumed = self.client.get(
                url, headers={**owner, "Range": "bytes=0-3", "If-Range": f'"{actual}"'}
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, payload)
        self.assertEqual(response.headers.get("x-evidence-sha256"), actual)
        self.assertEqual(response.headers.get("etag"), f'"{actual}"')
        self.assertEqual(response.headers.get("cache-control"), "private, no-store")

        self.assertEqual(resumed.status_code, 206)
        self.assertEqual(resumed.content, payload[:4])
        self.assertEqual(resumed.headers.get("content-range"), f"bytes 0-3/{len(payload)}")
        self.assertEqual(resumed.headers.get("etag"), f'"{actual}"')
        self.assertEqual(resumed.headers.get("x-evidence-sha256"), actual)
        self.assertEqual(_released(created), [])

    def test_download_refuses_bytes_that_disagree_with_the_declared_digest(self):
        """登记摘要与原件字节不符：响应开始之前拒绝，409 并给出双方摘要。"""
        payload = self.RESUME_PAYLOAD
        declared = hashlib.sha256(b"declared by an earlier download").hexdigest()
        artifact_id = self._install_download_artifact(sha256=declared, payload=payload)
        url = f"/api/redmine-agent/artifacts/{artifact_id}/download"

        with _pinned_copies() as created:
            response = self.client.get(url, headers={"x-test-owner": "owner-a"})

        body = response.json()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(body["code"], "STATE_CONFLICT")
        self.assertEqual(body["details"], {
            "expected_sha256": declared,
            "actual_sha256": hashlib.sha256(payload).hexdigest(),
        })
        # 摘要不符的响应既不声明 ETag，也不携带任何证据字节。
        self.assertIsNone(response.headers.get("etag"))
        self.assertIsNone(response.headers.get("x-evidence-sha256"))
        self.assertNotIn(payload[:8], response.content)
        self.assertEqual(_released(created), [])

    def test_download_refuses_a_replaced_file_whose_record_keeps_the_old_digest(self):
        """同名换档而登记未更新：不能用旧摘要标注新字节，409。"""
        payload = self.RESUME_PAYLOAD
        recorded = hashlib.sha256(payload).hexdigest()
        artifact_id = self._install_download_artifact(sha256=recorded, payload=payload)
        url = f"/api/redmine-agent/artifacts/{artifact_id}/download"
        owner = {"x-test-owner": "owner-a"}
        self.assertEqual(self.client.get(url, headers=owner).content, payload)

        replacement = b"replacement revision\n" + payload
        self.installed_path.write_bytes(replacement)

        with _pinned_copies() as created:
            response = self.client.get(url, headers=owner)

        body = response.json()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(body["code"], "STATE_CONFLICT")
        self.assertEqual(body["details"], {
            "expected_sha256": recorded,
            "actual_sha256": hashlib.sha256(replacement).hexdigest(),
        })
        self.assertIsNone(response.headers.get("etag"))
        self.assertNotIn(replacement[:8], response.content)
        self.assertEqual(_released(created), [])

    def test_download_after_same_name_replacement_serves_only_the_new_revision(self):
        """同名换档且登记已更新：旧 If-Range 只能拿到完整新版本，绝不拼接。"""
        old = self.RESUME_PAYLOAD
        old_digest = hashlib.sha256(old).hexdigest()
        artifact_id = self._install_download_artifact(sha256=old_digest, payload=old)
        url = f"/api/redmine-agent/artifacts/{artifact_id}/download"
        owner = {"x-test-owner": "owner-a"}

        first = self.client.get(
            url, headers={**owner, "Range": "bytes=0-3", "If-Range": f'"{old_digest}"'}
        )
        self.assertEqual((first.status_code, first.content), (206, old[:4]))

        new = b"replacement revision\n" + old
        new_digest = hashlib.sha256(new).hexdigest()
        self.installed_path.write_bytes(new)
        from features.redmine.evidence.store import owner_evidence_store

        owner_evidence_store("owner-a").update_artifact(
            artifact_id, size_bytes=len(new), sha256=new_digest
        )

        stale = self.client.get(
            url, headers={**owner, "Range": "bytes=0-3", "If-Range": f'"{old_digest}"'}
        )
        self.assertEqual((stale.status_code, stale.content), (200, new))
        self.assertEqual(stale.headers.get("etag"), f'"{new_digest}"')
        self.assertEqual(stale.headers.get("x-evidence-sha256"), new_digest)
        self.assertIsNone(stale.headers.get("content-range"))

        fresh = self.client.get(
            url, headers={**owner, "Range": "bytes=0-3", "If-Range": f'"{new_digest}"'}
        )
        self.assertEqual((fresh.status_code, fresh.content), (206, new[:4]))
        self.assertEqual(fresh.headers.get("content-range"), f"bytes 0-3/{len(new)}")

    def test_download_reports_a_file_rewritten_during_the_copy_as_conflict(self):
        """复制期间原件被改写：非摘要判定的版本冲突，409 建议重读且不伪造摘要。"""
        payload = self.RESUME_PAYLOAD
        digest = hashlib.sha256(payload).hexdigest()
        artifact_id = self._install_download_artifact(sha256=digest, payload=payload)
        url = f"/api/redmine-agent/artifacts/{artifact_id}/download"
        original = evidence_files.evidence_file_version
        calls = {"count": 0}

        def _grow_after_first_version(handle):
            version = original(handle)
            calls["count"] += 1
            if calls["count"] == 1:
                with self.installed_path.open("ab") as extra:
                    extra.write(b"grew while copying")
            return version

        with patch.object(
            evidence_files, "evidence_file_version", side_effect=_grow_after_first_version
        ), _pinned_copies() as created:
            response = self.client.get(url, headers={"x-test-owner": "owner-a"})

        body = response.json()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(body["code"], "STATE_CONFLICT")
        self.assertNotIn("details", body)
        self.assertNotIn(digest, response.text)
        self.assertNotIn(payload[:8], response.content)
        self.assertEqual(_released(created), [])

    def test_download_keeps_the_original_filename_and_content_type(self):
        payload = self.RESUME_PAYLOAD
        digest = hashlib.sha256(payload).hexdigest()
        original_filename = "日志 版本(1).log"
        artifact_id = self._install_download_artifact(
            sha256=digest, payload=payload,
            original_filename=original_filename, content_type="text/plain",
        )

        response = self.client.get(
            f"/api/redmine-agent/artifacts/{artifact_id}/download",
            headers={"x-test-owner": "owner-a"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, payload)
        self.assertTrue(response.headers["content-type"].startswith("text/plain"))
        disposition = response.headers["content-disposition"]
        self.assertTrue(disposition.startswith("attachment;"))
        self.assertNotIn("resume.bin", disposition)
        encoded = disposition.split("filename*=UTF-8''", 1)[1]
        self.assertEqual(urllib.parse.unquote(encoded), sanitize_attachment_filename(original_filename))
        self.assertEqual(disposition, attachment_content_disposition(original_filename))

    def test_create_rejects_bad_download_policy(self):
        response = self.client.post(
            "/api/redmine-agent/issues/648526/evidence",
            json={"download": "everything"},
            headers={"x-test-owner": "owner-a"},
        )
        self.assertEqual(response.status_code, 422)

    def test_snapshot_cache_validates_owner_credentials_source_and_download_policy(self):
        from features.redmine.evidence.service import EvidenceAuthError, _OwnerCredentials
        from features.redmine.evidence.store import owner_evidence_store
        from foundation.observability.timestamps import utc_iso

        store = owner_evidence_store("owner-a")
        snapshot_id = self.snapshot["snapshot_id"]
        base_url = "https://redmine.example"
        retained = b'{"issue":{"id":648526}}'
        manifest = store.get_snapshot(snapshot_id)["manifest"]
        manifest["redmine_source"] = hashlib.sha256(base_url.encode()).hexdigest()
        store.update_snapshot(
            snapshot_id,
            fetched_at=utc_iso(),
            download_policy="analyzable",
            content_sha256=hashlib.sha256(retained).hexdigest(),
            manifest_json=manifest,
        )
        url = "/api/redmine-agent/issues/648526/evidence"
        check_source = AsyncMock(return_value=(retained, "application/json"))
        with (
            patch("features.redmine.evidence.service.owner_base_url", return_value=base_url),
            patch("features.redmine.evidence.service.load_owner_credentials", return_value=_OwnerCredentials(api_key="k")),
            patch.object(evidence_api.EvidenceFetcher, "_fetch_issue_json", check_source),
            patch.object(evidence_api, "start_evidence_fetch") as start,
        ):
            reused = self.client.post(url, json={"refresh": False, "download": "analyzable"})
            self.assertEqual(reused.status_code, 200)
            self.assertEqual(reused.json()["data"]["snapshot_id"], snapshot_id)
            self.assertTrue(reused.json()["data"]["cache_hit"])
            check_source.assert_awaited_once()
            start.assert_not_called()

            check_source.side_effect = EvidenceAuthError("Redmine read denied")
            unauthorized = self.client.post(url, json={"refresh": False, "download": "analyzable"})
            self.assertEqual(unauthorized.status_code, 401)
            start.assert_not_called()

            check_source.reset_mock()
            expanded = self.client.post(url, json={"refresh": False, "download": "all"})
            self.assertEqual(expanded.status_code, 202)
            self.assertNotEqual(expanded.json()["data"]["snapshot_id"], snapshot_id)
            check_source.assert_not_awaited()
            start.assert_called_once()

    def test_create_rejects_non_numeric_issue(self):
        response = self.client.post(
            "/api/redmine-agent/issues/not-an-issue/evidence",
            json={"download": "none"},
            headers={"x-test-owner": "owner-a"},
        )
        self.assertEqual(response.status_code, 422)

    def test_create_preflight_blocks_missing_credentials_without_snapshot(self):
        """凭据缺失时建快照前 4xx 快速失败，不留垃圾快照。"""
        from features.redmine.evidence.store import owner_evidence_store

        store = owner_evidence_store("owner-a")
        _owner_creds = __import__(
            "features.redmine.evidence.service", fromlist=["_OwnerCredentials"]
        )._OwnerCredentials
        before_ids = {
            item["snapshot_id"]
            for item in store.list_snapshots_for_issue(648526, limit=100)
        }
        with patch(
            "features.redmine.evidence.service.load_owner_credentials",
            lambda owner: _owner_creds(),
        ):
            response = self.client.post(
                "/api/redmine-agent/issues/648526/evidence",
                json={"download": "none", "refresh": True},
                headers={"x-test-owner": "owner-a"},
            )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(
            {
                item["snapshot_id"]
                for item in store.list_snapshots_for_issue(648526, limit=100)
            },
            before_ids,
        )

    def test_create_preflight_blocks_missing_base_url_without_snapshot(self):
        """base_url 缺失同样在建快照前 4xx 快速失败。"""
        from features.redmine.evidence.store import owner_evidence_store

        store = owner_evidence_store("owner-a")
        before_ids = {
            item["snapshot_id"]
            for item in store.list_snapshots_for_issue(648526, limit=100)
        }
        with patch("features.redmine.evidence.service.owner_base_url", lambda owner: ""):
            response = self.client.post(
                "/api/redmine-agent/issues/648526/evidence",
                json={"download": "none", "refresh": True},
                headers={"x-test-owner": "owner-a"},
            )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            {
                item["snapshot_id"]
                for item in store.list_snapshots_for_issue(648526, limit=100)
            },
            before_ids,
        )

    def test_dry_run_probes_issue_and_does_not_create_snapshot(self):
        from features.redmine.evidence.fetch import EvidenceFetcher
        from features.redmine.evidence.service import _OwnerCredentials
        from features.redmine.evidence.store import owner_evidence_store

        store = owner_evidence_store("owner-a")
        before = store.latest_snapshot_for_issue(123456)
        probe = AsyncMock(return_value=None)
        with patch(
            "features.redmine.evidence.service.owner_base_url",
            lambda owner: "https://redmine.example",
        ), patch(
            "features.redmine.evidence.service.load_owner_credentials",
            lambda owner: _OwnerCredentials(api_key="k"),
        ), patch.object(EvidenceFetcher, "probe_issue", probe):
            response = self.client.post(
                "/api/redmine-agent/issues/123456/evidence",
                json={"download": "all", "dry_run": True},
                headers={"x-test-owner": "owner-a"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["data"]["preconditions"]["issue_reference_valid"])
        probe.assert_awaited_once_with(123456)
        self.assertEqual(store.latest_snapshot_for_issue(123456), before)

    def test_preflight_owner_fetch_returns_base_url_when_configured(self):
        from features.redmine.evidence.service import preflight_owner_fetch

        with patch(
            "features.redmine.evidence.service.owner_base_url",
            lambda owner: "http://redmine.example/",
        ), patch(
            "features.redmine.evidence.service.load_owner_credentials",
            lambda owner: __import__(
                "features.redmine.evidence.service", fromlist=["_OwnerCredentials"]
            )._OwnerCredentials(api_key="k"),
        ):
            self.assertEqual(
                preflight_owner_fetch("owner-a"), "http://redmine.example/"
            )


@pytest.mark.parametrize("tz", [None, timezone.utc])
def test_recent_snapshots_are_fresh(tz):
    stamp = (datetime.now(tz) - timedelta(seconds=10)).isoformat()
    assert _snapshot_fresh({"fetched_at": stamp}, 300)


@pytest.mark.parametrize(("tz", "minutes"), [(None, -15), (timezone.utc, -15), (timezone.utc, 15)])
def test_old_future_snapshots_are_not_fresh(tz, minutes):
    stamp = (datetime.now(tz) + timedelta(minutes=minutes)).isoformat()
    assert not _snapshot_fresh({"fetched_at": stamp}, 300)


def test_invalid_snapshot_is_not_fresh():
    assert not _snapshot_fresh({"fetched_at": "invalid"}, 300)

if __name__ == "__main__":
    unittest.main()
