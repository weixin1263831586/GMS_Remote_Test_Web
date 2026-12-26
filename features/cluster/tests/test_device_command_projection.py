"""Device command status reaches the registry only after the domain transaction commits."""

import pytest

from features.cluster.repository import ClusterRepository
from foundation.storage.database import connect_sqlite, open_write_sqlite
from foundation.task_runtime.lifecycle import idempotency_key
from foundation.task_runtime.mirror import bind_task_registry, flush_task_outbox, stage_task_mirror
from foundation.task_runtime.registry import TaskRegistry
from foundation.web.error_model import ApiError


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


def _job_repository(tmp_path) -> ClusterRepository:
    """Worker 在线且持两台设备：一次真实创建即可走完 claim 围栏。"""
    repository = ClusterRepository(tmp_path / "cluster.sqlite3")
    repository.register_worker({
        "worker_id": "worker-1", "name": "remote", "hostname": "ats-1",
        "address": "127.0.0.1", "agent_version": "1", "max_jobs": 4,
        "capabilities": {"adb": True},
    })
    repository.heartbeat("worker-1", {
        "agent_version": "1", "running_jobs": [], "suites": [],
        "devices": [{"serial": "ABC", "state": "available"},
                    {"serial": "DEF", "state": "available"}],
    })
    return repository


def _stage_job_completion(repository: ClusterRepository, job_id: str, *, owner: str, actor: str) -> None:
    with connect_sqlite(repository.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE cluster_jobs SET status='completed' WHERE id=?", (job_id,))
        stage_task_mirror(conn, "cluster_job", job_id, owner_id=owner, actor_id=actor, status="completed")


def test_job_completion_is_delivered_and_foreign_receipts_stay_quarantined(tmp_path):
    """同身份的完成直接投递；换 actor 的回执被隔离且 repair 不强推。"""
    registry = TaskRegistry(tmp_path / "tasks.db")
    bind_task_registry(registry)
    try:
        repository = _job_repository(tmp_path)
        job = repository.create_job_with_leases({
            "worker_id": "worker-1", "owner_id": "owner-a", "actor_id": "actor-a",
            "devices": ["worker-1:ABC"], "suite_key": "CTS:17_r1",
        })
        assert repository.flush_task_status_events() == 1
        durable = idempotency_key("cluster_job", job["id"], owner_id="owner-a")
        assert registry.get(durable, owner_id="owner-a").status == "assigned"
        _stage_job_completion(repository, job["id"], owner="owner-a", actor="actor-a")
        assert repository.flush_task_status_events() == 1
        assert registry.get(durable, owner_id="owner-a").status == "completed"

        job2 = repository.create_job_with_leases({
            "worker_id": "worker-1", "owner_id": "owner-a", "actor_id": "actor-a",
            "devices": ["worker-1:DEF"], "suite_key": "CTS:17_r1",
        })
        repository.flush_task_status_events()
        _stage_job_completion(repository, job2["id"], owner="owner-a", actor="actor-zz")
        assert repository.flush_task_status_events() == 0
        with connect_sqlite(repository.db_path) as conn:
            seq, reason = conn.execute(
                "SELECT seq, conflict_reason FROM task_status_outbox"
            ).fetchone()
        assert reason
        assert repository.repair_outbox_conflict(seq=seq, expected_reason="wrong") is False
        assert repository.repair_outbox_conflict(seq=seq, expected_reason=reason) is False
        assert registry.get(
            idempotency_key("cluster_job", job2["id"], owner_id="owner-a"), owner_id="owner-a",
        ).status == "assigned"
        with connect_sqlite(repository.db_path) as conn:
            retained = conn.execute(
                "SELECT seq, conflict_reason FROM task_status_outbox"
            ).fetchone()
        assert tuple(retained) == (seq, reason)
    finally:
        bind_task_registry(None)
