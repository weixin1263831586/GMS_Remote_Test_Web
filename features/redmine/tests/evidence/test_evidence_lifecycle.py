"""证据快照生命周期与重启对账：终态不可复活，无执行者中间态进入 interrupted 终态。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from features.redmine.evidence.fetch import (
    _ACTIVE_FETCH_SNAPSHOTS,
    INTERMEDIATE_FETCH_STATUSES,
    reconcile_interrupted_fetches,
)
from features.redmine.evidence.service import wait_for_snapshot
from features.redmine.evidence.store import (
    EVIDENCE_SNAPSHOT,
    TERMINAL_SNAPSHOT_STATUSES,
    EvidenceStore,
)
from foundation.task_runtime.lifecycle import (
    TaskPhase,
    can_cancel,
    can_resume,
    is_terminal,
    registered_task_kinds,
)


class EvidenceSnapshotContractTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_evidence_snapshot_is_a_registered_task_kind(self):
        self.assertIn("evidence_snapshot", registered_task_kinds())

    def test_terminal_statuses_include_restart_reconciliation_result(self):
        # 重启对账写入 interrupted；它必须和其他终态一样可被保留策略回收，
        # 否则中断的快照会永久占用磁盘。
        self.assertEqual(
            ("failed", "interrupted", "partial", "ready"),
            TERMINAL_SNAPSHOT_STATUSES,
        )
        for status in TERMINAL_SNAPSHOT_STATUSES:
            self.assertTrue(is_terminal("evidence_snapshot", status))

    def test_active_statuses_are_resumable_and_not_sweepable(self):
        self.assertEqual(
            ("downloading", "fetching", "queued"),
            INTERMEDIATE_FETCH_STATUSES,
        )
        for status in INTERMEDIATE_FETCH_STATUSES:
            self.assertTrue(can_resume("evidence_snapshot", status))
            self.assertTrue(can_cancel("evidence_snapshot", status))
            self.assertFalse(is_terminal("evidence_snapshot", status))
        # 进行中与终态两个集合互斥，合起来是全部状态词汇。
        self.assertEqual(set(), set(INTERMEDIATE_FETCH_STATUSES) & set(TERMINAL_SNAPSHOT_STATUSES))
        self.assertEqual(
            set(EVIDENCE_SNAPSHOT.phases),
            set(INTERMEDIATE_FETCH_STATUSES) | set(TERMINAL_SNAPSHOT_STATUSES),
        )

    def test_phases_map_snapshot_states(self):
        self.assertIs(EVIDENCE_SNAPSHOT.phase("queued"), TaskPhase.QUEUED)
        self.assertIs(EVIDENCE_SNAPSHOT.phase("downloading"), TaskPhase.RUNNING)
        self.assertIs(EVIDENCE_SNAPSHOT.phase("partial"), TaskPhase.PARTIAL)
        self.assertIs(EVIDENCE_SNAPSHOT.phase("interrupted"), TaskPhase.FAILED)

    def test_terminal_snapshot_cannot_be_revived(self):
        store = EvidenceStore(self.root)
        snapshot = store.create_snapshot(issue_id=1)
        snapshot_id = snapshot["snapshot_id"]

        store.update_snapshot(snapshot_id, status="fetching")
        store.update_snapshot(snapshot_id, status="ready")

        with self.assertRaisesRegex(ValueError, "cannot become fetching"):
            store.update_snapshot(snapshot_id, status="fetching")
        with self.assertRaisesRegex(ValueError, "cannot become partial"):
            store.update_snapshot(snapshot_id, status="partial")
        self.assertEqual(store.get_snapshot(snapshot_id)["status"], "ready")

    def test_terminal_snapshot_may_be_rewritten_as_itself(self):
        store = EvidenceStore(self.root)
        snapshot_id = store.create_snapshot(issue_id=2)["snapshot_id"]
        store.update_snapshot(snapshot_id, status="failed")

        # 同终态重写（例如补充错误信息）不是状态迁移。
        store.update_snapshot(
            snapshot_id,
            status="failed",
            error_json=[{"stage": "issue", "message": "retry detail"}],
        )

        stored = store.get_snapshot(snapshot_id)
        self.assertEqual(stored["status"], "failed")
        self.assertEqual(stored["errors"][0]["message"], "retry detail")

    def test_active_snapshot_can_still_fail_from_any_stage(self):
        store = EvidenceStore(self.root)
        snapshot_id = store.create_snapshot(issue_id=3)["snapshot_id"]

        store.update_snapshot(snapshot_id, status="failed")
        self.assertEqual(store.get_snapshot(snapshot_id)["status"], "failed")

    def test_interrupted_snapshot_stays_interrupted(self):
        store = EvidenceStore(self.root)
        snapshot_id = store.create_snapshot(issue_id=4)["snapshot_id"]
        store.update_snapshot(snapshot_id, status="interrupted")

        with self.assertRaisesRegex(ValueError, "cannot become ready"):
            store.update_snapshot(snapshot_id, status="ready")


# ==== Restart Reconciliation Recovery Tests ====


def _make_intermediate(owner_root: Path) -> str:
    store = EvidenceStore(owner_root)
    snapshot = store.create_snapshot(issue_id=648526, download_policy="all")
    store.update_snapshot(snapshot["snapshot_id"], status="downloading")
    return snapshot["snapshot_id"]


def test_orphaned_intermediate_snapshot_is_marked_interrupted(tmp_path):
    orphan_id = _make_intermediate(tmp_path / "owner-a")
    # 无 evidence.sqlite3 的杂散目录必须被忽略，不得因对账新建存储。
    (tmp_path / "owner-stray").mkdir()

    reconciled = reconcile_interrupted_fetches(tmp_path)

    assert reconciled == [{"owner": "owner-a", "snapshot_id": orphan_id}]
    row = EvidenceStore(tmp_path / "owner-a").get_snapshot(orphan_id)
    assert row["status"] == "interrupted"
    assert row["errors"][-1]["stage"] == "fetch"
    assert "重新发起抓取" in row["errors"][-1]["message"]
    # 幂等：再次对账没有新的中间态可标记。
    assert reconcile_interrupted_fetches(tmp_path) == []


def test_active_fetch_untouched_and_interrupted_is_terminal(tmp_path, monkeypatch):
    owner_root = tmp_path / "owner-a"
    active_id = _make_intermediate(owner_root)
    _ACTIVE_FETCH_SNAPSHOTS.add(("owner-a", active_id))
    try:
        assert reconcile_interrupted_fetches(tmp_path) == []
        assert (
            EvidenceStore(owner_root).get_snapshot(active_id)["status"]
            == "downloading"
        )
    finally:
        _ACTIVE_FETCH_SNAPSHOTS.discard(("owner-a", active_id))

    store = EvidenceStore(owner_root)
    monkeypatch.setattr(
        "features.redmine.evidence.service.owner_evidence_store",
        lambda _owner: store,
    )
    store.update_snapshot(active_id, status="interrupted")
    snapshot = wait_for_snapshot("owner-a", active_id, timeout_seconds=0.1)
    assert snapshot["status"] == "interrupted"


if __name__ == "__main__":
    unittest.main()
