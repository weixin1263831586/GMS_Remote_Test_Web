import pytest

from features.diagnosis import DiagnosisRepository
from foundation.database import connect_sqlite
from foundation.task_mirror import bind_task_registry, flush_task_outbox, stage_task_mirror
from foundation.task_registry import TaskRegistry


def test_write_methods_reject_a_missing_generation(tmp_path):
    """A caller that does not present its execution generation cannot write."""
    repo = DiagnosisRepository(tmp_path / "diagnosis" / "runs.sqlite3")
    key = repo.begin("owner", "actor", "report")
    with pytest.raises(TypeError):
        repo.renew(key, "owner", "actor")
    with pytest.raises(TypeError):
        repo.record_stage(key, "owner", "actor", "collect", {})
    with pytest.raises(TypeError):
        repo.request_cancel(key, "owner", "actor")
    with pytest.raises(TypeError):
        repo.confirm_cancel(key, "owner", "actor")
    with pytest.raises(TypeError):
        repo.finish(key, "owner", "actor", "completed", {})
    assert repo.renew(key, "owner", "actor", generation=1)
    assert repo.get(key, "owner", "actor")["status"] == "running"


def test_pre_final_database_is_refused_until_an_operator_rebuilds_it(tmp_path):
    """Initialization never deletes execution records as a schema side effect."""
    path = tmp_path / "diagnosis.sqlite3"
    with connect_sqlite(path) as conn:
        conn.execute("""CREATE TABLE diagnosis_runs (
            diagnosis_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL,
            actor_id TEXT NOT NULL, report_id TEXT NOT NULL, status TEXT NOT NULL,
            created_at TEXT NOT NULL, finished_at TEXT, result_json TEXT NOT NULL DEFAULT '{}'
        )""")
        conn.execute("INSERT INTO diagnosis_runs VALUES ('legacy','owner','actor','report-1','completed','','','{}')")

    with pytest.raises(RuntimeError) as refused:
        DiagnosisRepository(path)
    assert "Rebuild the diagnosis store explicitly" in str(refused.value)
    # The historical row is still there: nothing dropped it behind our back.
    with connect_sqlite(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM diagnosis_runs").fetchone()[0] == 1

    repo = DiagnosisRepository.rebuild(path)
    assert repo.get("legacy", "owner", "actor") is None
    assert repo.get("legacy", "owner", "actor") is None
    key = repo.begin("owner", "actor", "report-1", input_fingerprint="fp", evidence_revision="ev")
    repo.finish(key, "owner", "actor", "completed", {"read_model": {"conclusion": {"status": "possible"}}}, generation=1)
    reopened = DiagnosisRepository(path)
    assert reopened.get(key, "owner", "actor")["status"] == "completed"
    assert reopened.get(key, "owner", "other") is None


def test_owner_actor_and_terminal_fence(tmp_path):
    path = tmp_path / "diagnosis" / "runs.sqlite3"
    repo = DiagnosisRepository(path)
    key = repo.begin("owner-a", "actor-a", "report-1")
    assert repo.get(key, "owner-b", "actor-a") is None
    assert repo.get(key, "owner-a", "actor-b") is None
    with pytest.raises(ValueError):
        repo.finish(key, "owner-b", "actor-a", "completed", {}, generation=1)
    repo.finish(key, "owner-a", "actor-a", "completed", {"conclusion_status": "possible"}, generation=1)
    recovered = DiagnosisRepository(path).get(key, "owner-a", "actor-a")
    assert recovered["result"]["conclusion_status"] == "possible"
    assert recovered["historical"] is True
    with pytest.raises(ValueError):
        repo.finish(key, "owner-a", "actor-a", "failed", {}, generation=1)


def test_startup_reconciliation_only_closes_unfinished_receipts(tmp_path):
    path = tmp_path / "diagnosis" / "runs.sqlite3"
    repo = DiagnosisRepository(path)
    interrupted = repo.begin("owner-a", "actor-a", "report-1")
    completed = repo.begin("owner-b", "actor-b", "report-2")
    repo.finish(completed, "owner-b", "actor-b", "completed", {"conclusion_status": "possible"}, generation=1)
    restarted = DiagnosisRepository(path)
    # Constructing another repository during a request must not reconcile.
    assert restarted.get(interrupted, "owner-a", "actor-a")["status"] == "running"
    assert restarted.reconcile_interrupted() == 1
    receipt = restarted.get(interrupted, "owner-a", "actor-a")
    assert receipt["status"] == "failed"
    assert receipt["finished_at"]
    assert receipt["result"] == {"reason": "controller_restart", "interrupted": True}
    assert restarted.get(completed, "owner-b", "actor-b")["result"] == {"conclusion_status": "possible"}
    assert restarted.get(interrupted, "owner-b", "actor-b") is None
    assert restarted.reconcile_interrupted() == 0
    with pytest.raises(ValueError):
        restarted.finish(interrupted, "owner-a", "actor-a", "completed", {}, generation=1)


def test_expired_lease_cannot_publish_or_renew(tmp_path):
    path = tmp_path / "diagnosis" / "runs.sqlite3"
    repo = DiagnosisRepository(path)
    key = repo.begin("owner", "actor", "report")
    assert repo.renew(key, "owner", "actor", generation=1)
    assert not repo.renew(key, "owner", "other", generation=1)
    with connect_sqlite(path) as conn:
        conn.execute("UPDATE diagnosis_leases SET expires_at=0 WHERE diagnosis_id=?", (key,))
    assert not repo.renew(key, "owner", "actor", generation=1)
    with pytest.raises(ValueError):
        repo.finish(key, "owner", "actor", "completed", {}, generation=1)
    assert repo.get(key, "owner", "actor")["status"] == "running"
    assert repo.recover_expired() == 1
    receipt = repo.get(key, "owner", "actor")
    assert receipt["status"] == "failed"
    assert receipt["result"]["reason"] == "lease_expired"
    assert repo.recover_expired() == 0


def test_expired_run_with_checkpoints_is_reclaimable_not_failed(tmp_path):
    """Evidence a dead executor already collected stays usable by the next one."""
    path = tmp_path / "diagnosis" / "runs.sqlite3"
    repo = DiagnosisRepository(path)
    key = repo.begin("owner", "actor", "report", input_fingerprint="fp", evidence_revision="ev")
    repo.record_stage(key, "owner", "actor", "collect", {"providers": ["logs"]}, generation=1)
    with connect_sqlite(path) as conn:
        conn.execute("UPDATE diagnosis_leases SET expires_at=0 WHERE diagnosis_id=?", (key,))

    assert repo.recover_expired() == 1
    receipt = repo.get(key, "owner", "actor")
    assert receipt["status"] == "interrupted"
    assert receipt["result"]["stages"]["collect"]["providers"] == ["logs"]
    # Only the same account and acting principal may continue the run.
    with pytest.raises(ValueError):
        repo.reclaim(key, "owner", "other-actor")
    with pytest.raises(ValueError):
        repo.reclaim(key, "other-owner", "actor")
    reclaimed = repo.reclaim(key, "owner", "actor")
    assert reclaimed["generation"] == 2
    assert reclaimed["stages"]["collect"]["providers"] == ["logs"]
    assert repo.get(key, "owner", "actor")["status"] == "running"
    # The new lease must not authorize the previous executor of the same principal.
    assert not repo.renew(key, "owner", "actor", generation=1)
    with pytest.raises(ValueError):
        repo.record_stage(key, "owner", "actor", "stale", {}, generation=1)
    with connect_sqlite(path) as conn:
        completed_before = conn.execute(
            "SELECT COUNT(*) FROM task_status_outbox WHERE task_id=? AND status='completed'",
            (key,),
        ).fetchone()[0]
    with pytest.raises(ValueError):
        repo.finish(key, "owner", "actor", "completed", {"stale": True}, generation=1)
    with connect_sqlite(path) as conn:
        completed_after = conn.execute(
            "SELECT COUNT(*) FROM task_status_outbox WHERE task_id=? AND status='completed'",
            (key,),
        ).fetchone()[0]
    assert completed_after == completed_before
    assert not repo.renew(key, "owner", "actor", generation=1)
    assert repo.renew(key, "owner", "actor", generation=reclaimed["generation"])
    repo.record_stage(key, "owner", "actor", "synthesize", {}, generation=reclaimed["generation"])
    assert "stale" not in repo.get(key, "owner", "actor")["result"]["stages"]
    repo.finish(key, "owner", "actor", "completed", {"read_model": {}}, generation=reclaimed["generation"])


def test_run_without_checkpoints_is_closed_as_failed(tmp_path):
    """Calling an empty interrupted run resumable would promise evidence it never had."""
    path = tmp_path / "diagnosis" / "runs.sqlite3"
    repo = DiagnosisRepository(path)
    key = repo.begin("owner", "actor", "report")
    with connect_sqlite(path) as conn:
        conn.execute("UPDATE diagnosis_leases SET expires_at=0 WHERE diagnosis_id=?", (key,))
    repo.recover_expired()
    assert repo.get(key, "owner", "actor")["status"] == "failed"
    with pytest.raises(ValueError):
        repo.reclaim(key, "owner", "actor")


def test_missing_lease_is_recovered_and_live_receipts_are_preserved(tmp_path, monkeypatch):
    from foundation import task_mirror
    from foundation.task_registry import TaskRegistry

    registry = TaskRegistry(tmp_path / "tasks.db")
    monkeypatch.setattr(task_mirror, "_registry", registry)
    path = tmp_path / "diagnosis" / "runs.sqlite3"
    repo = DiagnosisRepository(path)
    orphan = repo.begin("owner", "actor", "orphan")
    live = repo.begin("owner", "actor", "live")
    with connect_sqlite(path) as conn:
        conn.execute("DELETE FROM diagnosis_leases WHERE diagnosis_id=?", (orphan,))
    assert repo.recover_expired() == 1
    assert repo.get(orphan, "owner", "actor")["status"] == "failed"
    assert repo.get(live, "owner", "actor")["status"] == "running"
    assert repo.renew(live, "owner", "actor", generation=1)
    assert sorted(record.status for record in registry.list_tasks(owner_id="owner", kind="diagnosis")) == ["failed", "running"]
    assert repo.recover_expired() == 0


@pytest.mark.parametrize("startup", [True, False])
def test_recovery_mirrors_original_owner_and_actor(tmp_path, monkeypatch, startup):
    from foundation import task_mirror
    from foundation.task_registry import TaskRegistry

    registry = TaskRegistry(tmp_path / "tasks.db")
    monkeypatch.setattr(task_mirror, "_registry", registry)
    path = tmp_path / "diagnosis" / "runs.sqlite3"
    repo = DiagnosisRepository(path)
    key = repo.begin("owner", "actor", "report")
    if startup:
        assert repo.reconcile_interrupted() == 1
    else:
        with connect_sqlite(path) as conn:
            conn.execute("UPDATE diagnosis_leases SET expires_at=0 WHERE diagnosis_id=?", (key,))
        assert repo.recover_expired() == 1
    records = registry.list_tasks(owner_id="owner", kind="diagnosis")
    assert len(records) == 1
    assert records[0].actor_id == "actor"
    assert records[0].status == "failed"


def test_reuse_matches_reader_actor_evidence_and_full_result(tmp_path):
    repo = DiagnosisRepository(tmp_path / "diagnosis" / "runs.sqlite3")
    full = {"read_model": {"conclusion": {"status": "possible"}}, "ai_result": {"root_cause": "candidate"}}
    key = repo.begin("owner", "actor-a", "report", input_fingerprint="fp", evidence_revision="ev")
    repo.finish(key, "owner", "actor-a", "completed", full, generation=1)

    reused = repo.find_reusable("owner", "actor-a", "fp", "ev", max_age_seconds=3600)
    assert reused["diagnosis_id"] == key
    assert reused["reused"] is True
    assert reused["result"]["ai_result"]["root_cause"] == "candidate"
    assert repo.find_reusable("owner", "actor-b", "fp", "ev") is None
    assert repo.find_reusable("owner", "actor-a", "fp", "changed") is None
    assert repo.find_reusable("owner", "actor-a", "fp", "") is None
    assert repo.find_reusable("owner", "actor-a", "fp", "ev", max_age_seconds=0) is None

    summary = repo.begin("owner", "actor-a", "report-2", input_fingerprint="fp2", evidence_revision="ev")
    repo.finish(summary, "owner", "actor-a", "completed", {"conclusion_status": "possible"}, generation=1)
    assert repo.find_reusable("owner", "actor-a", "fp2", "ev") is None


def test_reuse_requires_requested_subject_when_supplied(tmp_path):
    repo = DiagnosisRepository(tmp_path / "diagnosis" / "runs.sqlite3")
    key = repo.begin("owner", "actor", "report-a", input_fingerprint="fp", evidence_revision="ev")
    repo.finish(key, "owner", "actor", "completed", {"read_model": {}}, generation=1)
    assert repo.find_reusable("owner", "actor", "fp", "ev", subject_id="report-b") is None
    assert repo.find_reusable("owner", "actor", "fp", "ev", subject_id="report-a")["diagnosis_id"] == key


def test_receipts_remain_actor_scoped_even_for_same_owner(tmp_path):
    repo = DiagnosisRepository(tmp_path / 'diagnosis' / 'runs.sqlite3')
    identifier = repo.begin('owner', 'actor-a', 'report')
    repo.finish(identifier, 'owner', 'actor-a', 'completed', {'conclusion_status': 'possible'}, generation=1)
    assert repo.get(identifier, 'owner', 'actor-a')['result'] == {'conclusion_status': 'possible'}
    assert repo.get(identifier, 'owner', 'actor-b') is None
    assert repo.get(identifier, 'other', 'actor-a') is None


def test_committed_diagnosis_events_replay_after_registry_outage(tmp_path, monkeypatch):
    from foundation import task_mirror
    from foundation.task_registry import TaskRegistry

    monkeypatch.setattr(task_mirror, '_registry', None)
    path = tmp_path / 'diagnosis' / 'runs.sqlite3'
    repo = DiagnosisRepository(path)
    key = repo.begin('owner', 'actor', 'report')
    repo.finish(key, 'owner', 'actor', 'completed', {'read_model': {}}, generation=1)
    assert repo.get(key, 'owner', 'actor')['status'] == 'completed'
    with connect_sqlite(path) as conn:
        rows = conn.execute('SELECT status FROM task_status_outbox ORDER BY seq').fetchall()
        assert [row['status'] for row in rows] == ['running', 'completed']

    registry = TaskRegistry(tmp_path / 'tasks.db')
    monkeypatch.setattr(task_mirror, '_registry', registry)
    restarted = DiagnosisRepository(path)
    assert restarted.recover_expired() == 0
    records = registry.list_tasks(owner_id='owner', kind='diagnosis')
    assert len(records) == 1
    record = records[0]
    assert (record.actor_id, record.status) == ('actor', 'completed')
    events = registry.events(record.task_id, owner_id='owner')
    assert [event['status'] for event in events] == ['running', 'completed']
    assert restarted.recover_expired() == 0
    assert registry.events(record.task_id, owner_id='owner') == events
    with connect_sqlite(path) as conn:
        assert conn.execute('SELECT COUNT(*) FROM task_status_outbox').fetchone()[0] == 0


def test_diagnosis_terminal_and_event_roll_back_together(tmp_path, monkeypatch):
    from features.diagnosis import repository as module
    from foundation import task_mirror

    monkeypatch.setattr(task_mirror, '_registry', None)
    path = tmp_path / 'diagnosis' / 'runs.sqlite3'
    repo = DiagnosisRepository(path)
    key = repo.begin('owner', 'actor', 'report')
    original_stage = module.stage_task_mirror

    def fail_after_stage(*args, **kwargs):
        original_stage(*args, **kwargs)
        raise RuntimeError('injected failure before commit')

    monkeypatch.setattr(module, 'stage_task_mirror', fail_after_stage)
    with pytest.raises(RuntimeError, match='injected failure'):
        repo.finish(key, 'owner', 'actor', 'completed', {}, generation=1)
    assert repo.get(key, 'owner', 'actor')['status'] == 'running'
    assert repo.renew(key, 'owner', 'actor', generation=1)
    with connect_sqlite(path) as conn:
        rows = conn.execute('SELECT status FROM task_status_outbox ORDER BY seq').fetchall()
        assert [row['status'] for row in rows] == ['running']


def test_observation_receipt_is_completed_for_the_same_actor(tmp_path):
    path = tmp_path / "diagnosis" / "runs.sqlite3"
    repo = DiagnosisRepository(path)
    key = repo.record_observation(
        "owner-a", "actor-a", "device_log", "task-1",
        fingerprint="task-1", evidence_revision="1",
        result={"read_model": {"kind": "device_log", "task_id": "task-1"}, "outcome": "completed"},
    )
    stored = repo.get(key, "owner-a", "actor-a")
    assert stored["status"] == "completed"
    assert stored["subject_type"] == "device_log"
    reused = repo.find_reusable(
        "owner-a", "actor-a", "task-1", "1", subject_type="device_log", subject_id="task-1",
    )
    assert reused["diagnosis_id"] == key
    assert repo.find_reusable(
        "owner-a", "actor-b", "task-1", "1", subject_type="device_log", subject_id="task-1",
    ) is None


def test_record_stage_persists_checkpoints_under_active_lease(tmp_path):
    repo = DiagnosisRepository(tmp_path / "diagnosis" / "runs.sqlite3")
    key = repo.begin("owner-a", "actor-a", "rep-1")
    updated = repo.record_stage(key, "owner-a", "actor-a", "collecting", {"providers": ["suite", "source"]}, generation=1)
    assert updated["current_stage"] == "collecting"
    assert updated["stages"]["collecting"]["providers"] == ["suite", "source"]
    with pytest.raises(ValueError, match=r"lease expired|not running|not owned"):
        repo.record_stage(key, "owner-a", "actor-b", "synthesizing", {}, generation=1)


def test_interrupted_recovery_preserves_checkpoints_and_v1_data_survives_upgrade(tmp_path):
    path = tmp_path / "diagnosis" / "v1.sqlite3"
    with connect_sqlite(path) as conn:
        conn.execute("""CREATE TABLE diagnosis_runs (
            diagnosis_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL,
            actor_id TEXT NOT NULL, report_id TEXT NOT NULL,
            subject_type TEXT NOT NULL, subject_id TEXT NOT NULL,
            status TEXT NOT NULL, created_at TEXT NOT NULL,
            finished_at TEXT, input_fingerprint TEXT NOT NULL DEFAULT '',
            evidence_revision TEXT NOT NULL DEFAULT '',
            result_json TEXT NOT NULL DEFAULT '{}'
        )""")
        conn.execute("""CREATE TABLE diagnosis_leases (
            diagnosis_id TEXT PRIMARY KEY REFERENCES diagnosis_runs(diagnosis_id) ON DELETE CASCADE,
            expires_at INTEGER NOT NULL
        )""")
        conn.execute(
            "INSERT INTO diagnosis_runs VALUES ('v1-done','owner-a','actor-a','rep-1','report','rep-1',"
            "'completed','2026-01-01T00:00:00Z','2026-01-01T00:01:00Z','fp-1','ev-1','{\"read_model\":{}}')"
        )
        conn.execute("PRAGMA user_version = 1")

    repo = DiagnosisRepository(path)
    preserved = repo.get("v1-done", "owner-a", "actor-a")
    assert preserved is not None and preserved["generation"] == 1

    running = repo.begin("owner-a", "actor-a", "rep-2", input_fingerprint="fp-2", evidence_revision="ev-2")
    repo.record_stage(running, "owner-a", "actor-a", "collecting", {"providers": ["source"]}, generation=1)
    assert repo.reconcile_interrupted() == 1
    paused = repo.get(running, "owner-a", "actor-a")
    assert paused["status"] == "interrupted"
    assert paused["finished_at"] in (None, "")
    assert paused["result"]["interrupted"] is True
    assert paused["result"]["stages"]["collecting"]["providers"] == ["source"]
    checkpoints = repo.latest_interrupted_checkpoints(
        "owner-a", "actor-a", "fp-2", "ev-2", subject_id="rep-2"
    )
    assert checkpoints is not None
    assert checkpoints["diagnosis_id"] == running
    assert checkpoints["stages"]["collecting"]["providers"] == ["source"]
    resumed = repo.open_or_reclaim(
        "owner-a", "actor-a", "rep-2", input_fingerprint="fp-2", evidence_revision="ev-2",
    )
    assert resumed["diagnosis_id"] == running
    assert resumed["generation"] == 2
    assert not repo.renew(running, "owner-a", "actor-a", generation=1)


def _outbox_status_count(path, task_id: str, status: str) -> int:
    with connect_sqlite(path) as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM task_status_outbox WHERE task_id=? AND status=?",
            (task_id, status),
        ).fetchone()[0]


