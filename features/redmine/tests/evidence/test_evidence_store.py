"""Evidence store retention, attachment lookup, snapshot-state, task projection, and index rebuild contracts."""

from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
import time
import unittest
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock
from unittest.mock import patch

import pytest

from features.redmine.evidence import fetch as evidence_fetch
from features.redmine.evidence import store as evidence_store
from features.redmine.evidence.archives import extract_zip_derived_text
from features.redmine.evidence.search_api import _search_all_evidence
from features.redmine.evidence.service import snapshot_completeness
from features.redmine.evidence.store import EvidenceStore
from foundation.storage.database import open_write_sqlite
from foundation.task_runtime.mirror import bind_task_registry, flush_task_outbox, stage_task_mirror
from foundation.task_runtime.registry import TaskRegistry


class EvidenceRetentionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = EvidenceStore(Path(self._tmp.name))
        # 隔离限频状态：create_snapshot 内嵌的限频触发在测试里跳过，
        # 由用例直接调 apply_retention 断言。
        reset = mock.patch.object(evidence_store, "_last_retention_sweep", time.monotonic())
        reset.start()
        self.addCleanup(reset.stop)

    def _backdate(self, snapshot_id: str, days: float) -> None:
        created = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
        with self.store._lock, self.store._connect() as conn:
            conn.execute(
                "UPDATE redmine_evidence_snapshots SET created_at = ? "
                "WHERE snapshot_id = ?",
                (created, snapshot_id),
            )

    def _snapshot_dir(self, issue_id: int, snapshot_id: str) -> Path:
        directory = self.store.evidence_dir / str(issue_id) / snapshot_id
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "issue.json").write_text("{}", encoding="utf-8")
        return directory

    def test_beyond_per_issue_limit_recycles_oldest(self):
        with mock.patch.dict(
            os.environ, {"GMS_EVIDENCE_MAX_SNAPSHOTS_PER_ISSUE": "2"}
        ):
            old = self.store.create_snapshot(issue_id=1)
            middle = self.store.create_snapshot(issue_id=1)
            newest = self.store.create_snapshot(issue_id=1)
            for snapshot in (old, middle, newest):
                self.store.update_snapshot(snapshot["snapshot_id"], status="ready")
            old_dir = self._snapshot_dir(1, old["snapshot_id"])
            middle_dir = self._snapshot_dir(1, middle["snapshot_id"])
            newest_dir = self._snapshot_dir(1, newest["snapshot_id"])

            stats = self.store.apply_retention()

        self.assertEqual(stats["deleted_snapshots"], 1)
        self.assertFalse(old_dir.exists())
        self.assertTrue(middle_dir.exists())
        self.assertTrue(newest_dir.exists())
        self.assertIsNone(self.store.get_snapshot(old["snapshot_id"]))
        self.assertIsNotNone(self.store.get_snapshot(newest["snapshot_id"]))

    def test_age_cutoff_recycles_old_ready_snapshots(self):
        with mock.patch.dict(os.environ, {"GMS_EVIDENCE_RETENTION_DAYS": "1"}):
            victim = self.store.create_snapshot(issue_id=7)
            keep = self.store.create_snapshot(issue_id=7)
            for snapshot in (victim, keep):
                self.store.update_snapshot(snapshot["snapshot_id"], status="ready")
            self._backdate(victim["snapshot_id"], days=2)
            victim_artifact = self.store.create_artifact(
                snapshot_id=victim["snapshot_id"],
                attachment_id="42",
                filename="uart.log",
                original_filename="uart.log",
                content_type="text/plain",
                kind="log",
            )
            victim_dir = self._snapshot_dir(7, victim["snapshot_id"])

            stats = self.store.apply_retention()

        self.assertEqual(stats["deleted_snapshots"], 1)
        self.assertFalse(victim_dir.exists())
        self.assertIsNone(self.store.get_snapshot(victim["snapshot_id"]))
        self.assertIsNone(self.store.get_artifact(victim_artifact["artifact_id"]))
        self.assertIsNotNone(self.store.get_snapshot(keep["snapshot_id"]))

    def test_active_snapshots_are_never_recycled(self):
        with mock.patch.dict(os.environ, {"GMS_EVIDENCE_RETENTION_DAYS": "1"}):
            fetching = self.store.create_snapshot(issue_id=3)
            queued = self.store.create_snapshot(issue_id=4)
            self.store.update_snapshot(fetching["snapshot_id"], status="fetching")
            self.store.update_snapshot(queued["snapshot_id"], status="queued")
            for snapshot in (fetching, queued):
                self._backdate(snapshot["snapshot_id"], days=30)

            stats = self.store.apply_retention()

        self.assertEqual(stats["deleted_snapshots"], 0)
        self.assertIsNotNone(self.store.get_snapshot(fetching["snapshot_id"]))
        self.assertIsNotNone(self.store.get_snapshot(queued["snapshot_id"]))

    def test_orphan_snapshot_dirs_are_swept(self):
        orphans = self._snapshot_dir(9, "ev_orphan_no_db_row")
        old = time.time() - 3 * 24 * 60 * 60
        os.utime(orphans, (old, old))
        referenced = self.store.create_snapshot(issue_id=9)
        self.store.update_snapshot(referenced["snapshot_id"], status="ready")
        referenced_dir = self._snapshot_dir(9, referenced["snapshot_id"])
        os.utime(referenced_dir, (old, old))
        fresh_orphan = self._snapshot_dir(9, "ev_orphan_fresh")

        stats = self.store.apply_retention()

        self.assertFalse(orphans.exists())
        self.assertTrue(referenced_dir.exists())
        self.assertTrue(fresh_orphan.exists())
        self.assertGreaterEqual(stats["removed_dirs"], 1)

    def test_maybe_apply_retention_rate_limits(self):
        with mock.patch.dict(os.environ, {"GMS_EVIDENCE_RETENTION_DAYS": "1"}):
            victim = self.store.create_snapshot(issue_id=11)
            self.store.update_snapshot(victim["snapshot_id"], status="ready")
            self._backdate(victim["snapshot_id"], days=5)

            first = evidence_store.maybe_apply_retention(self.store, min_interval=0)
            self.assertIsNotNone(first)
            self.assertEqual(first["deleted_snapshots"], 1)

            again = self.store.create_snapshot(issue_id=11)
            self.store.update_snapshot(again["snapshot_id"], status="ready")
            self._backdate(again["snapshot_id"], days=5)

            # 限频窗口内顺带触发不执行（返回 None，快照保留）。
            skipped = evidence_store.maybe_apply_retention(self.store)
            self.assertIsNone(skipped)
            self.assertIsNotNone(self.store.get_snapshot(again["snapshot_id"]))


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(evidence_store, "utc_iso", lambda: "2026-10-27T10:00:00Z")
    return evidence_store.EvidenceStore(tmp_path)


