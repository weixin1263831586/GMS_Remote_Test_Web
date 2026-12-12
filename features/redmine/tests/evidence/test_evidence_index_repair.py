"""Search-time index rebuild: one budget change, one real derivation.

``repair_budget_indexes`` runs on every evidence search because an older
deployment could only index part of an archive. Two properties must hold
together, and both are fault-tested here against real archives:

- a row whose recorded derivation already ran under the current budget is
  never re-parsed again (the rebuild must reach a new state or stop, not repeat
  the same full parse on every query);
- a rebuild that now produces text still may not claim ``ready`` while a
  retained note reports evidence the index does not cover: completeness is
  decided by the text plus the coverage warnings that remain valid.

Isolation is part of the contract: the rebuild is snapshot-scoped, a foreign
owner's store is never touched, and neither the recorded budget nor the
internal paths leave the process.
"""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from unittest.mock import patch

from features.redmine.evidence import fetch as evidence_fetch
from features.redmine.evidence.archives import extract_zip_derived_text
from features.redmine.evidence.search_api import _search_all_evidence
from features.redmine.evidence.store import EvidenceStore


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


# ------------------------------------------------------- no-progress guard


def _drop_budget_column(db_path) -> None:
    """Turn a current store into a pre-migration one (real DB fault setup)."""
    import sqlite3

    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute(
                "ALTER TABLE redmine_evidence_artifacts DROP COLUMN derived_budget"
            )
    finally:
        conn.close()


def test_pre_migration_rows_are_rebuilt_once_and_schema_is_idempotent(tmp_path):
    """无 derived_budget 列的旧库：迁移幂等，旧行只重建一次。"""
    store = EvidenceStore(tmp_path / "owner-legacy")
    snapshot, artifact = _snapshot(store, _zip_payload({"small.txt": b"ok-text"}))
    store.update_artifact(
        artifact["artifact_id"],
        derived_status="missing",
        error="跳过 1 个超阈值 zip 成员，检索索引不完整",
    )
    _drop_budget_column(store.db_path)

    reopened = EvidenceStore(store.db_path.parent)
    # 迁移幂等：同一库再次打开（另一进程的启动路径）不报错也不丢行。
    again = EvidenceStore(store.db_path.parent)
    reopened_row = reopened.get_artifact(artifact["artifact_id"])
    assert reopened_row is not None and again is not None
    internals = reopened._internal_artifact_paths(snapshot["snapshot_id"])
    assert internals[artifact["artifact_id"]]["derived_budget"] == 0

    evidence_fetch.repair_budget_indexes(
        reopened, reopened.get_snapshot(snapshot["snapshot_id"])
    )
    rebuilt = reopened.get_artifact(artifact["artifact_id"])
    assert rebuilt["derived_status"] == "ready"
    assert (
        reopened._internal_artifact_paths(snapshot["snapshot_id"])[artifact["artifact_id"]][
            "derived_budget"
        ]
        == evidence_fetch.DERIVED_TEXT_MAX_CHARS
    )
    # 第二次修复在同一预算下不再重跑：迁移后不会每次启动都重新解包。
    before = reopened.resolve_internal(
        reopened._internal_artifact_paths(snapshot["snapshot_id"])[artifact["artifact_id"]][
            "derived_text_path"
        ]
    ).read_bytes()
    evidence_fetch.repair_budget_indexes(
        reopened, reopened.get_snapshot(snapshot["snapshot_id"])
    )
    assert reopened.get_artifact(artifact["artifact_id"])["derived_status"] == "ready"
    assert reopened.resolve_internal(
        reopened._internal_artifact_paths(snapshot["snapshot_id"])[artifact["artifact_id"]][
            "derived_text_path"
        ]
    ).read_bytes() == before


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


# ------------------------------------------------------------- isolation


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