def test_cancel_request_keeps_the_run_until_stop_is_confirmed(tmp_path):
    """A request is not a confirmed stop, and finish cannot skip the request."""
    path = tmp_path / "diagnosis" / "runs.sqlite3"
    repo = DiagnosisRepository(path)
    key = repo.begin("owner", "actor", "report", input_fingerprint="fp", evidence_revision="ev")
    repo.record_stage(key, "owner", "actor", "collecting", {"providers": ["logs"]}, generation=1)
    with pytest.raises(ValueError, match="not requested"):
        repo.confirm_cancel(key, "owner", "actor", generation=1)
    assert repo.get(key, "owner", "actor")["status"] == "running"
    with pytest.raises(ValueError, match="confirmed stop"):
        repo.finish(key, "owner", "actor", "cancelled", {}, generation=1)
    assert _outbox_status_count(path, key, "cancelled") == 0

    requested = repo.request_cancel(key, "owner", "actor", generation=1)
    repeated = repo.request_cancel(key, "owner", "actor", generation=1)
    assert requested["cancel_requested"] is True
    assert requested["cancel_requested_at"] == repeated["cancel_requested_at"]
    assert requested["stages"]["collecting"]["providers"] == ["logs"]
    receipt = repo.get(key, "owner", "actor")
    assert receipt["status"] == "running"
    assert repo.renew(key, "owner", "actor", generation=1)
    assert _outbox_status_count(path, key, "cancelled") == 0
    with pytest.raises(ValueError, match="not owned"):
        repo.request_cancel(key, "owner", "other", generation=1)

    repo.confirm_cancel(key, "owner", "actor", generation=1)
    repo.confirm_cancel(key, "owner", "actor", generation=1)
    confirmed = repo.get(key, "owner", "actor")
    assert confirmed["status"] == "cancelled"
    assert confirmed["result"]["cancel_requested"] is True
    assert confirmed["result"]["stages"]["collecting"]["providers"] == ["logs"]
    assert not repo.renew(key, "owner", "actor", generation=1)
    assert _outbox_status_count(path, key, "cancelled") == 1


