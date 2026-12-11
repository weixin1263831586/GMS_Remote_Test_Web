"""Suite transfer status reaches the registry only after the domain transaction commits."""

from features.test_execution.suite_tasks import SuiteTaskStore
from foundation.database import open_write_sqlite
from foundation.task_mirror import bind_task_registry, flush_task_outbox, stage_task_mirror
from foundation.task_registry import TaskRegistry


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
