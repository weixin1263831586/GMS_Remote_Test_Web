"""Daily brief runs and AI receipts reach the registry only after commit."""

from features.redmine.ai_execution_ledger import AIExecutionLedger
from features.redmine.daily_brief.models import DailyBriefRun
from features.redmine.daily_brief.repository import DailyBriefRepository, new_run_id
from foundation.storage.database import open_write_sqlite
from foundation.task_runtime.mirror import bind_task_registry, flush_task_outbox, stage_task_mirror
from foundation.task_runtime.registry import TaskRegistry


def _statuses(registry: TaskRegistry, owner_id: str, kind: str) -> list[str]:
    return [record.status for record in registry.list_tasks(owner_id=owner_id, kind=kind)]


def _identities(registry: TaskRegistry, owner_id: str, kind: str) -> list[tuple[str, str]]:
    return [(record.status, record.actor_id)
            for record in registry.list_tasks(owner_id=owner_id, kind=kind)]


def test_committed_daily_brief_run_is_projected_and_a_rollback_is_not(tmp_path):
    registry = TaskRegistry(tmp_path / "tasks.db")
    bind_task_registry(registry)
    try:
        repository = DailyBriefRepository(tmp_path / "owner-a")
        run = DailyBriefRun(
            owner_id="owner-a", actor_id="actor-a", brief_date="2026-12-08",
            mode="nightly", run_id=new_run_id(),
        )
        repository.create_run(run)
        assert _identities(registry, "owner-a", "daily_brief_run") == [("pending", "actor-a")]

        conn = open_write_sqlite(repository.db_path)
        conn.execute("BEGIN")
        stage_task_mirror(conn, "daily_brief_run", run.run_id, owner_id="owner-a",
                          actor_id="actor-a", status="analyzing")
        conn.rollback()
        conn.close()
        flush_task_outbox(repository.db_path)
        assert _statuses(registry, "owner-a", "daily_brief_run") == ["pending"]

        run.status = "completed"
        assert repository.update_run(run)
        assert _statuses(registry, "owner-a", "daily_brief_run") == ["completed"]

        _job, created = repository.enqueue_job(run.run_id)
        assert created
        assert repository.get_run(run.run_id).status == "pending"
        assert _statuses(registry, "owner-a", "daily_brief_run") == ["pending"]
    finally:
        bind_task_registry(None)


def test_lost_or_stale_lease_cannot_publish_a_terminal_daily_brief_run(tmp_path):
    registry = TaskRegistry(tmp_path / "tasks.db")
    bind_task_registry(registry)
    try:
        repository = DailyBriefRepository(tmp_path / "owner-a")
        run = DailyBriefRun(
            owner_id="owner-a", actor_id="actor-a", brief_date="2026-12-08",
            mode="nightly", run_id=new_run_id(),
        )
        repository.create_run(run)
        repository.enqueue_job(run.run_id)
        first = repository.claim_next_job("worker-a", lease_seconds=30)
        assert first is not None
        assert int(first["attempt_count"]) == 1
        current = repository.get_run(run.run_id)
        current.status = "analyzing"
        assert repository.update_run(current)

        current.status = "completed"
        current.report_markdown = "stale report"
        assert repository.update_run(current) is False
        assert repository.update_run(current, lease_token="other-generation") is False
        held = repository.get_run(run.run_id)
        assert held.status == "analyzing"
        assert held.report_markdown == ""
        assert "completed" not in _statuses(registry, "owner-a", "daily_brief_run")

        with repository._connect() as conn:
            conn.execute(
                "UPDATE redmine_daily_brief_jobs SET lease_expires_at=? WHERE job_id=?",
                ("2000-01-01T00:00:00Z", first["job_id"]),
            )
        current = repository.get_run(run.run_id)
        current.status = "completed"
        assert repository.update_run(current, lease_token=first["lease_token"]) is False
        assert repository.get_run(run.run_id).status == "analyzing"

        second = repository.claim_next_job("worker-b", lease_seconds=30)
        assert second is not None
        assert int(second["attempt_count"]) == int(first["attempt_count"]) + 1
        assert second["lease_token"] != first["lease_token"]
        current = repository.get_run(run.run_id)
        assert current.status == "pending"
        current.status = "failed"
        current.error = "stale generation"
        assert repository.update_run(current, lease_token=first["lease_token"]) is False
        assert repository.get_run(run.run_id).status == "pending"
        assert _statuses(registry, "owner-a", "daily_brief_run") == ["pending"]

        current = repository.get_run(run.run_id)
        current.status = "completed"
        assert repository.update_run(current, lease_token=second["lease_token"]) is True
        assert repository.get_run(run.run_id).status == "completed"
        assert _statuses(registry, "owner-a", "daily_brief_run") == ["completed"]
    finally:
        bind_task_registry(None)