def test_stale_generation_cannot_request_or_confirm_cancel(tmp_path):
    path = tmp_path / "diagnosis" / "runs.sqlite3"
    repo = DiagnosisRepository(path)
    key = repo.begin("owner", "actor", "report", input_fingerprint="fp", evidence_revision="ev")
    repo.record_stage(key, "owner", "actor", "collecting", {"providers": ["logs"]}, generation=1)
    with connect_sqlite(path) as conn:
        conn.execute("UPDATE diagnosis_leases SET expires_at=0 WHERE diagnosis_id=?", (key,))
    assert repo.recover_expired() == 1
    reclaimed = repo.reclaim(key, "owner", "actor")
    assert reclaimed["generation"] == 2
    with pytest.raises(ValueError, match="stale generation"):
        repo.request_cancel(key, "owner", "actor", generation=1)
    assert repo.get(key, "owner", "actor")["result"].get("cancel_requested") is not True
    repo.request_cancel(key, "owner", "actor", generation=reclaimed["generation"])
    with pytest.raises(ValueError, match="stale generation"):
        repo.confirm_cancel(key, "owner", "actor", generation=1)
    assert repo.get(key, "owner", "actor")["status"] == "running"
    assert repo.get(key, "owner", "actor")["result"]["stages"]["collecting"]["providers"] == ["logs"]
    repo.confirm_cancel(key, "owner", "actor", generation=reclaimed["generation"])
    assert repo.get(key, "owner", "actor")["status"] == "cancelled"