def _artifact(store, snapshot, monkeypatch, artifact_id):
    monkeypatch.setattr(evidence_store, "new_artifact_id", lambda: artifact_id)
    return store.create_artifact(
        snapshot_id=snapshot["snapshot_id"],
        attachment_id="123",
        filename="log.txt",
        original_filename="log.txt",
        content_type="text/plain",
        kind="text",
    )


def test_default_lookup_uses_newest_snapshot_when_older_download_finishes_late(store, monkeypatch):
    old = store.create_snapshot(issue_id=1)
    new = store.create_snapshot(issue_id=1)
    newest = _artifact(store, new, monkeypatch, "art_a")
    older = _artifact(store, old, monkeypatch, "art_z")

    assert store.latest_snapshot_for_issue(1)["snapshot_id"] == new["snapshot_id"]
    assert store.get_artifact_by_attachment_id("123") == newest
    assert store.get_artifact_by_attachment_id("123", snapshot_id=old["snapshot_id"]) == older


def test_scoped_lookup_uses_insertion_order_for_same_second_rows(store, monkeypatch):
    snapshot = store.create_snapshot(issue_id=1)
    _artifact(store, snapshot, monkeypatch, "art_z")
    newest = _artifact(store, snapshot, monkeypatch, "art_a")

    assert store.get_artifact_by_attachment_id("123", snapshot_id=snapshot["snapshot_id"]) == newest
    assert store.get_artifact_by_attachment_id("123") == newest


