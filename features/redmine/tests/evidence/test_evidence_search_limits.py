"""Evidence search limits, repository batch reads, and streaming boundary coverage tests."""

from __future__ import annotations

import asyncio
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest

from features.redmine.evidence import fetch as evidence_fetch
from features.redmine.evidence import search_api as evidence_search_api
from features.redmine.evidence.search_api import _search_all_evidence
from features.redmine.evidence.service import zip_member_block
from features.redmine.evidence.store import EvidenceStore


class _FakeRequest:
    def __init__(self, content_type="application/json", payload=None, form_data=None):
        self.headers = {"content-type": content_type}
        self._payload = payload or {}
        self._form = form_data or {}

    async def json(self):
        return self._payload

    async def form(self):
        return self._form


class EvidenceSearchLimitTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = EvidenceStore(Path(self._tmp.name))
        snapshot = self.store.create_snapshot(issue_id=648526, download_policy="all")
        self.snapshot = snapshot

        # 文本类附件：raw 原文可被兜底检索。
        self.text_artifact = self.store.create_artifact(
            snapshot_id=snapshot["snapshot_id"],
            attachment_id="9001",
            filename="logcat.txt",
            original_filename="logcat.txt",
            content_type="text/plain",
            kind="text",
        )
        self.text_rel = "648526/logcat.txt"
        self._write(self.text_rel, "boot ok\nNEEDLE-IN-RAW-TEXT\nshutdown\n")
        self.store.update_artifact(
            self.text_artifact["artifact_id"], status="ready", stored_path=self.text_rel
        )

        # 图片附件：raw 原文即使包含关键词也必须被跳过。
        self.image_artifact = self.store.create_artifact(
            snapshot_id=snapshot["snapshot_id"],
            attachment_id="9002",
            filename="screenshot.png",
            original_filename="screenshot.png",
            content_type="image/png",
            kind="image",
        )
        self.image_rel = "648526/screenshot.png"
        self._write(self.image_rel, "NEEDLE-IN-IMAGE-RAW should never match")
        self.store.update_artifact(
            self.image_artifact["artifact_id"], status="ready", stored_path=self.image_rel
        )

        # 大文本附件：命中点在 1MB 窗口之外。
        self.big_artifact = self.store.create_artifact(
            snapshot_id=snapshot["snapshot_id"],
            attachment_id="9003",
            filename="huge.log",
            original_filename="huge.log",
            content_type="text/plain",
            kind="log",
        )
        self.big_rel = "648526/huge.log"
        filler = "x" * 1024 + "\n"
        self._write(self.big_rel, filler * 1100 + "NEEDLE-BEYOND-CAP\n")
        self.store.update_artifact(
            self.big_artifact["artifact_id"], status="ready", stored_path=self.big_rel
        )

    def _write(self, rel: str, text: str) -> None:
        path = self.store.evidence_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def _add_text_artifact(
        self, attachment_id: str, filename: str, content: str, kind: str = "log"
    ):
        rel = f"648526/{filename}"
        self._write(rel, content)
        artifact = self.store.create_artifact(
            snapshot_id=self.snapshot["snapshot_id"],
            attachment_id=attachment_id,
            filename=filename,
            original_filename=filename,
            content_type="text/plain",
            kind=kind,
        )
        self.store.update_artifact(
            artifact["artifact_id"], status="ready", stored_path=rel
        )
        return artifact

    def _search(self, needle: str):
        manifest = {"description": f"issue description {needle}-in-description", "journals": []}
        with patch.object(evidence_search_api, "require_agent_scope", lambda _scope: lambda _request: None), \
                patch.object(evidence_search_api, "_owner", return_value="owner-search-test"), \
                patch.object(evidence_search_api, "_get_snapshot", return_value={**self.snapshot, "manifest": manifest}), \
                patch.object(evidence_search_api, "owner_evidence_store", lambda _owner: self.store):
            return asyncio.run(
                evidence_search_api.search_evidence(
                    self.snapshot["snapshot_id"], request=_FakeRequest(), q=needle, limit=10
                )
            )

    def test_text_kind_raw_fallback_still_matches(self):
        result = self._search("NEEDLE-IN-RAW-TEXT")
        self.assertTrue(result["success"])
        paths = [m["kind"] for m in result["data"]["matches"]]
        self.assertIn("artifact", paths)

    def test_non_text_kind_raw_fallback_is_skipped(self):
        result = self._search("NEEDLE-IN-IMAGE-RAW")
        matches = result["data"]["matches"]
        # 描述命中保留；image 原文不得参与匹配。
        self.assertTrue(all(m["kind"] == "description" for m in matches))

    def test_match_beyond_one_megabyte_is_found(self):
        # 回归：1MiB 前缀窗口之外的命中（日志尾部）同样可见。
        result = self._search("NEEDLE-BEYOND-CAP")
        kinds = [m["kind"] for m in result["data"]["matches"]]
        self.assertIn("artifact", kinds)
        self.assertTrue(result["data"]["coverage_complete"])
        self.assertGreater(result["data"]["total_bytes"], 1024 * 1024)
        self.assertEqual(
            result["data"]["scanned_bytes"], result["data"]["total_bytes"]
        )

    def test_all_occurrences_are_reported(self):
        # 回归：旧实现每文件只报首个命中，多次异常看不见。
        self._add_text_artifact("9101", "multi.log", "boom\nfirst\nboom\nsecond\nboom\nlast\n")
        result = self._search("boom")
        artifacts = [m for m in result["data"]["matches"] if m["kind"] == "artifact"]
        self.assertEqual(len(artifacts), 3)
        self.assertEqual([m["char_index"] for m in artifacts], [0, 11, 23])

    def test_case_insensitive_by_default(self):
        self._add_text_artifact("9102", "case.log", "boot ok\nKernel panic: LmKd killed process\n")
        result = self._search("lmkd killed")
        artifacts = [m for m in result["data"]["matches"] if m["kind"] == "artifact"]
        self.assertEqual(len(artifacts), 1)
        # snippet 保留原文大小写。
        self.assertIn("LmKd killed process", artifacts[0]["snippet"])

    def test_limit_boundary_reports_limited(self):
        self._add_text_artifact("9103", "limit.log", "hit\n" * 8)
        result = self._search("hit")
        data = result["data"]
        self.assertEqual(len(data["matches"]), 9)  # 8 artifact + 1 description
        self.assertFalse(data["limited"])
        self._add_text_artifact("9104", "limit2.log", "hit\n" * 12)
        result = self._search("hit")
        data = result["data"]
        self.assertEqual(len(data["matches"]), 10)
        self.assertTrue(data["limited"])


