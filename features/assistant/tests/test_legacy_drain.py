"""旧 Agent 监控退出前的恢复/收尾回归（只读监控契约）。

恢复会话对集群 Job 只做只读跟踪与终态收尾：

- Worker 重新分配（attempt 变化）后，报告关联必须跟随 job 权威的
  ``current_attempt_id``，不得落到旧锚点 ``attempt_id`` 关联的过期报告；
- 旧集群记录缺少 ``current_attempt_id`` 时，锚点 ``attempt_id`` 作为兼容
  兜底；
- 失败报告只记录结果并引导到 GMS ATS，绝不复用旧同意重新派发 Retry，
  终态照常清理 active_run 与恢复锚点。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.support.cluster_doubles import service_double


def _tmp_store(tmp_path):
    return tmp_path / "agent_sessions.json"


def _recovered_session(session_id: str, job_id: str, anchor_attempt: str) -> dict:
    return {
        "session_id": session_id,
        "client_id": "c1",
        "owner_id": "alice",
        "status": "monitoring",
        # Controller 重启后从锚点重建：plan 不落盘，监控降级为纯只读跟踪。
        "recovered": True,
        "active_run": {"cluster_job_id": job_id, "attempt_id": anchor_attempt},
        "workspace_context": {},
        "messages": [],
        "steps": [],
    }


def _patch_drain_env(monkeypatch, tmp_path, session, jobs):
    """Bind the cluster double, tmp anchor store and a no-delay event loop."""
    from features.assistant import session_registry, session_store, test_runs

    cluster = service_double(repository=SimpleNamespace(
        get_job=MagicMock(side_effect=lambda _job_id: next(jobs)),
    ))
    monkeypatch.setattr("features.cluster.get_cluster_service", lambda: cluster)

    async def no_wait(_seconds):
        return None

    monkeypatch.setattr(test_runs.asyncio, "sleep", no_wait)
    store = _tmp_store(tmp_path)
    monkeypatch.setattr(
        session_store, "default_sessions_path", lambda: store,
    )
    monkeypatch.setitem(session_registry._agent_sessions, session["session_id"], session)
    return store


@pytest.mark.asyncio
async def test_reassigned_job_tracks_authoritative_attempt_not_stale_anchor(
    tmp_path, monkeypatch,
):
    """锚点 attempt 过期 + job 已换新 attempt：只关联新 attempt 的报告。"""
    from features.assistant import session_store, test_runs

    session = _recovered_session("s-drain-reassign", "job-1", "attempt-1")
    jobs = iter([
        {"id": "job-1", "status": "running",
         "assigned_worker_id": "worker-2", "current_attempt_id": "attempt-2"},
        {"id": "job-1", "status": "completed",
         "assigned_worker_id": "worker-2", "current_attempt_id": "attempt-2"},
    ])
    store = _patch_drain_env(monkeypatch, tmp_path, session, jobs)
    report_a2 = {
        "timestamp": "cluster-job-1:attempt-2",
        "report_id": "cluster:job-1:attempt-2",
        "status": "completed",
        "fail": 0,
        "total": 3,
        "attempt_id": "attempt-2",
    }
    observed_attempts = []

    def report_for(job_id, attempt_id="", owner_id=""):
        observed_attempts.append(attempt_id)
        # 镜像 failure_analysis._report_for_cluster_job 的 attempt 过滤：
        # 只有 attempt 匹配的报告可见，旧 attempt 查询拿不到结果。
        if attempt_id == "attempt-2":
            return dict(report_a2)
        return None

    monkeypatch.setattr(test_runs, "_report_for_cluster_job", report_for)

    await asyncio.wait_for(
        test_runs._monitor_agent_run(session["session_id"], SimpleNamespace()),
        timeout=5,
    )

    assert session["status"] == "done"
    assert session["active_run"] is None
    # 权威 attempt 来自 job.current_attempt_id，旧锚点 attempt 从未参与关联。
    assert observed_attempts == ["attempt-2"]
    assert session["workspace_context"]["attempt_id"] == "attempt-2"
    assert session["workspace_context"]["report_timestamp"] == "cluster-job-1:attempt-2"
    completion = next(
        item for item in session["messages"] if "集群测试完成" in item.get("content", "")
    )
    assert completion["data"]["attempt_id"] == "attempt-2"
    assert "s-drain-reassign" not in session_store.load_anchors(store)


@pytest.mark.asyncio
async def test_missing_current_attempt_id_falls_back_to_anchor_attempt(
    tmp_path, monkeypatch,
):
    """旧集群记录无 current_attempt_id：兼容回退到锚点 attempt_id。"""
    from features.assistant import session_store, test_runs

    session = _recovered_session("s-drain-fallback", "job-2", "attempt-1")
    jobs = iter([
        # 历史记录形态：没有 current_attempt_id 字段。
        {"id": "job-2", "status": "completed", "assigned_worker_id": "worker-1"},
    ])
    store = _patch_drain_env(monkeypatch, tmp_path, session, jobs)
    report_a1 = {
        "timestamp": "cluster-job-2:attempt-1",
        "report_id": "cluster:job-2:attempt-1",
        "status": "completed",
        "fail": 0,
        "total": 1,
        "attempt_id": "attempt-1",
    }
    observed_attempts = []

    def report_for(job_id, attempt_id="", owner_id=""):
        observed_attempts.append(attempt_id)
        if attempt_id == "attempt-1":
            return dict(report_a1)
        return None

    monkeypatch.setattr(test_runs, "_report_for_cluster_job", report_for)

    await asyncio.wait_for(
        test_runs._monitor_agent_run(session["session_id"], SimpleNamespace()),
        timeout=5,
    )

    assert session["status"] == "done"
    assert observed_attempts == ["attempt-1"]
    assert session["workspace_context"]["attempt_id"] == "attempt-1"
    assert session["workspace_context"]["report_timestamp"] == "cluster-job-2:attempt-1"
    assert "s-drain-fallback" not in session_store.load_anchors(store)


@pytest.mark.asyncio
async def test_failed_report_records_result_and_defers_retry_to_ats(
    tmp_path, monkeypatch,
):
    """失败报告只记录结果并引导到 GMS ATS，不复用旧同意派发 Retry。"""
    from features.assistant import session_store, test_runs

    session = _recovered_session("s-drain-failed", "job-3", "attempt-3")
    jobs = iter([
        {"id": "job-3", "status": "completed",
         "assigned_worker_id": "worker-3", "current_attempt_id": "attempt-3"},
    ])
    store = _patch_drain_env(monkeypatch, tmp_path, session, jobs)
    report_for = MagicMock(return_value={
        "timestamp": "cluster-job-3:attempt-3",
        "report_id": "cluster:job-3:attempt-3",
        "status": "completed",
        "fail": 1,
        "total": 2,
        "attempt_id": "attempt-3",
    })
    monkeypatch.setattr(test_runs, "_report_for_cluster_job", report_for)
    start_test = AsyncMock()
    monkeypatch.setattr(test_runs, "_start_test_with_plan", start_test)

    await asyncio.wait_for(
        test_runs._monitor_agent_run(session["session_id"], SimpleNamespace()),
        timeout=5,
    )

    # 只读监控：不重新派发任何测试/Retry。
    start_test.assert_not_awaited()
    assert report_for.call_args.args[1] == "attempt-3"
    failure = next(
        item for item in session["messages"] if "历史集群测试失败" in item.get("content", "")
    )
    assert "GMS ATS" in failure["content"]
    result_step = next(
        item for item in session["steps"] if item.get("title") == "读取集群测试结果"
    )
    # 步骤状态反映 job 终态（completed → done）；报告级失败由失败消息表达。
    assert result_step["status"] == "done"
    assert "cluster-job-3:attempt-3" in result_step["detail"]
    assert session["workspace_context"]["report_timestamp"] == "cluster-job-3:attempt-3"
    # 终态收尾照常：active_run 清空、恢复锚点清除。
    assert session["active_run"] is None
    assert "s-drain-failed" not in session_store.load_anchors(store)
