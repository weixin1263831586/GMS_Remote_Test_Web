"""Batch search reads artifact paths through one snapshot-scoped query.

``search_api`` needs the on-disk location of every artifact while
``list_artifacts`` correctly withholds those fields from every response. These
tests pin the repository read that bridges them: one query per snapshot, the
same row order as ``list_artifacts``, unchanged multi-artifact/partial-coverage
semantics, and no path leaking into a search payload.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from features.redmine.evidence import fetch as evidence_fetch
from features.redmine.evidence import search_api as evidence_search_api
from features.redmine.evidence.search_api import _search_all_evidence
from features.redmine.evidence.store import EvidenceStore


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


# ---------------------------------------------------------------- query shape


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


# ------------------------------------------------ payload/ordering invariants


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


# ------------------------------------------------- semantic/behavior retention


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
            id=owner, username=owner, role="user",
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
        evidence_search_api, "_get_snapshot",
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


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
