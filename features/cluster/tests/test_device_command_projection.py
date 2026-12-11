"""Device command status reaches the registry only after the domain transaction commits."""

import pytest

from features.cluster.repository import ClusterRepository
from foundation.database import open_write_sqlite
from foundation.error_model import ApiError
from foundation.task_mirror import bind_task_registry, flush_task_outbox, stage_task_mirror
from foundation.task_registry import TaskRegistry


def _repository(tmp_path) -> ClusterRepository:
    repository = ClusterRepository(tmp_path / "cluster.sqlite3")
    repository.register_worker({
        "worker_id": "worker-1", "name": "remote", "hostname": "ats-1",
        "address": "127.0.0.1", "agent_version": "1", "max_jobs": 1,
        "capabilities": {"adb": True},
    })
    return repository


def test_committed_device_command_is_projected_and_a_rollback_is_not(tmp_path):
    registry = TaskRegistry(tmp_path / "tasks.db")
    bind_task_registry(registry)
    try:
        repository = _repository(tmp_path)
        command = repository.create_command({
            "worker_id": "worker-1",
            "command_type": "device_action",
            "actor_id": "actor-a",
            "payload": {"owner_id": "owner-a"},
        })
        records = registry.list_tasks(owner_id="owner-a", kind="device_command")
        assert [(record.status, record.actor_id) for record in records] == [("queued", "actor-a")]

        conn = open_write_sqlite(repository.db_path)
        conn.execute("BEGIN")
        stage_task_mirror(
            conn, "device_command", command["id"], owner_id="owner-a",
            actor_id="actor-a", status="running",
        )
        conn.rollback()
        conn.close()
        flush_task_outbox(repository.db_path)

        records = registry.list_tasks(owner_id="owner-a", kind="device_command")
        assert [record.status for record in records] == ["queued"]
    finally:
        bind_task_registry(None)


def test_command_without_an_acting_principal_is_not_projected(tmp_path):
    """An owner-only command is an incomplete identity and fails closed at creation."""
    registry = TaskRegistry(tmp_path / "tasks.db")
    bind_task_registry(registry)
    try:
        repository = _repository(tmp_path)
        with pytest.raises(ApiError):
            repository.create_command({
                "worker_id": "worker-1",
                "command_type": "device_action",
                "payload": {"owner_id": "owner-a"},
            })
        assert registry.list_tasks(owner_id="owner-a", kind="device_command") == []
        with repository.connect() as conn:
            assert conn.execute("SELECT COUNT(*) FROM cluster_commands").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM task_status_outbox").fetchone()[0] == 0
    finally:
        bind_task_registry(None)