def test_requeue_cannot_rewind_a_confirmed_terminal_run(tmp_path):
    registry = TaskRegistry(tmp_path / "tasks.db")
    bind_task_registry(registry)
    try:
        repository = DailyBriefRepository(tmp_path / "owner-a")
        run = DailyBriefRun(
            owner_id="owner-a", actor_id="actor-a", brief_date="2026-12-08",
            mode="nightly", run_id=new_run_id(),
        )
        repository.create_run(run)
        repository.enqueue_job(run.run_id)
        claimed = repository.claim_next_job("worker-a", lease_seconds=30)
        assert claimed is not None
        current = repository.get_run(run.run_id)
        current.status = "completed"
        current.report_markdown = "finished"
        assert repository.update_run(current, lease_token=claimed["lease_token"]) is True
        assert _statuses(registry, "owner-a", "daily_brief_run") == ["completed"]

        assert repository.requeue_job(
            claimed["job_id"], "worker-a", claimed["lease_token"],
            reason="worker stopped after the run was already terminal",
        ) is False
        held = repository.get_run(run.run_id)
        assert held.status == "completed"
        assert held.report_markdown == "finished"
        assert repository.get_job(claimed["job_id"])["status"] == "running"
        assert _statuses(registry, "owner-a", "daily_brief_run") == ["completed"]

        current = repository.get_run(run.run_id)
        current.status = "cancelled"
        current.error = ""
        assert repository.update_run(current, lease_token=claimed["lease_token"]) is True
        assert repository.requeue_job(
            claimed["job_id"], "worker-a", claimed["lease_token"],
            reason="worker stopped after cancellation was confirmed",
        ) is False
        assert repository.get_run(run.run_id).status == "cancelled"
        assert _statuses(registry, "owner-a", "daily_brief_run") == ["cancelled"]
    finally:
        bind_task_registry(None)


def test_expired_ai_receipt_cannot_renew_finish_or_project_completed(tmp_path):
    import sqlite3

    registry = TaskRegistry(tmp_path / "tasks.db")
    bind_task_registry(registry)
    db_path = tmp_path / "receipts.sqlite3"
    try:
        ledger = AIExecutionLedger(db_path)
        receipt = ledger.begin(
            owner_id="alice", actor_id="alice", purpose="issue_diagnosis",
            issue_id=648526, provider="kkagent", model="kimi-k2",
            prompt_version="v7", analyzer_version="0.22.36", input_hash="hash-1",
        )
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "UPDATE redmine_ai_execution_receipts SET updated_at=? WHERE receipt_id=?",
                ("2000-01-01T00:00:00", receipt["receipt_id"]),
            )
        assert ledger.touch(receipt["receipt_id"]) is False
        ledger.finish(receipt["receipt_id"], ok=True)
        ledger.mark_received(receipt["receipt_id"], session_id="stale")
        ledger.fail_early(receipt["receipt_id"], error="late")
        ledger.mark_unknown(receipt["receipt_id"], reason="late")
        stored = ledger.get(receipt["receipt_id"])
        assert stored["status"] == "pending"
        assert stored["session_id"] == ""
        assert _statuses(registry, "alice", "ai_execution") == ["pending"]
    finally:
        bind_task_registry(None)


def test_committed_ai_receipt_is_projected_and_a_rollback_is_not(tmp_path):
    registry = TaskRegistry(tmp_path / "tasks.db")
    bind_task_registry(registry)
    db_path = tmp_path / "receipts.sqlite3"
    try:
        ledger = AIExecutionLedger(db_path)
        receipt = ledger.begin(
            owner_id="alice",
            actor_id="alice",
            purpose="issue_diagnosis",
            issue_id=648526,
            provider="kkagent",
            model="kimi-k2",
            prompt_version="v7",
            analyzer_version="0.22.36",
            input_hash="hash-1",
        )
        assert receipt["duplicate"] is False
        assert _statuses(registry, "alice", "ai_execution") == ["pending"]

        conn = open_write_sqlite(db_path)
        conn.execute("BEGIN")
        stage_task_mirror(
            conn, "ai_execution", receipt["receipt_id"], owner_id="alice",
            actor_id="alice", status="received",
        )
        conn.rollback()
        conn.close()
        flush_task_outbox(db_path)
        assert _statuses(registry, "alice", "ai_execution") == ["pending"]

        ledger.finish(receipt["receipt_id"], ok=True)
        assert _statuses(registry, "alice", "ai_execution") == ["completed"]
    finally:
        bind_task_registry(None)