def test_lookup_does_not_cross_attachment_or_snapshot_scope(store, monkeypatch):
    snapshot = store.create_snapshot(issue_id=1)
    _artifact(store, snapshot, monkeypatch, "art_a")

    assert store.get_artifact_by_attachment_id("456") is None
    assert store.get_artifact_by_attachment_id("123", snapshot_id="ev_missing") is None


def _ready_snapshot(store: EvidenceStore, **fields):
    snapshot = store.create_snapshot(issue_id=648526, download_policy="all")
    store.update_snapshot(
        snapshot["snapshot_id"],
        status="ready",
        content_sha256="a" * 64,
        **fields,
    )
    return store.get_snapshot(snapshot["snapshot_id"])


def test_derivation_gap_keeps_original_ready_and_flags_derived_dimension(tmp_path):
    store = EvidenceStore(tmp_path / "owner")
    snapshot = _ready_snapshot(store, error_json=[{"stage": "derive", "message": "OCR 失败"}])
    created = store.create_artifact(
        snapshot_id=snapshot["snapshot_id"],
        attachment_id="776657",
        filename="shot.png",
        original_filename="shot.png",
        content_type="image/png",
        kind="image",
    )
    store.update_artifact(
        created["artifact_id"],
        status="ready",
        derived_status="missing",
        derived_text_path="",
    )

    flags = snapshot_completeness(snapshot, store.list_artifacts(snapshot["snapshot_id"]))
    # 原件维度全绿；只有派生维度如实为缺口。
    assert flags["issue"] and flags["journals"] and flags["requested_downloads"]
    assert flags["derived_text"] is False
    artifact = store.get_artifact(created["artifact_id"])
    assert artifact["status"] == "ready"
    assert artifact["derived_status"] == "missing"
    assert artifact["text_available"] is False


def test_download_gap_pulls_snapshot_partial_and_requested_downloads_false(tmp_path):
    store = EvidenceStore(tmp_path / "owner")
    snapshot = store.create_snapshot(issue_id=648526, download_policy="all")
    store.update_snapshot(
        snapshot["snapshot_id"],
        status="partial",
        content_sha256="b" * 64,
        error_json=[{"stage": "download", "message": "附件 HTTP 500"}],
    )
    snapshot = store.get_snapshot(snapshot["snapshot_id"])

    flags = snapshot_completeness(snapshot, [])
    assert flags["issue"] and flags["journals"]
    assert flags["requested_downloads"] is False


def test_failed_snapshot_is_never_fully_complete(tmp_path):
    store = EvidenceStore(tmp_path / "owner")
    snapshot = store.create_snapshot(issue_id=648526, download_policy="none")
    store.update_snapshot(
        snapshot["snapshot_id"],
        status="failed",
        error_json=[{"stage": "issue", "message": "Redmine 不可达"}],
    )
    snapshot = store.get_snapshot(snapshot["snapshot_id"])

    flags = snapshot_completeness(snapshot, [])
    assert flags["issue"] is False and flags["journals"] is False
    assert not all(flags.values())


def test_derived_warning_only_lives_in_derived_dimension(tmp_path):
    """derived_status=partial（索引不完整）不改变原件与下载维度。"""
    store = EvidenceStore(tmp_path / "owner")
    snapshot = _ready_snapshot(store, error_json=[{"stage": "derive", "message": "成员超限"}])
    flags = snapshot_completeness(snapshot, [])

    assert flags["issue"] and flags["requested_downloads"]
    assert flags["derived_text"] is False
    # 对照：快照没有 derive 阶段错误时派生维度为 True。
    clean = _ready_snapshot(store)
    assert snapshot_completeness(clean, [])["derived_text"] is True


# ==== Evidence Task Projection Tests ====