def test_lost_executor_with_a_cancel_request_is_not_resumed(tmp_path):
    path = tmp_path / "diagnosis" / "runs.sqlite3"
    repo = DiagnosisRepository(path)
    key = repo.begin("owner", "actor", "report", input_fingerprint="fp", evidence_revision="ev")
    repo.record_stage(key, "owner", "actor", "collecting", {"providers": ["logs"]}, generation=1)
    repo.request_cancel(key, "owner", "actor", generation=1)
    with connect_sqlite(path) as conn:
        conn.execute("UPDATE diagnosis_leases SET expires_at=0 WHERE diagnosis_id=?", (key,))
    assert repo.recover_expired() == 1
    receipt = repo.get(key, "owner", "actor")
    assert receipt["status"] == "cancelled"
    assert receipt["result"]["cancel_requested"] is True
    assert "interrupted" not in receipt["result"]
    assert receipt["result"]["stages"]["collecting"]["providers"] == ["logs"]
    with pytest.raises(ValueError):
        repo.reclaim(key, "owner", "actor")
    opened = repo.open_or_reclaim(
        "owner", "actor", "report", input_fingerprint="fp", evidence_revision="ev",
    )
    assert opened["diagnosis_id"] != key
    assert opened["generation"] == 1
    assert opened["stages"] == {}