# ==== Batch Search Repository Reads Tests ====


MARKER = "AssertionError expected <true> but was <false>"


def _snapshot(store: EvidenceStore, *, artifacts: int, issue_id: int = 700200) -> dict:
    snapshot = store.create_snapshot(issue_id=issue_id, download_policy="all")
    store.update_snapshot(
        snapshot["snapshot_id"],
        status="ready",
        content_sha256="a" * 64,
        manifest_json={
            "issue_id": issue_id,
            "subject": "batch search",
            "description": "no marker here",
            "journals": [{"id": 1, "user_name": "u", "notes": "journal body"}],
            "attachments": [],
        },
        attachment_count=artifacts,
        journal_count=1,
    )
    for index in range(artifacts):
        payload = f"{MARKER} in artifact {index}\nsecond line\n".encode()
        artifact = store.create_artifact(
            snapshot_id=snapshot["snapshot_id"],
            attachment_id=str(900100 + index),
            filename=f"logcat-{index}.log",
            original_filename=f"logcat-{index}.log",
            content_type="text/plain",
            kind="log",
            declared_size=len(payload),
        )
        rel = (
            f"{issue_id}/{snapshot['snapshot_id']}/attachments/"
            f"{artifact['artifact_id']}/logcat-{index}.log"
        )
        target = store.resolve_internal(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        store.update_artifact(
            artifact["artifact_id"],
            status="ready",
            size_bytes=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
            stored_path=rel,
        )
    return store.get_snapshot(snapshot["snapshot_id"])


def _count_connections(store: EvidenceStore) -> tuple[list[int], pytest.MonkeyPatch]:
    """Record how many SQLite connections a code path opens."""
    real_connect = store._connect
    calls: list[int] = []

    def counting():
        calls.append(1)
        return real_connect()

    patcher = pytest.MonkeyPatch()
    patcher.setattr(store, "_connect", counting)
    return calls, patcher


def test_search_opens_a_constant_number_of_connections(tmp_path):
    """逐附件开库会让连接数随附件线性增长；这里必须与附件数无关。"""

    def run(artifact_count: int) -> int:
        store = EvidenceStore(tmp_path / f"owner-{artifact_count}")
        snapshot = _snapshot(store, artifacts=artifact_count)
        calls, patcher = _count_connections(store)
        try:
            data = _search_all_evidence(store, snapshot, [MARKER], 20, 0)
        finally:
            patcher.undo()
        assert data["queries"][0]["total"] == artifact_count
        return len(calls)

    few = run(2)
    many = run(8)
    assert few == many, f"connection count scaled with artifacts: {few} vs {many}"
    # 快照级读取：list_artifacts + 内部路径，各一次；其余为常量开销。
    assert many <= 6


def test_repair_reads_paths_once_for_the_whole_snapshot(tmp_path):
    store = EvidenceStore(tmp_path / "owner-repair")
    snapshot = _snapshot(store, artifacts=6)
    calls, patcher = _count_connections(store)
    try:
        evidence_fetch.repair_budget_indexes(store, snapshot)
    finally:
        patcher.undo()

    # 6 个附件都不满足修复条件：不应产生任何逐附件查询。
    assert len(calls) <= 3, f"repair opened {len(calls)} connections for 6 artifacts"


def test_repair_runs_before_search_reuses_internal_reads(tmp_path, monkeypatch):
    store = EvidenceStore(tmp_path / "owner-order")
    snapshot = _snapshot(store, artifacts=3)
    order: list[str] = []
    real_repair = evidence_fetch.repair_budget_indexes

    def tracking_repair(store_arg, snapshot_arg):
        order.append("repair")
        return real_repair(store_arg, snapshot_arg)

    monkeypatch.setattr(evidence_fetch, "repair_budget_indexes", tracking_repair)
    store_call_order = order
    real_list = store.list_artifacts

    def tracking_list(snapshot_id):
        store_call_order.append("list_artifacts")
        return real_list(snapshot_id)

    monkeypatch.setattr(store, "list_artifacts", tracking_list)
    _search_all_evidence(store, snapshot, [MARKER], 20, 0)

    assert order[0] == "repair"
    # 修复之后再进入扫描：list_artifacts 至少被调用一次且在 repair 之后。
    assert "list_artifacts" in order[1:]


def test_internal_paths_stay_out_of_artifact_payloads(tmp_path):
    store = EvidenceStore(tmp_path / "owner-paths")
    snapshot = _snapshot(store, artifacts=4)
    snapshot_id = snapshot["snapshot_id"]

    for artifact in store.list_artifacts(snapshot_id):
        assert "stored_path" not in artifact
        assert "derived_text_path" not in artifact

    internal = store._internal_artifact_paths(snapshot_id)
    assert set(internal) == {
        str(item["artifact_id"]) for item in store.list_artifacts(snapshot_id)
    }
    assert all(entry["stored_path"] for entry in internal.values())

    data = _search_all_evidence(store, snapshot, [MARKER], 20, 0)
    serialized = json.dumps(data, ensure_ascii=False)
    assert "attachments/" not in serialized
    assert "/evidence/" not in serialized
    assert "stored_path" not in serialized
    assert "derived_text_path" not in serialized


def test_internal_read_keeps_list_artifacts_order(tmp_path):
    store = EvidenceStore(tmp_path / "owner-order-rows")
    snapshot = _snapshot(store, artifacts=5)
    snapshot_id = snapshot["snapshot_id"]

    listed = [str(item["artifact_id"]) for item in store.list_artifacts(snapshot_id)]
    internal = list(store._internal_artifact_paths(snapshot_id))
    assert internal == listed


def test_multi_artifact_hits_references_and_offsets_stable(tmp_path):
    store = EvidenceStore(tmp_path / "owner-multi")
    snapshot = _snapshot(store, artifacts=4)

    full = _search_all_evidence(store, snapshot, [MARKER], 20, 0)
    page = _search_all_evidence(store, snapshot, [MARKER], 2, 1)

    assert full["queries"][0]["total"] == 4
    assert full["queries"][0]["returned"] == 4
    assert not full["queries"][0]["truncated"]
    assert full["total_occurrences"] == 4
    assert full["coverage_complete"] is True

    # 每个命中都带快照/附件维度的稳定引用与内容修订号。
    for entry in full["queries"][0]["matches"]:
        assert entry["source"] == "redmine_evidence"
        assert entry["snapshot_id"] == snapshot["snapshot_id"]
        assert entry["artifact_id"]
        assert entry["source_revision"]
        reference = json.loads(entry["reference"])
        assert reference[0] == snapshot["snapshot_id"]
        assert reference[2] == entry["artifact_id"]

    # 分页窗口沿用同一展示序列：offset=1、limit=2 取自同一有序结果。
    reference_ids = [entry["artifact_id"] for entry in full["queries"][0]["matches"]]
    page_ids = [entry["artifact_id"] for entry in page["queries"][0]["matches"]]
    assert page_ids == reference_ids[1:3]
    assert page["queries"][0]["offset"] == 1
    assert page["queries"][0]["next_offset"] == 3
    assert page["queries"][0]["truncated"] is True
    # per-artifact 计数是 raw 命中数，分页不影响。
    assert page["artifact_hits"] == full["artifact_hits"]


def test_partial_coverage_semantics_retained(tmp_path):
    store = EvidenceStore(tmp_path / "owner-partial")
    snapshot = _snapshot(store, artifacts=3)
    snapshot_id = snapshot["snapshot_id"]
    healthy = store.list_artifacts(snapshot_id)[0]

    # 一个附件派生索引不完整：仍可检索，但必须如实降级覆盖率。
    # 错误文案刻意不含预算标记，避免触发 repair_budget_indexes 的重建。
    other = store.list_artifacts(snapshot_id)[1]
    store.update_artifact(
        other["artifact_id"],
        derived_status="partial",
        error="成员数量超出单包限制，索引不完整",
    )
    data = _search_all_evidence(store, snapshot, [MARKER], 20, 0)
    assert data["coverage_complete"] is True
    assert data["index_complete"] is False
    assert any(
        warning["artifact_id"] == other["artifact_id"]
        for warning in data["index_warnings"]
    )
    # 不完整附件的命中仍然返回，绝不静默丢弃。
    assert any(
        entry["artifact_id"] == other["artifact_id"]
        for entry in data["queries"][0]["matches"]
    )

    # 文本类附件既无派生也无原件路径：覆盖不完整，但不阻断其它附件。
    store.update_artifact(healthy["artifact_id"], stored_path="")
    missing = _search_all_evidence(store, snapshot, [MARKER], 20, 0)
    assert missing["coverage_complete"] is False
    assert len(missing["queries"][0]["matches"]) == 2


def test_artifact_filter_still_scopes_results(tmp_path):
    store = EvidenceStore(tmp_path / "owner-filter")
    snapshot = _snapshot(store, artifacts=3)
    target = store.list_artifacts(snapshot["snapshot_id"])[2]

    data = _search_all_evidence(
        store, snapshot, [MARKER], 20, 0, artifact_filter=target["artifact_id"],
    )

    matches = data["queries"][0]["matches"]
    assert [entry["artifact_id"] for entry in matches] == [target["artifact_id"]]
    assert data["filters"]["artifact"] == target["artifact_id"]
    # 过滤后覆盖率不再声称完整（未扫描的部分不能当作不存在）。
    assert data["source_coverage_complete"] is False


def test_search_does_not_mutate_owner_scope(tmp_path):
    """内部读取必须留在本 owner 的 store 内，不会跨 owner 取路径。"""
    store = EvidenceStore(tmp_path / "owner-scope")
    snapshot = _snapshot(store, artifacts=2)
    other = EvidenceStore(tmp_path / "owner-other")

    assert other._internal_artifact_paths(snapshot["snapshot_id"]) == {}
    data = _search_all_evidence(store, snapshot, [MARKER], 20, 0)
    assert data["queries"][0]["total"] == 2


def test_batch_endpoint_payload_has_no_internal_paths(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from features.auth import CurrentUser

    store = EvidenceStore(tmp_path / "owner-batch")
    snapshot = _snapshot(store, artifacts=3)

    app = FastAPI()

    @app.middleware("http")
    async def authenticate(request, call_next):
        owner = request.headers.get("x-test-owner", "owner-batch")
        request.state.current_user = CurrentUser(
            id=owner,
            username=owner,
            role="user",
            extra_permissions=frozenset({"redmine.read", "artifacts.read_own"}),
            resource_owner_id=owner,
        )
        request.state.auth_method = "session"
        return await call_next(request)

    app.include_router(evidence_search_api.router)
    monkeypatch.setattr(
        evidence_search_api, "owner_evidence_store", lambda owner: store,
    )
    monkeypatch.setattr(
        evidence_search_api,
        "_get_snapshot",
        lambda owner, snapshot_id: snapshot,
    )
    client = TestClient(app)
    try:
        response = client.post(
            f"/api/redmine-agent/evidence/{snapshot['snapshot_id']}/search/batch",
            json={"queries": [MARKER], "per_query_limit": 10},
            headers={"x-test-owner": "owner-batch"},
        )
    finally:
        client.close()

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    data = body["data"]
    assert data["queries"][0]["total"] == 3
    serialized = json.dumps(body, ensure_ascii=False)
    assert "stored_path" not in serialized
    assert "/evidence/" not in serialized


# ==== Search Streaming & Stream Boundary Tests ====


class BatchEvidenceSearchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = EvidenceStore(Path(tmp.name))
        self.snapshot = self.store.create_snapshot(issue_id=1, download_policy="all")
        self.manifest = {}

    def _artifact(self, text, *, archive=False):
        filename = "logs.zip" if archive else "case.log"
        artifact = self.store.create_artifact(
            snapshot_id=self.snapshot["snapshot_id"],
            attachment_id="1",
            filename=filename,
            original_filename=filename,
            content_type="application/zip" if archive else "text/plain",
            kind="archive" if archive else "log",
        )
        rel = f"{artifact['artifact_id']}.txt"
        path = self.store.resolve_internal(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        self.store.update_artifact(
            artifact["artifact_id"],
            status="ready",
            stored_path=rel,
            derived_text_path=rel if archive else "",
        )

    def _batch(self, queries, limit=1, offset=0):
        with patch.object(evidence_search_api, "require_agent_scope", lambda scope: lambda request: None), \
                patch.object(evidence_search_api, "_owner", return_value="test-owner"), \
                patch.object(evidence_search_api, "_get_snapshot", return_value={**self.snapshot, "manifest": self.manifest}), \
                patch.object(evidence_search_api, "owner_evidence_store", return_value=self.store):
            result = asyncio.run(
                evidence_search_api.search_evidence_batch(
                    self.snapshot["snapshot_id"],
                    evidence_search_api.BatchSearchRequest(
                        queries=queries, per_query_limit=limit, per_query_offset=offset
                    ),
                    object(),
                )
            )
        return result["data"]

    def test_frequent_term_does_not_hide_rare_term_in_same_chunk(self):
        self._artifact("frequent\n" * 50 + "rare\n")
        data = self._batch(["frequent", "rare"])
        rows = {row["query"]: row for row in data["queries"]}
        self.assertTrue(rows["frequent"]["truncated"])
        self.assertEqual(rows["rare"]["total"], 1)
        self.assertIn("rare", rows["rare"]["matches"][0]["snippet"])
        self.assertTrue(data["coverage_complete"])

    def test_rare_term_is_found_after_multiple_chunks(self):
        self._artifact("frequent\n" * 100000 + "rare\n")
        data = self._batch(["frequent", "rare", "absent"])
        rows = {row["query"]: row for row in data["queries"]}
        self.assertEqual(rows["rare"]["total"], 1)
        self.assertEqual(rows["absent"]["total"], 0)
        self.assertTrue(data["coverage_complete"])
        self.assertEqual(data["scanned_bytes"], data["total_bytes"])

    def test_overlapping_and_case_equivalent_queries_are_independent(self):
        self._artifact("error: closed\n")
        data = self._batch(["error", "error: closed", "ERROR", "closed"])
        self.assertTrue(all(row["total"] == 1 for row in data["queries"]))
        self.assertTrue(data["index_complete"])

    def test_manifest_uses_independent_budgets_and_overlap_matching(self):
        self.manifest = {"description": "error: closed\n" * 50 + "rare\n"}
        data = self._batch(["error", "error: closed", "rare"])
        rows = {row["query"]: row for row in data["queries"]}
        self.assertTrue(rows["error"]["truncated"])
        self.assertTrue(rows["error: closed"]["truncated"])
        self.assertEqual(rows["rare"]["total"], 1)

    def test_zip_members_share_remaining_query_budgets(self):
        self._artifact(
            zip_member_block("first.log", "frequent\n" * 50)
            + zip_member_block("second.log", "rare\n"),
            archive=True,
        )
        data = self._batch(["frequent", "rare"])
        rare = next(row for row in data["queries"] if row["query"] == "rare")
        self.assertEqual(rare["matches"][0]["zip_member"], "second.log")
        self.assertEqual(rare["matches"][0]["line"], 1)
        self.assertTrue(data["coverage_complete"])

    def test_page_limit_does_not_stop_matching_before_eof(self):
        self._artifact("hit\n" * 100)
        data = self._batch(["hit"])
        self.assertEqual(data["scanned_bytes"], data["total_bytes"])
        self.assertTrue(data["coverage_complete"])
        self.assertTrue(data["index_complete"])
        self.assertEqual(data["queries"][0]["total"], 100)
        self.assertEqual(data["queries"][0]["next_offset"], 1)
        page = self._batch(["hit"], offset=99)["queries"][0]
        self.assertEqual(page["matches"][0]["char_index"], 396)
        self.assertIsNone(page["next_offset"])


class TextStreamSearchTests(unittest.TestCase):
    def test_chunk_boundaries_preserve_offsets_lines_and_full_context(self):
        text = "prefix\nerror: closed\naaab\nERROR suffix" + "x" * 30
        for chunk_size in (1, 3, 7, 16, 100):
            with self.subTest(chunk_size=chunk_size):
                hits = evidence_search_api._scan_text_multi(
                    (text[i : i + chunk_size] for i in range(0, len(text), chunk_size)),
                    ["error", "error: closed", "aa"],
                    stop_after=100,
                    context=6,
                    with_lines=True,
                )
                by_query = {
                    needle: [occ for query, occ in hits if query == needle]
                    for needle in ("error", "error: closed", "aa")
                }
                self.assertEqual([occ.line for occ in by_query["error"]], [2, 4])
                self.assertEqual(len(by_query["error: closed"]), 1)
                self.assertEqual(len(by_query["aa"]), 2)
                for query, occ in hits:
                    self.assertEqual(text[occ.offset : occ.offset + len(query)].lower(), query.lower())
                    self.assertEqual(occ.snippet, text[max(0, occ.offset - 6) : occ.offset + len(query) + 6])

    def test_utf8_bytes_split_across_file_chunks_keep_character_offsets(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "utf8.log"
            text = "前缀\n错误 error: closed\n"
            path.write_text(text, encoding="utf-8")
            with patch.object(evidence_search_api, "_SEARCH_CHUNK_BYTES", 3):
                hits, complete, scanned, size = evidence_search_api._scan_file_multi(
                    path, ["error", "error: closed"], stop_after=10,
                )
            self.assertTrue(complete)
            self.assertEqual(scanned, size)
            self.assertEqual([occ.offset for _, occ in hits], [text.index("error")] * 2)


if __name__ == "__main__":
    unittest.main()