def test_committed_evidence_snapshot_is_projected_and_a_rollback_is_not(tmp_path):
    registry = TaskRegistry(tmp_path / "tasks.db")
    bind_task_registry(registry)
    owner = tmp_path / "owner-a"
    try:
        store = EvidenceStore(owner)
        snapshot = store.create_snapshot(issue_id=7, actor_id="actor-a")
        records = registry.list_tasks(owner_id="owner-a", kind="evidence_snapshot")
        assert [(r.status, r.actor_id) for r in records] == [("queued", "actor-a")]

        conn = open_write_sqlite(store.db_path)
        conn.execute("BEGIN")
        stage_task_mirror(
            conn,
            "evidence_snapshot",
            snapshot["snapshot_id"],
            owner_id="owner-a",
            actor_id="actor-a",
            status="fetching",
        )
        conn.rollback()
        conn.close()
        flush_task_outbox(store.db_path)

        records = registry.list_tasks(owner_id="owner-a", kind="evidence_snapshot")
        assert [record.status for record in records] == ["queued"]
    finally:
        bind_task_registry(None)


# ==== Search-Time Index Rebuild Tests ====


ISSUE_ID = 880100
MARKER = "AssertionError expected <true> but was <false>"


def _zip_payload(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, body in members.items():
            archive.writestr(name, body)
    return buffer.getvalue()


def _snapshot(store: EvidenceStore, payload: bytes, *, kind: str = "archive") -> tuple[dict, dict]:
    """One ready snapshot holding one real stored original of ``payload``."""
    snapshot = store.create_snapshot(issue_id=ISSUE_ID, download_policy="all")
    snapshot_id = snapshot["snapshot_id"]
    store.update_snapshot(
        snapshot_id,
        status="ready",
        content_sha256="c" * 64,
        manifest_json={
            "issue_id": ISSUE_ID,
            "subject": "index rebuild",
            "description": "no marker here",
            "journals": [],
            "attachments": [],
        },
        attachment_count=1,
    )
    artifact = store.create_artifact(
        snapshot_id=snapshot_id,
        attachment_id="771001",
        filename="evidence.zip",
        original_filename="evidence.zip",
        content_type="application/zip",
        kind=kind,
        declared_size=len(payload),
    )
    relative = f"{ISSUE_ID}/{snapshot_id}/attachments/{artifact['artifact_id']}/evidence.zip"
    target = store.resolve_internal(relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    store.update_artifact(
        artifact["artifact_id"],
        status="ready",
        size_bytes=len(payload),
        sha256=hashlib.sha256(payload).hexdigest(),
        stored_path=relative,
    )
    return store.get_snapshot(snapshot_id), store.get_artifact(artifact["artifact_id"])


def _legacy_partial(
    store: EvidenceStore, snapshot: dict, artifact: dict, *, error: str, budget: int,
) -> None:
    """Record a derivation produced by an older deployment (explicit budget)."""
    source = store.resolve_internal(
        store._internal_artifact_paths(snapshot["snapshot_id"])[artifact["artifact_id"]][
            "stored_path"
        ]
    )
    with patch.object(evidence_fetch, "DERIVED_TEXT_MAX_CHARS", budget), patch(
        "features.redmine.evidence.archives.DERIVED_TEXT_MAX_CHARS", budget
    ), patch("features.redmine.evidence.text.DERIVED_TEXT_MAX_CHARS", budget):
        derived, note = extract_zip_derived_text(
            store, artifact["artifact_id"], f"{ISSUE_ID}/{snapshot['snapshot_id']}", source,
        )
    assert derived, "the legacy budget must still produce an index for this fixture"
    store.update_artifact(
        artifact["artifact_id"],
        derived_text_path=derived,
        derived_status="partial",
        derived_budget=budget,
        error="; ".join(part for part in (error, note) if part),
    )


def _derivation_calls(monkeypatch) -> list[int]:
    calls: list[int] = []
    real = evidence_fetch.extract_zip_derived_text

    def counting(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    # fetch 模块按名字绑定派生函数，替换该模块的引用即可计数真实调用。
    monkeypatch.setattr(evidence_fetch, "extract_zip_derived_text", counting)
    return calls


def test_current_budget_index_is_never_re_parsed_again(tmp_path, monkeypatch):
    """Already-current rows stop the rebuild: repeated searches derive once."""
    store = EvidenceStore(tmp_path / "owner-current")
    snapshot, artifact = _snapshot(
        store, _zip_payload({"small.txt": b"ok-text", "big.txt": b"z" * 200})
    )
    _legacy_partial(
        store, snapshot, artifact, error="旧部署派生预算不足", budget=60,
    )
    calls = _derivation_calls(monkeypatch)

    search = _search_all_evidence(store, store.get_snapshot(snapshot["snapshot_id"]), [MARKER], 20, 0)
    assert search["queries"][0]["total"] == 0
    first = store.get_artifact(artifact["artifact_id"])
    # 旧预算下跳过的成员在本次重建里完整入索引：索引真正前进后才允许 ready。
    assert first["derived_status"] == "ready"
    assert calls == [1]

    for _ in range(3):
        _search_all_evidence(store, store.get_snapshot(snapshot["snapshot_id"]), [MARKER], 20, 0)
    after = store.get_artifact(artifact["artifact_id"])
    assert calls == [1], "a current index was re-derived on a later search"
    assert after["derived_status"] == first["derived_status"]
    text = store.resolve_internal(
        store._internal_artifact_paths(snapshot["snapshot_id"])[artifact["artifact_id"]][
            "derived_text_path"
        ]
    ).read_text(encoding="utf-8")
    # 两个成员都进了索引（成员名以 v2 帧头编码），说明重建真的覆盖了旧预算
    # 跳过的那个成员，而不是仅换了状态字段。
    assert text.count("<<<zip-member-v2:") == 2, text[:80]
    assert "ok-text" in text and "z" * 200 in text


def test_rebuild_keeps_partial_while_a_coverage_gap_note_remains(tmp_path, monkeypatch):
    """新派生有文本但仍有有效覆盖缺口时，不得升 ready。

    旧读端有一条与预算无关的覆盖限制（成员数量上限）留在 error 里。
    重建后本次派生没有新告警，但那条缺口并未被本次读取覆盖到：
    ``derived_status`` 必须由"实际有文本"与"仍有效的覆盖告警"共同决定。
    """
    store = EvidenceStore(tmp_path / "owner-gap")
    snapshot, artifact = _snapshot(
        store, _zip_payload({"small.txt": b"ok-text"})
    )
    gap = "成员数量超出单包限制，索引不完整"
    _legacy_partial(store, snapshot, artifact, error=gap, budget=60)
    _derivation_calls(monkeypatch)

    _search_all_evidence(store, store.get_snapshot(snapshot["snapshot_id"]), [MARKER], 20, 0)

    rebuilt = store.get_artifact(artifact["artifact_id"])
    assert rebuilt["derived_status"] == "partial", rebuilt
    assert gap in rebuilt["error"]
    assert rebuilt["text_available"] is True
    # 再次搜索不再重复解析：本轮预算已记录，状态不会再变。
    calls = _derivation_calls(monkeypatch)
    _search_all_evidence(store, store.get_snapshot(snapshot["snapshot_id"]), [MARKER], 20, 0)
    assert calls == []
    assert store.get_artifact(artifact["artifact_id"])["derived_status"] == "partial"


def test_rebuild_keeps_partial_when_retained_skip_evidence_still_current(tmp_path, monkeypatch):
    """旧跳过证据仍指向当前预算、而本次重跑没有新告警时，不得升 ready。

    构造：行上保留了引用当前预算的"声明大小超预算未提取"结论（另一条读端
    路径判定、重建不会重新评估），本次重建在一份可提取的原始件上成功产出
    文本且 note 为空。若只看新 note，这里会错误地宣称为完整索引。
    """
    store = EvidenceStore(tmp_path / "owner-current-skip")
    snapshot, artifact = _snapshot(store, _zip_payload({"small.txt": b"ok-text"}))
    skip = (
        f"1 个成员按压缩包声明大小超过 {evidence_fetch.DERIVED_TEXT_MAX_CHARS} "
        "字符派生预算，未提取"
    )
    store.update_artifact(
        artifact["artifact_id"],
        derived_status="partial",
        derived_budget=0,  # 迁移前的旧行：预算未知，重建一次
        error=skip,
    )
    calls = _derivation_calls(monkeypatch)

    _search_all_evidence(store, store.get_snapshot(snapshot["snapshot_id"]), [MARKER], 20, 0)

    assert calls == [1], "the rebuild must still run once for a pre-migration row"
    rebuilt = store.get_artifact(artifact["artifact_id"])
    assert rebuilt["text_available"] is True
    assert rebuilt["derived_status"] == "partial", rebuilt
    assert skip in rebuilt["error"]


def test_rebuild_replaces_a_stale_budget_note(tmp_path, monkeypatch):
    """预算相关的旧结论由本次重建重新判定，不残留在 error 里。"""
    store = EvidenceStore(tmp_path / "owner-budget")
    snapshot, artifact = _snapshot(
        store, _zip_payload({"small.txt": b"ok-text", "big.txt": b"z" * 200})
    )
    _legacy_partial(store, snapshot, artifact, error="历史预算截断", budget=60)
    _derivation_calls(monkeypatch)

    _search_all_evidence(store, store.get_snapshot(snapshot["snapshot_id"]), [MARKER], 20, 0)

    rebuilt = store.get_artifact(artifact["artifact_id"])
    assert rebuilt["derived_status"] == "ready"
    assert "派生预算" not in str(rebuilt["error"])


def test_rebuild_is_snapshot_scoped_and_owner_isolated(tmp_path):
    """重建只影响本快照；其它快照与其它 owner 的行保持原状。"""
    store = EvidenceStore(tmp_path / "owner-a")
    payload = _zip_payload({"small.txt": b"ok-text", "big.txt": b"z" * 200})
    snapshot, artifact = _snapshot(store, payload)
    _legacy_partial(store, snapshot, artifact, error="历史预算截断", budget=60)

    other_snapshot, other_artifact = _snapshot(store, payload)
    _legacy_partial(store, other_snapshot, other_artifact, error="历史预算截断", budget=60)

    foreign = EvidenceStore(tmp_path / "owner-b")
    foreign_snapshot, foreign_artifact = _snapshot(foreign, payload)
    _legacy_partial(foreign, foreign_snapshot, foreign_artifact, error="历史预算截断", budget=60)

    evidence_fetch.repair_budget_indexes(store, store.get_snapshot(snapshot["snapshot_id"]))

    assert store.get_artifact(artifact["artifact_id"])["derived_status"] == "ready"
    assert store.get_artifact(other_artifact["artifact_id"])["derived_status"] == "partial"
    assert foreign.get_artifact(foreign_artifact["artifact_id"])["derived_status"] == "partial"


def test_rebuild_bookkeeping_never_reaches_callers(tmp_path):
    """derived_budget 与内部路径不进入附件/检索载荷。"""
    store = EvidenceStore(tmp_path / "owner-payload")
    snapshot, artifact = _snapshot(store, _zip_payload({"small.txt": b"ok-text"}))
    _legacy_partial(store, snapshot, artifact, error="历史预算截断", budget=60)
    evidence_fetch.repair_budget_indexes(store, store.get_snapshot(snapshot["snapshot_id"]))

    for item in store.list_artifacts(snapshot["snapshot_id"]):
        assert "derived_budget" not in item
        assert "stored_path" not in item
        assert "derived_text_path" not in item
    serialized = json.dumps(
        _search_all_evidence(store, store.get_snapshot(snapshot["snapshot_id"]), [MARKER], 20, 0),
        ensure_ascii=False,
    )
    for leaked in ("derived_budget", "stored_path", "derived_text_path", "/evidence/"):
        assert leaked not in serialized


if __name__ == "__main__":
    unittest.main()
