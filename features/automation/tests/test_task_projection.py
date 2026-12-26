"""Automation status reaches the shared registry only after the domain transaction commits."""

import pytest

from features.automation.execution_fence import issue_fence
from features.automation.repository import AutomationStore
from features.automation.tests.run_seed import seed_run
from foundation.storage.database import open_write_sqlite
from foundation.task_runtime.mirror import bind_task_registry, flush_task_outbox, stage_task_mirror
from foundation.task_runtime.registry import TaskRegistry


def test_unfenced_run_writer_is_not_a_production_entry(tmp_path):
    store = AutomationStore(tmp_path / "automation.sqlite3")
    store.create_run({
        "id": "run-1", "owner": "owner-a", "created_by": "owner-a",
        "actor_id": "actor-a", "status": "queued",
    })
    with pytest.raises(AttributeError):
        store.update_run("run-1", status="completed")
    assert store.get_run("run-1")["status"] == "queued"


def test_committed_automation_run_is_projected_and_a_rollback_is_not(tmp_path):
    registry = TaskRegistry(tmp_path / "tasks.db")
    bind_task_registry(registry)
    try:
        store = AutomationStore(tmp_path / "automation.sqlite3")
        store.create_run({
            "id": "run-1", "owner": "gerrit-display-name", "created_by": "owner-a",
            "actor_id": "actor-a", "status": "queued",
        })
        assert registry.list_tasks(owner_id="gerrit-display-name", kind="automation_run") == []
        records = registry.list_tasks(owner_id="owner-a", kind="automation_run")
        assert [(record.status, record.actor_id) for record in records] == [("queued", "actor-a")]

        conn = open_write_sqlite(store.db_path)
        conn.execute("BEGIN")
        stage_task_mirror(conn, "automation_run", "run-1", owner_id="owner-a",
                          actor_id="actor-a", status="testing")
        conn.rollback()
        conn.close()
        flush_task_outbox(store.db_path)

        records = registry.list_tasks(owner_id="owner-a", kind="automation_run")
        assert [record.status for record in records] == ["queued"]
    finally:
        bind_task_registry(None)


def test_automation_projection_does_not_attribute_unowned_run_to_display_name(tmp_path):
    registry = TaskRegistry(tmp_path / "tasks.db")
    bind_task_registry(registry)
    try:
        store = AutomationStore(tmp_path / "automation.sqlite3")
        # A run with no account identity is refused at creation: it has no
        # shared record to belong to, so there is nothing to project or skip.
        with pytest.raises(ValueError, match="explicit Owner and Actor"):
            store.create_run({"id": "run-unowned", "owner": "display-name", "status": "queued"})
        assert registry.list_tasks(owner_id="display-name", kind="automation_run") == []
        # An owner without an acting principal is an incomplete identity, not
        # a run attributed to that owner.
        with pytest.raises(ValueError, match="explicit Owner and Actor"):
            store.create_run({"id": "run-owner-only", "created_by": "owner-a", "status": "queued"})
        assert registry.list_tasks(owner_id="owner-a", kind="automation_run") == []
        store.create_run({
            "id": "run-owned", "created_by": "owner-a", "actor_id": "actor-a", "status": "queued",
        })
        records = registry.list_tasks(owner_id="owner-a", kind="automation_run")
        assert len(records) == 1
        assert records[0].actor_id == "actor-a"
        store.update_run_if_status("run-owned", "queued", status="waiting_device")
        assert registry.get(records[0].task_id, owner_id="owner-a").status == "waiting_device"
    finally:
        bind_task_registry(None)


