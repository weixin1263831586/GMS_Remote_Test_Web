"""Suite transfer status reaches the registry only after the domain transaction commits."""

import json

from features.test_execution.suite_tasks import SuiteTaskStore
from foundation.storage.database import connect_sqlite, open_write_sqlite
from foundation.task_runtime.lifecycle import idempotency_key
from foundation.task_runtime.mirror import bind_task_registry, flush_task_outbox, stage_task_mirror
from foundation.task_runtime.registry import TaskRegistry


def test_committed_suite_transfer_is_projected_and_a_rollback_is_not(tmp_path):
    registry = TaskRegistry(tmp_path / "tasks.db")
    bind_task_registry(registry)
    try:
        store = SuiteTaskStore(tmp_path / "suite_tasks.sqlite3")
        store.create({
            "task_id": "suite-1", "owner_id": "owner-a", "actor_id": "actor-a",
            "kind": "download", "status": "queued",
        })
        records = registry.list_tasks(owner_id="owner-a", kind="suite_transfer")
        assert [(record.status, record.actor_id) for record in records] == [("queued", "actor-a")]

        conn = open_write_sqlite(store.db_path)
        conn.execute("BEGIN")
        stage_task_mirror(conn, "suite_transfer", "suite-1", owner_id="owner-a",
                          actor_id="actor-a", status="downloading")
        conn.rollback()
        conn.close()
        flush_task_outbox(store.db_path)

        records = registry.list_tasks(owner_id="owner-a", kind="suite_transfer")
        assert [record.status for record in records] == ["queued"]
    finally:
        bind_task_registry(None)


def _stage_suite_completion(store: SuiteTaskStore, task_id: str, *, owner: str, actor: str) -> None:
    with connect_sqlite(store.db_path) as connection:
        row = connection.execute(
            "SELECT payload_json FROM suite_tasks WHERE task_id=?", (task_id,)
        ).fetchone()
        task = json.loads(str(row[0]))
        task["status"] = "completed"
        connection.execute(
            "UPDATE suite_tasks SET status='completed', payload_json=? WHERE task_id=?",
            (json.dumps(task, ensure_ascii=False, separators=(",", ":")), task_id),
        )
        stage_task_mirror(
            connection, "suite_transfer", task_id,
            owner_id=owner, actor_id=actor, status="completed",
        )


def test_suite_repair_delivers_proven_receipts_and_keeps_foreign_ones_quarantined(tmp_path):
    """同 actor 的真实完成直接投递；换 actor 的回执永远无法自证，保持隔离。"""
    registry = TaskRegistry(tmp_path / "tasks.db")
    bind_task_registry(registry)
    try:
        store = SuiteTaskStore(tmp_path / "suite_tasks.sqlite3")
        store.create({
            "task_id": "suite-1", "owner_id": "owner-a", "actor_id": "actor-a",
            "kind": "download", "status": "queued",
        })
        durable_first = idempotency_key("suite_transfer", "suite-1", owner_id="owner-a")
        # 真实执行痕迹：downloading 先行入账，随后的完成是合法跃迁。
        _stage_suite_transition(store, "suite-1", status="downloading")
        assert flush_task_outbox(store.db_path) == 1
        assert registry.get(durable_first, owner_id="owner-a").status == "downloading"
        _stage_suite_completion(store, "suite-1", owner="owner-a", actor="actor-a")
        assert flush_task_outbox(store.db_path) == 1
        assert registry.get(durable_first, owner_id="owner-a").status == "completed"

        store.create({
            "task_id": "suite-2", "owner_id": "owner-a", "actor_id": "actor-a",
            "kind": "download", "status": "queued",
        })
        durable_second = idempotency_key("suite_transfer", "suite-2", owner_id="owner-a")
        _stage_suite_completion(store, "suite-2", owner="owner-a", actor="actor-zz")
        assert flush_task_outbox(store.db_path) == 0
        with connect_sqlite(store.db_path) as connection:
            seq, reason = connection.execute(
                "SELECT seq, conflict_reason FROM task_status_outbox"
            ).fetchone()
        assert reason
        assert store.repair_outbox_conflict(seq=seq, expected_reason="wrong") is False
        # 回执身份（actor-zz）与创建者（actor-a）不符：不得强推。
        assert store.repair_outbox_conflict(seq=seq, expected_reason=reason) is False
        assert registry.get(durable_second, owner_id="owner-a").status == "queued"
        with connect_sqlite(store.db_path) as connection:
            retained = connection.execute(
                "SELECT seq, conflict_reason FROM task_status_outbox"
            ).fetchone()
        assert tuple(retained) == (seq, reason)
    finally:
        bind_task_registry(None)


def _stage_suite_transition(store: SuiteTaskStore, task_id: str, *, status: str) -> None:
    with connect_sqlite(store.db_path) as connection:
        row = connection.execute(
            "SELECT payload_json FROM suite_tasks WHERE task_id=?", (task_id,)
        ).fetchone()
        task = json.loads(str(row[0]))
        task["status"] = status
        connection.execute(
            "UPDATE suite_tasks SET status=? WHERE task_id=?", (status, task_id),
        )
        stage_task_mirror(
            connection, "suite_transfer", task_id,
            owner_id="owner-a", actor_id="actor-a", status=status,
        )
