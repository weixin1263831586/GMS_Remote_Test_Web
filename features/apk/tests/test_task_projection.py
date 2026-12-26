"""APK analysis status reaches the registry only after the domain transaction commits."""

import json

from features.apk.service import APK_ANALYSIS
from features.apk.store import ApkTaskStore
from foundation.storage.database import connect_sqlite, open_write_sqlite
from foundation.task_runtime.mirror import bind_task_registry, flush_task_outbox, stage_task_mirror
from foundation.task_runtime.registry import TaskRegistry


def test_committed_apk_analysis_is_projected_and_a_rollback_is_not(tmp_path):
    registry = TaskRegistry(tmp_path / "tasks.db")
    bind_task_registry(registry)
    try:
        store = ApkTaskStore(tmp_path / "tasks.sqlite3")
        store.upsert("apk-1", {
            "owner_id": "owner-a", "actor_id": "actor-a",
            "status": "uploaded", "progress": 0,
        })
        assert APK_ANALYSIS.kind == "apk_analysis"
        records = registry.list_tasks(owner_id="owner-a", kind="apk_analysis")
        assert [(record.status, record.actor_id) for record in records] == [("uploaded", "actor-a")]

        conn = open_write_sqlite(store.db_path)
        conn.execute("BEGIN")
        stage_task_mirror(conn, "apk_analysis", "apk-1", owner_id="owner-a",
                          actor_id="actor-a", status="analyzing", progress=10)
        conn.rollback()
        conn.close()
        flush_task_outbox(store.db_path)

        records = registry.list_tasks(owner_id="owner-a", kind="apk_analysis")
        assert [record.status for record in records] == ["uploaded"]
    finally:
        bind_task_registry(None)


def _stage_completed_without_analyzing(store: ApkTaskStore, *, generation: int) -> None:
    payload = store.get("apk-1")
    assert payload is not None
    payload["status"] = "completed"
    payload["generation"] = generation
    with connect_sqlite(store.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE apk_analysis_tasks SET status='completed', payload_json=? WHERE task_id='apk-1'",
            (json.dumps(payload, ensure_ascii=False, separators=(",", ":")),),
        )
        stage_task_mirror(
            conn, "apk_analysis", "apk-1", owner_id="owner-a", actor_id="actor-a", status="completed",
        )


def test_quarantined_apk_completion_is_redelivered_only_after_a_claim(tmp_path):
    """A completion cannot skip upload unless this task already recorded a claim."""
    registry = TaskRegistry(tmp_path / "tasks.db")
    bind_task_registry(registry)
    try:
        store = ApkTaskStore(tmp_path / "tasks.sqlite3")
        store.upsert("apk-1", {
            "owner_id": "owner-a", "actor_id": "actor-a",
            "status": "uploaded", "progress": 0, "generation": 0, "fence_token": "",
        })
        (record,) = registry.list_tasks(owner_id="owner-a", kind="apk_analysis")
        assert record.status == "uploaded"
        _stage_completed_without_analyzing(store, generation=1)
        assert flush_task_outbox(store.db_path) == 0
        with connect_sqlite(store.db_path) as conn:
            seq, reason = conn.execute(
                "SELECT seq, conflict_reason FROM task_status_outbox"
            ).fetchone()
        assert reason
        assert store.repair_outbox_conflict(seq=seq, expected_reason="wrong") is False
        assert registry.get(record.task_id, owner_id="owner-a").status == "uploaded"
        assert store.repair_outbox_conflict(seq=seq, expected_reason=reason) is True
        assert registry.get(record.task_id, owner_id="owner-a").status == "completed"
        with connect_sqlite(store.db_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM task_status_outbox").fetchone()[0] == 0
    finally:
        bind_task_registry(None)


def test_apk_repair_does_not_invent_a_claim(tmp_path):
    registry = TaskRegistry(tmp_path / "tasks.db")
    bind_task_registry(registry)
    try:
        store = ApkTaskStore(tmp_path / "tasks.sqlite3")
        store.upsert("apk-1", {
            "owner_id": "owner-a", "actor_id": "actor-a",
            "status": "uploaded", "progress": 0, "generation": 0, "fence_token": "",
        })
        (record,) = registry.list_tasks(owner_id="owner-a", kind="apk_analysis")
        _stage_completed_without_analyzing(store, generation=0)
        assert flush_task_outbox(store.db_path) == 0
        with connect_sqlite(store.db_path) as conn:
            seq, reason = conn.execute(
                "SELECT seq, conflict_reason FROM task_status_outbox"
            ).fetchone()
        assert store.repair_outbox_conflict(seq=seq, expected_reason=reason) is False
        assert registry.get(record.task_id, owner_id="owner-a").status == "uploaded"
    finally:
        bind_task_registry(None)
