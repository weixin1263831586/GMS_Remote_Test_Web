"""重启对账：无执行者的中间态证据快照必须进入 interrupted 终态。"""

from pathlib import Path

from features.redmine.evidence.fetch import (
    _ACTIVE_FETCH_SNAPSHOTS,
    reconcile_interrupted_fetches,
)
from features.redmine.evidence.service import (
    wait_for_snapshot,
)
from features.redmine.evidence.store import EvidenceStore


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
