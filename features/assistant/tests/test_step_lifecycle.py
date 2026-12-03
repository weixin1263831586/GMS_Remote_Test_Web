"""Shared step lifecycle: stable identity, durable terminal state, restart ownership."""
from copy import deepcopy

import pytest

from features.assistant import failure_analysis, planning_recovery, session_log


def test_planning_terminal_persisted_and_cannot_reopen(monkeypatch):
    saved = []
    monkeypatch.setattr(session_log, "_persist_transcript", lambda session: saved.append(deepcopy(session)))
    session = {"steps": [], "messages": []}
    state = planning_recovery.PlanningState("查询")
    planning_recovery.progress(session, state, "running", "等待模型", waiting=True)
    first = session["steps"][0]
    started = first["started_at"]
    session_log._append_step(session, "搜索知识空间", "done", "找到证据")
    planning_recovery.progress(session, state, "running", "第 3 轮", waiting=True)
    planning_recovery.finish_progress(session, state, "done", "本轮规划已结束")
    step = session["steps"][0]
    assert step["id"] == state.progress_id
    assert step["started_at"] == started
    assert step["activity_seq"] > session["steps"][1]["activity_seq"]
    assert step["finished_at"] and step["duration_seconds"] >= 0
    assert saved[-1]["steps"][0] == step
    planning_recovery.progress(session, state, "running", "迟到的模型响应", waiting=True)
    assert step["status"] == "done"
    assert step["detail"] == "本轮规划已结束"


def test_orphan_planning_does_not_close_durable_monitor(monkeypatch):
    monkeypatch.setattr(session_log, "_persist_transcript", lambda session: None)
    session = {"steps": [], "messages": [], "active_run": {"redmine_run_id": "run", "redmine_issue_id": 7}}
    state = planning_recovery.PlanningState("查询")
    planning_recovery.progress(session, state, "running", "等待模型")
    session_log._append_step(session, "Redmine #7 分析", "running", "等待后台", {"redmine_run_id": "run"})
    session_log.close_unowned_steps(session)
    assert session["steps"][0]["status"] == "warning"
    assert session["steps"][0]["finished_at"]
    assert session["steps"][1]["status"] == "running"
    next_state = planning_recovery.PlanningState("下一轮")
    planning_recovery.progress(session, next_state, "running", "新任务")
    assert next_state.progress_id != state.progress_id
    assert session["steps"][0]["status"] == "warning"


def test_warning_paths_settle_and_save(monkeypatch):
    saved = []
    monkeypatch.setattr(session_log, "_persist_transcript", lambda session: saved.append(deepcopy(session)))
    session = {"steps": [], "messages": [], "session_id": "step-lifecycle-test"}
    state = planning_recovery.PlanningState("查询")
    planning_recovery.progress(session, state, "running", "等待模型")
    try:
        planning_recovery.fail(session, state, "模型超时", "timeout")
        assert session["steps"][0]["status"] == "warning"
        assert session["steps"][0]["finished_at"]
        assert saved[-1]["steps"][0]["duration_seconds"] >= 0
    finally:
        planning_recovery.discard(session["session_id"])


def test_update_by_id_survives_redacted_record_copy(monkeypatch):
    monkeypatch.setattr(session_log, "_persist_transcript", lambda session: None)
    session = {"steps": [], "messages": []}
    step_id = session_log._append_step(session, "报告分析", "running", "分析中")
    original = session["steps"][0]
    session_log._append_message(session, "assistant", "后台状态")
    assert session["steps"][0] is not original
    assert session_log.update_step(session, step_id, "done", "分析结束")
    assert session["steps"][0]["status"] == "done"
    assert original["status"] == "running"


@pytest.mark.asyncio
async def test_report_analysis_rejection_settles_original_card(monkeypatch):
    monkeypatch.setattr(session_log, "_persist_transcript", lambda session: None)
    session = {"steps": [], "messages": []}
    assert await failure_analysis._analyze_saved_report(session, "report") is None
    assert len(session["steps"]) == 1
    assert session["steps"][0]["status"] == "warning"
    assert session["steps"][0]["finished_at"]
