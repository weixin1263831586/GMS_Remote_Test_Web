"""Evidence snapshot status reaches the registry only after the domain transaction commits."""

from features.redmine.evidence.store import EvidenceStore
from foundation.storage.database import open_write_sqlite
from foundation.task_runtime.mirror import bind_task_registry, flush_task_outbox, stage_task_mirror
from foundation.task_runtime.registry import TaskRegistry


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
            conn, "evidence_snapshot", snapshot["snapshot_id"], owner_id="owner-a",
            actor_id="actor-a", status="fetching",
        )
        conn.rollback()
        conn.close()
        flush_task_outbox(store.db_path)

        records = registry.list_tasks(owner_id="owner-a", kind="evidence_snapshot")
        assert [record.status for record in records] == ["queued"]
    finally:
        bind_task_registry(None)