def test_plan_dispatch_retry_and_stop_commit_outbox_with_domain_state(tmp_path):
    from features.automation.models import AutomationRunCreateRequest
    from features.automation.plan_store import PlanStore

    registry = TaskRegistry(tmp_path / "tasks.db")
    bind_task_registry(registry)
    try:
        store = AutomationStore(tmp_path / "automation.sqlite3")
        plans = PlanStore(store)
        now = "2026-01-01T00:00:00Z"
        plan = plans.save({
            "id": "plan-1", "created_by": "owner-a", "username": "display-name",
            "name": "Test plan", "enabled": 1, "stop_on_failure": 0,
            "schedule_json": "{}", "template_ciphertext": "opaque",
            "step_count": 1, "created_at": now, "updated_at": now,
        })

        def prepared(run_id, source_type):
            run = AutomationRunCreateRequest(source_type=source_type).to_run_dict(run_id)
            run.update(created_by="owner-a", actor_id="actor-a", plan_id="plan-1", plan_batch_id="batch-1")
            return {"run": run}

        assert plans.start_batch(plan, "batch-1", prepared("first", "plan"), now=now,
                                 next_run_at="", due=False)
        records = registry.list_tasks(owner_id="owner-a", kind="automation_run")
        assert len(records) == 1 and records[0].status == "queued"
        assert records[0].actor_id == "actor-a"
        first, applied = store.update_run_if_status("first", "queued", status="failed")
        assert applied
        assert plans.finish_followup(first, decision="retried", prepared=prepared("retry", "auto_retry"))
        records = registry.list_tasks(owner_id="owner-a", kind="automation_run")
        retry = next(record for record in records if record.status == "queued")
        plans.stop_batch("plan-1")
        assert store.get_run("retry")["status"] == "cancelled"
        final = registry.get(retry.task_id, owner_id="owner-a")
        assert final.status == "cancelled"
        assert final.actor_id == "actor-a"
        assert flush_task_outbox(store.db_path) == 0
    finally:
        bind_task_registry(None)


def test_unfenced_status_write_cannot_finish_a_claimed_automation_run(tmp_path):
    registry = TaskRegistry(tmp_path / "tasks.db")
    bind_task_registry(registry)
    try:
        store = AutomationStore(tmp_path / "automation.sqlite3")
        store.create_run({
            "id": "run-1", "created_by": "owner-a", "actor_id": "actor-a", "status": "queued",
        })
        assert store.claim_run("run-1", issue_fence)
        worker_a = store.get_run("run-1")["lease_owner"]
        current, applied = store.update_run_if_status("run-1", "queued", status="failed")
        assert applied is False
        assert current["status"] == "queued"
        assert [record.status for record in registry.list_tasks(owner_id="owner-a", kind="automation_run")] == ["queued"]

        _, applied = store.update_run_if_status(
            "run-1", "queued", expected_lease_owner="other-worker", status="failed",
        )
        assert applied is False
        current, applied = store.update_run_if_status(
            "run-1", "queued", expected_lease_owner=worker_a, status="waiting_device",
        )
        assert applied is True
        assert current["status"] == "waiting_device"

        seed_run(store, "run-1", lease_expires_at="2000-01-01T00:00:00Z")
        assert store.claim_run("run-1", issue_fence)
        held = store.get_run("run-1")
        worker_b = held["lease_owner"]
        assert worker_b != worker_a
        assert int(held["execution_generation"]) == 2
        _, applied = store.update_run_if_status("run-1", "waiting_device", status="failed")
        assert applied is False
        _, applied = store.update_run_if_status(
            "run-1", "waiting_device", expected_lease_owner=worker_a, status="failed",
        )
        assert applied is False
        assert store.get_run("run-1")["status"] == "waiting_device"
        _, applied = store.update_run_if_status(
            "run-1", "waiting_device", expected_lease_owner=worker_b, status="failed",
        )
        assert applied is True
        assert [record.status for record in registry.list_tasks(owner_id="owner-a", kind="automation_run")] == ["failed"]
    finally:
        bind_task_registry(None)


def test_terminal_automation_run_records_a_diagnosis_receipt(tmp_path):
    from foundation.diagnosis import DiagnosisRepository, bind_diagnosis_repository

    repository = DiagnosisRepository(tmp_path / "diagnosis.sqlite3")
    bind_diagnosis_repository(repository)
    try:
        store = AutomationStore(tmp_path / "automation.sqlite3")
        store.create_run({
            "id": "run-1", "created_by": "owner-a", "actor_id": "actor-a", "status": "queued",
        })
        current, applied = store.update_run_if_status("run-1", "queued", status="waiting_device")
        assert applied
        assert repository.find_reusable(
            "owner-a", "actor-a", "run-1", str(current["state_version"]),
            subject_type="automation_run", subject_id="run-1",
        ) is None
        current, applied = store.update_run_if_status("run-1", "waiting_device", status="failed")
        assert applied
        found = repository.find_reusable(
            "owner-a", "actor-a", "run-1", str(current["state_version"]),
            subject_type="automation_run", subject_id="run-1",
        )
        assert found["result"]["outcome"] == "failed"
        assert found["result"]["read_model"]["run_id"] == "run-1"
    finally:
        bind_diagnosis_repository(None)
