"""跨快照派生解析与检索索引复用（内容寻址）的行为契约。

派生（转码 / OCR / 压缩包解包与成员索引）只依赖原件字节，因此同一 owner
的同一 issue、同一附件、同一 SHA-256 的终态快照已派生出文本时，新快照发布
自己的独立副本而不重复派生。全部使用本地假 Redmine，覆盖：

- 同字节：第二快照不重复解析，但持有自己的派生文本副本（源快照可被回收）；
- 压缩包成员索引 sidecar 一并复用，``artifact_char_index`` 语义不变；
- 字节变化（新摘要）一律重新解析，绝不复用旧渲染；
- 跨 owner / 非终态源快照 / 未完成派生（missing）都不复用；
- 复用保留 ``partial`` 与告警，不把"未索引"读成"不存在"；
- 源派生文本在复用竞态中消失时回退为完整解析（一致性兜底）；
- 复用结果仍不向客户端暴露服务器内部路径。
"""

from __future__ import annotations

import asyncio
import shutil
import unittest
import zipfile
from unittest.mock import patch

from features.redmine.evidence import derivation_reuse
from features.redmine.tests.evidence.test_evidence_incremental_refresh import (
    ISSUE_ID,
    LOG_ATTACHMENT,
    NOTE_ATTACHMENT,
    FakeIncrementalRedmine,
)
from features.redmine.tests.evidence.test_evidence_pipeline import EvidencePipelineFixture


ARCHIVE_ATTACHMENT = 880003
ARCHIVE_MEMBER_TEXT = "testsuite failure in member\n" * 8


def _zip_payload() -> bytes:
    import io

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("test_result.xml", "<testsuite><testcase name='a'/></testsuite>")
        archive.writestr("summary.txt", ARCHIVE_MEMBER_TEXT)
    return buffer.getvalue()


class _ArchiveRedmine(FakeIncrementalRedmine):
    """增量假站点 + 一个真实压缩包附件（成员索引 sidecar 需要可复用）。"""

    def __init__(self):
        super().__init__()
        # A native UTF-8 attachment is read directly and has no derived file.
        del self.attachments[str(NOTE_ATTACHMENT)]
        self.attachments[str(LOG_ATTACHMENT)]["payload"] = ("AssertionError first body\n" * 32).encode("utf-16")
        self.attachments[str(ARCHIVE_ATTACHMENT)] = {
            "filename": "evidence.zip",
            "content_type": "application/zip",
            "payload": _zip_payload(),
            "etag": '"zip-v1"',
            "query": "",
            "deny_status": 0,
            "redirect_target": False,
            "partial_status": 0,
        }


def _artifact(store, snapshot_id: str, attachment_id: int) -> dict:
    artifacts = {
        str(item["attachment_id"]): item for item in store.list_artifacts(snapshot_id)
    }
    return artifacts[str(attachment_id)]


def _internal_paths(store, snapshot_id: str) -> dict[str, dict[str, str]]:
    return store._internal_artifact_paths(snapshot_id)