def test_controller_restart_confirms_a_requested_cancel(tmp_path):
    path = tmp_path / "diagnosis" / "runs.sqlite3"
    repo = DiagnosisRepository(path)
    key = repo.begin("owner", "actor", "report")
    repo.record_stage(key, "owner", "actor", "collecting", {"providers": ["source"]}, generation=1)
    repo.request_cancel(key, "owner", "actor", generation=1)
    assert repo.reconcile_interrupted() == 1
    receipt = repo.get(key, "owner", "actor")
    assert receipt["status"] == "cancelled"
    assert receipt["result"]["stages"]["collecting"]["providers"] == ["source"]
    assert _outbox_status_count(path, key, "cancelled") == 1


def _interrupt_recorded_run(repo: DiagnosisRepository, key: str) -> None:
    repo.record_stage(key, "owner", "actor", "collecting", {"providers": ["logs"]}, generation=1)
    with connect_sqlite(repo.path) as conn:
        conn.execute("UPDATE diagnosis_leases SET expires_at=0 WHERE diagnosis_id=?", (key,))
    assert repo.recover_expired() == 1


def test_quarantined_diagnosis_completion_is_redelivered_only_after_a_reclaim(tmp_path):
    """A completed receipt cannot skip an interrupt unless this run was reclaimed."""
    registry = TaskRegistry(tmp_path / "tasks.db")
    bind_task_registry(registry)
    try:
        repo = DiagnosisRepository(tmp_path / "diagnosis" / "runs.sqlite3")
        key = repo.begin("owner", "actor", "report")
        _interrupt_recorded_run(repo, key)
        (record,) = registry.list_tasks(owner_id="owner", kind="diagnosis")
        assert record.status == "interrupted"
        with connect_sqlite(repo.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE diagnosis_runs SET status='completed', generation=2, finished_at=? "
                "WHERE diagnosis_id=?",
                ("2026-01-01T00:00:00Z", key),
            )
            stage_task_mirror(
                conn, "diagnosis", key, owner_id="owner", actor_id="actor", status="completed",
            )
        assert flush_task_outbox(repo.path) == 0
        with connect_sqlite(repo.path) as conn:
            seq, reason = conn.execute(
                "SELECT seq, conflict_reason FROM task_status_outbox"
            ).fetchone()
        assert reason
        assert repo.repair_outbox_conflict(seq=seq, expected_reason="wrong") is False
        assert registry.get(record.task_id, owner_id="owner").status == "interrupted"
        with connect_sqlite(repo.path) as conn:
            retained = conn.execute(
                "SELECT seq, conflict_reason FROM task_status_outbox"
            ).fetchone()
        assert tuple(retained) == (seq, reason)
        assert repo.repair_outbox_conflict(seq=seq, expected_reason=reason) is True
        assert registry.get(record.task_id, owner_id="owner").status == "completed"
        with connect_sqlite(repo.path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM task_status_outbox").fetchone()[0] == 0
    finally:
        bind_task_registry(None)


def test_diagnosis_repair_does_not_invent_a_reclaim(tmp_path):
    registry = TaskRegistry(tmp_path / "tasks.db")
    bind_task_registry(registry)
    try:
        repo = DiagnosisRepository(tmp_path / "diagnosis" / "runs.sqlite3")
        key = repo.begin("owner", "actor", "report")
        _interrupt_recorded_run(repo, key)
        (record,) = registry.list_tasks(owner_id="owner", kind="diagnosis")
        with connect_sqlite(repo.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE diagnosis_runs SET status='completed', finished_at=? WHERE diagnosis_id=?",
                ("2026-01-01T00:00:00Z", key),
            )
            stage_task_mirror(
                conn, "diagnosis", key, owner_id="owner", actor_id="actor", status="completed",
            )
        assert flush_task_outbox(repo.path) == 0
        with connect_sqlite(repo.path) as conn:
            seq, reason = conn.execute(
                "SELECT seq, conflict_reason FROM task_status_outbox"
            ).fetchone()
        assert repo.repair_outbox_conflict(seq=seq, expected_reason=reason) is False
        assert registry.get(record.task_id, owner_id="owner").status == "interrupted"
        with connect_sqlite(repo.path) as conn:
            assert conn.execute(
                "SELECT conflict_reason FROM task_status_outbox"
            ).fetchone()[0] == reason
    finally:
        bind_task_registry(None)


def test_later_diagnosis_delivery_repairs_a_proven_completion_conflict(tmp_path):
    registry = TaskRegistry(tmp_path / "tasks.db")
    bind_task_registry(registry)
    try:
        repo = DiagnosisRepository(tmp_path / "diagnosis" / "runs.sqlite3")
        key = repo.begin("owner", "actor", "report")
        _interrupt_recorded_run(repo, key)
        (record,) = registry.list_tasks(owner_id="owner", kind="diagnosis")
        with connect_sqlite(repo.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE diagnosis_runs SET status='completed', generation=2, finished_at=? "
                "WHERE diagnosis_id=?",
                ("2026-01-01T00:00:00Z", key),
            )
            stage_task_mirror(
                conn, "diagnosis", key, owner_id="owner", actor_id="actor", status="completed",
            )
        assert flush_task_outbox(repo.path) == 0
        assert repo.recover_expired() == 0
        assert registry.get(record.task_id, owner_id="owner").status == "completed"
    finally:
        bind_task_registry(None)
