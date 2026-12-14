"""Late historical monitor completions must not overwrite current ATS session state."""

from features.assistant import session_registry, session_store


def test_omitted_monitor_token_cannot_finish_a_tokened_run():
    session = {
        "session_id": "omit-finish", "owner_id": "alice", "status": "monitoring",
        "active_run": {"monitor_token": "live", "cluster_job_id": "job"},
        "messages": [], "steps": [],
    }
    session_registry.save_session_anchor(session)
    try:
        session_registry.finish_run_state(session, "cancelled")
        assert session["active_run"]["cluster_job_id"] == "job"
        assert session["status"] == "monitoring"
        anchors = session_store.load_anchors()
        assert anchors[session["session_id"]]["active_run"]["cluster_job_id"] == "job"
        session_registry.finish_run_state(session, "cancelled", monitor_token="live")
        assert session["active_run"] is None
        assert session["status"] == "cancelled"
        assert session["session_id"] not in session_store.load_anchors()
    finally:
        session_store.drop_anchor(session["session_id"], owner_id="alice")


def test_stale_monitor_token_cannot_finish_the_replacement_run():
    session = {
        "session_id": "stale-finish", "owner_id": "alice", "status": "monitoring",
        "active_run": {"monitor_token": "new", "cluster_job_id": "new-job"},
        "messages": [], "steps": [],
    }
    session_registry.save_session_anchor(session)
    try:
        session_registry.finish_run_state(session, "idle", monitor_token="old")
        assert session["active_run"]["cluster_job_id"] == "new-job"
        assert session["status"] == "monitoring"
        anchors = session_store.load_anchors()
        assert anchors[session["session_id"]]["active_run"]["cluster_job_id"] == "new-job"
        session_registry.finish_run_state(session, "done", monitor_token="new")
        assert session["active_run"] is None
        assert session["status"] == "done"
        assert session["session_id"] not in session_store.load_anchors()
    finally:
        session_store.drop_anchor(session["session_id"], owner_id="alice")


def test_historical_module_exposes_monitoring_only():
    from features.assistant import test_runs

    assert callable(test_runs._monitor_agent_run)
    for legacy in (
        "_execute_plan", "_start_test_with_plan", "_run_pre_actions",
        "execute_plan_start", "superseded_plan_result",
    ):
        assert not hasattr(test_runs, legacy), legacy