class DerivationReuseTests(EvidencePipelineFixture, unittest.TestCase):

    def setUp(self):
        super().setUp()
        # 计数真实解析调用：复用生效时这些函数一次都不该被调用。
        self.derive_calls = 0
        self.archive_calls = 0

    def _fetch(self, *, owner: str = "owner-a") -> dict:
        from features.redmine.evidence import fetch as evidence_fetch

        real_text = evidence_fetch.derive_text_file
        real_archive = evidence_fetch.extract_zip_derived_text

        def counting_text(*args, **kwargs):
            self.derive_calls += 1
            return real_text(*args, **kwargs)

        def counting_archive(*args, **kwargs):
            self.archive_calls += 1
            return real_archive(*args, **kwargs)

        fetcher = evidence_fetch.EvidenceFetcher(owner)
        # fetch 模块按名字绑定了派生函数，必须替换该模块的引用。
        with patch.object(evidence_fetch, "derive_text_file", counting_text), patch.object(
            evidence_fetch, "extract_zip_derived_text", counting_archive
        ):
            snapshot = fetcher.create_snapshot(ISSUE_ID, download="all")
            return asyncio.run(fetcher.run(snapshot))

    def _store(self, owner: str = "owner-a"):
        from features.redmine.evidence.store import owner_evidence_store

        return owner_evidence_store(owner)

    def _run(self, *, owner: str = "owner-a", server_factory=_ArchiveRedmine) -> tuple[dict, dict]:
        with server_factory() as server, self._patched_config(server.base_url):
            first = self._fetch(owner=owner)
            second = self._fetch(owner=owner)
        return first, second

    def test_same_bytes_reuse_derivation_and_keep_independent_copy(self):
        first, second = self._run()
        store = self._store()

        self.assertEqual(first["status"], "ready")
        self.assertEqual(second["status"], "ready")
        # 第一个快照真正解析一次文本、一次压缩包；第二个全部复用。
        self.assertEqual(self.derive_calls, 1)
        self.assertEqual(self.archive_calls, 1)

        first_log = _artifact(store, first["snapshot_id"], LOG_ATTACHMENT)
        second_log = _artifact(store, second["snapshot_id"], LOG_ATTACHMENT)
        self.assertEqual(first_log["derived_status"], "ready")
        self.assertEqual(second_log["derived_status"], "ready")
        first_rel = _internal_paths(store, first["snapshot_id"])[first_log["artifact_id"]]
        second_rel = _internal_paths(store, second["snapshot_id"])[second_log["artifact_id"]]
        self.assertNotEqual(first_rel["derived_text_path"], second_rel["derived_text_path"])
        first_text = store.resolve_internal(first_rel["derived_text_path"])
        second_text = store.resolve_internal(second_rel["derived_text_path"])
        self.assertEqual(first_text.read_bytes(), second_text.read_bytes())

    def test_archive_member_index_sidecar_is_reused(self):
        first, second = self._run()
        store = self._store()

        self.assertEqual(_artifact(store, first["snapshot_id"], ARCHIVE_ATTACHMENT)["derived_status"], "ready")
        second_artifact = _artifact(store, second["snapshot_id"], ARCHIVE_ATTACHMENT)
        self.assertEqual(second_artifact["derived_status"], "ready")
        second_rel = _internal_paths(store, second["snapshot_id"])[second_artifact["artifact_id"]]
        second_text = store.resolve_internal(second_rel["derived_text_path"])
        # 成员索引 sidecar 随派生文本一起复制：后续读取仍能按成员定位。
        self.assertIn("<<<zip-member-v2:", second_text.read_text(encoding="utf-8"))
        sidecar = second_text.with_name(f"{second_text.name}.idx.json")
        self.assertTrue(sidecar.is_file())
        self.assertEqual(second_rel["derived_text_path"].count(first["snapshot_id"]), 0)

    def test_source_snapshot_removal_keeps_reused_copy_readable(self):
        first, second = self._run()
        store = self._store()

        # 保留策略删除源快照目录后，第二快照的副本必须独立可读。
        shutil.rmtree(store.snapshot_dir(first))
        second_log = _artifact(store, second["snapshot_id"], LOG_ATTACHMENT)
        second_rel = _internal_paths(store, second["snapshot_id"])[second_log["artifact_id"]]
        text = store.resolve_internal(second_rel["derived_text_path"])
        self.assertTrue(text.is_file())
        self.assertIn("AssertionError", text.read_text(encoding="utf-8"))

    def test_changed_bytes_never_reuse_previous_derivation(self):
        with _ArchiveRedmine() as server, self._patched_config(server.base_url):
            first = self._fetch()
            # 同一附件 id、不同字节与校验器：摘要变化必须重新解析。
            changed = ("ANR in com.example (changed body)\n" * 16).encode("utf-16")
            server.set_payload(LOG_ATTACHMENT, changed, '"log-v2"')
            second = self._fetch()
        store = self._store()

        self.assertEqual(first["status"], "ready")
        self.assertEqual(second["status"], "ready")
        # 日志被重新转码：第二个快照的文本必须反映新字节。
        second_log = _artifact(store, second["snapshot_id"], LOG_ATTACHMENT)
        second_rel = _internal_paths(store, second["snapshot_id"])[second_log["artifact_id"]]
        text = store.resolve_internal(second_rel["derived_text_path"]).read_text(encoding="utf-8")
        self.assertIn("ANR in com.example", text)
        self.assertNotIn("AssertionError", text)

    def test_no_cross_owner_derivation_reuse(self):
        with _ArchiveRedmine() as server, self._patched_config(server.base_url):
            self._fetch(owner="owner-a")
            self._fetch(owner="owner-b")

        # owner-b 的存储里没有 owner-a 的行，复用不可能发生：两边各解析一次。
        self.assertEqual(self.derive_calls, 2)
        self.assertEqual(self.archive_calls, 2)

    def test_missing_derivation_is_not_reused(self):
        store = self._store()
        source = {
            "artifact_id": "art_source",
            "attachment_id": str(LOG_ATTACHMENT),
            "sha256": "a" * 64,
            "derived_text_path": "",
            "derived_status": "missing",
            "error": "派生 UTF-8 文本失败: OSError",
        }
        with patch.object(
            store, "ready_artifacts_by_digest", return_value=[source]
        ):
            reused = derivation_reuse.reuse_derivation(
                store,
                artifact_id="art_target",
                snapshot_rel="1/ev_target",
                issue_id=1,
                attachment_id=str(LOG_ATTACHMENT),
                sha256="a" * 64,
            )
        self.assertIsNone(reused)

    def test_partial_derivation_keeps_warning_when_reused(self):
        store = self._store()
        root = store.evidence_dir / "1" / "ev_source" / "derived"
        root.mkdir(parents=True, exist_ok=True)
        source_text = root / "art_source.txt"
        source_text.write_text("indexed member only\n", encoding="utf-8")
        source = {
            "artifact_id": "art_source",
            "attachment_id": str(ARCHIVE_ATTACHMENT),
            "sha256": "b" * 64,
            "derived_text_path": "1/ev_source/derived/art_source.txt",
            "derived_status": "partial",
            "error": "成员 huge.log 起超出 256000000 字符派生预算，其余成员未计入索引",
        }
        with patch.object(store, "ready_artifacts_by_digest", return_value=[source]):
            reused = derivation_reuse.reuse_derivation(
                store,
                artifact_id="art_target",
                snapshot_rel="1/ev_target",
                issue_id=1,
                attachment_id=str(ARCHIVE_ATTACHMENT),
                sha256="b" * 64,
            )
        self.assertIsNotNone(reused)
        rel, status, note, budget = reused
        self.assertEqual(status, "partial")
        self.assertIn("派生预算", note)
        # 复用副本携带源派生实际使用的预算，不冒充当前预算下的结果。
        self.assertEqual(budget, 0)
        copied = store.resolve_internal(rel)
        self.assertTrue(copied.is_file())
        self.assertEqual(copied.read_text(encoding="utf-8"), "indexed member only\n")

    def test_vanished_source_falls_back_to_full_derivation(self):
        store = self._store()
        source = {
            "artifact_id": "art_source",
            "attachment_id": str(LOG_ATTACHMENT),
            "sha256": "c" * 64,
            "derived_text_path": "1/ev_source/derived/art_source.txt",
            "derived_status": "ready",
            "error": "",
        }
        with patch.object(store, "ready_artifacts_by_digest", return_value=[source]):
            reused = derivation_reuse.reuse_derivation(
                store,
                artifact_id="art_target",
                snapshot_rel="1/ev_target",
                issue_id=1,
                attachment_id=str(LOG_ATTACHMENT),
                sha256="c" * 64,
            )
        self.assertIsNone(reused)

    def test_reuse_never_exposes_internal_paths_in_api_payload(self):
        _, second = self._run()
        store = self._store()

        artifacts = store.list_artifacts(second["snapshot_id"])
        self.assertTrue(artifacts)
        for artifact in artifacts:
            self.assertNotIn("stored_path", artifact)
            self.assertNotIn("derived_text_path", artifact)
        # 复用不改变快照内的稳定顺序（按创建时间、artifact id）。
        self.assertEqual(
            [item["artifact_id"] for item in artifacts],
            [item["artifact_id"] for item in store.list_artifacts(second["snapshot_id"])],
        )

    def test_derivation_reuse_skips_active_or_failed_snapshots(self):
        """活动/失败快照的派生物不得作为复用来源（隔离在 SQL 层）。"""
        store = self._store()
        snapshot = store.create_snapshot(issue_id=ISSUE_ID, download_policy="none")
        artifact = store.create_artifact(
            snapshot_id=snapshot["snapshot_id"],
            attachment_id=str(LOG_ATTACHMENT),
            filename="logcat.log",
            original_filename="logcat.log",
            content_type="text/plain",
            kind="text",
        )
        store.update_artifact(
            artifact["artifact_id"],
            status="ready",
            sha256="d" * 64,
            size_bytes=4,
            stored_path="",
            derived_text_path="",
            derived_status="ready",
        )
        # 快照仍是 queued（非终态）：检索不到候选。
        candidates = store.ready_artifacts_by_digest(
            issue_id=ISSUE_ID,
            attachment_id=str(LOG_ATTACHMENT),
            sha256="d" * 64,
        )
        self.assertEqual(candidates, [])
        store.update_snapshot(snapshot["snapshot_id"], status="failed")
        candidates = store.ready_artifacts_by_digest(
            issue_id=ISSUE_ID,
            attachment_id=str(LOG_ATTACHMENT),
            sha256="d" * 64,
        )
        self.assertEqual(candidates, [])

    def test_digest_lookup_is_scoped_to_issue_and_attachment(self):
        store = self._store()
        snapshot = store.create_snapshot(issue_id=ISSUE_ID, download_policy="none")
        store.update_snapshot(snapshot["snapshot_id"], status="ready")
        artifact = store.create_artifact(
            snapshot_id=snapshot["snapshot_id"],
            attachment_id=str(LOG_ATTACHMENT),
            filename="logcat.log",
            original_filename="logcat.log",
            content_type="text/plain",
            kind="text",
        )
        store.update_artifact(
            artifact["artifact_id"],
            status="ready",
            sha256="e" * 64,
            size_bytes=4,
            derived_text_path="1/x/derived/y.txt",
            derived_status="ready",
        )
        self.assertEqual(
            len(store.ready_artifacts_by_digest(
                issue_id=ISSUE_ID,
                attachment_id=str(LOG_ATTACHMENT),
                sha256="E" * 64,
            )),
            1,
        )
        self.assertEqual(
            store.ready_artifacts_by_digest(
                issue_id=ISSUE_ID + 1,
                attachment_id=str(LOG_ATTACHMENT),
                sha256="e" * 64,
            ),
            [],
        )
        self.assertEqual(
            store.ready_artifacts_by_digest(
                issue_id=ISSUE_ID,
                attachment_id=str(NOTE_ATTACHMENT),
                sha256="e" * 64,
            ),
            [],
        )
        self.assertEqual(
            store.ready_artifacts_by_digest(
                issue_id=ISSUE_ID,
                attachment_id=str(LOG_ATTACHMENT),
                sha256="e" * 64,
                exclude_snapshot_id=snapshot["snapshot_id"],
            ),
            [],
        )
