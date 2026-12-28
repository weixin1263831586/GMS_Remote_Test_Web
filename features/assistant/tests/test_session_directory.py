"""Agent 会话目录、属主边界与 Controller 重启恢复回归：

- GET /api/agent/sessions 只返回本客户端/属主的会话（内存 + 锚点 + 历史记录合并）；
- 首条用户消息派生会话标题，持久锚点携带标题且不含敏感密码；
- DELETE /api/agent/sessions/{id} 清理内存会话、监控任务与锚点，他人不可见也不可删；
- 内存会话与持久化记录保持一致的属主边界；
- 重启后同属主可重建监控状态并续接，终态清锚点，损坏文件按空处理。
"""

from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from features.assistant import api, session_store
from features.assistant import session_registry as registry
from features.assistant.tests.test_agent_session_safety import _bare_request
from features.auth import CurrentUser
from tests.support.cluster_doubles import service_double


def _json(response) -> dict:
    return json.loads(response.body)


@contextmanager
def _client(request, client_id: str, owner_id: str | None = None):
    saved = api.get_client_id_from_request
    saved_owner = api.owner_id_from_request
    api.get_client_id_from_request = lambda _request: client_id
    api.owner_id_from_request = lambda _request: owner_id if owner_id is not None else client_id
    try:
        yield
    finally:
        api.get_client_id_from_request = saved
        api.owner_id_from_request = saved_owner


def _seed(session_id: str, client_id: str, *, status="idle", title=""):
    session = {
        "session_id": session_id,
        "client_id": client_id,
        "owner_id": client_id,
        "title": title,
        "status": status,
        "messages": [],
        "steps": [],
        "pending_plan": None,
        "active_run": None,
        "created_at": "2026-11-12T02:00:00+00:00",
        "updated_at": "2026-11-12T02:00:00+00:00",
    }
    api._agent_sessions[session_id] = session
    return session


@pytest.mark.parametrize("auth_method", ["agent_token", "machine_authority"])
@pytest.mark.parametrize("handler,args", [
    (api.list_agent_sessions, ()),
    (api.get_agent_session, ("s-private",)),
    (api.cancel_agent_session, ("s-private",)),
])
def test_machine_principals_cannot_access_private_assistant_sessions(auth_method, handler, args):
    from fastapi import HTTPException

    request = _bare_request()
    request.state.current_user = CurrentUser(
        id="agent:test", username="machine", role="agent_service",
        resource_owner_id="owner-a",
    )
    request.state.auth_method = auth_method
    with pytest.raises(HTTPException) as denied:
        asyncio.run(handler(*args, request))
    assert denied.value.status_code == 403


def test_directory_lists_only_own_sessions():
    saved = dict(api._agent_sessions)
    api._agent_sessions.clear()
    try:
        _seed("s-mine", "client-A")
        _seed("s-other", "client-B")
        request = _bare_request()
        with _client(request, "client-A"):
            result = _json(asyncio.run(api.list_agent_sessions(request)))
        sessions = result["data"]["sessions"]
        assert [item["session_id"] for item in sessions] == ["s-mine"]
        entry = sessions[0]
        assert entry["title"] == "未命名会话"
        assert entry["active"] is False
    finally:
        api._agent_sessions.clear()
        api._agent_sessions.update(saved)


def test_title_derived_from_first_user_message():
    from features.assistant.session_log import _append_message

    session = {"title": "", "messages": [], "steps": [], "updated_at": ""}
    _append_message(session, "user", "  \n跑 CtsWifiTestCases 并 retry\n第二行")
    assert session["title"] == "跑 CtsWifiTestCases 并 retry"
    _append_message(session, "user", "第二条消息不应覆盖标题")
    assert session["title"] == "跑 CtsWifiTestCases 并 retry"


def test_delete_drops_live_session_and_anchor(monkeypatch):
    saved = dict(api._agent_sessions)
    dropped = []
    monkeypatch.setattr(session_store, "drop_anchor", lambda sid, *, owner_id: dropped.append((sid, owner_id)))
    try:
        _seed("s-del", "client-A", status="monitoring")
        request = _bare_request()
        with _client(request, "client-A"):
            result = _json(asyncio.run(api.delete_agent_session("s-del", request)))
        assert result["success"] is True
        assert "s-del" not in api._agent_sessions
        assert dropped == [("s-del", "client-A")]
    finally:
        api._agent_sessions.clear()
        api._agent_sessions.update(saved)


def test_delete_rejects_foreign_session():
    saved = dict(api._agent_sessions)
    try:
        _seed("s-foreign", "client-B")
        request = _bare_request()
        with _client(request, "client-A"):
            result = _json(asyncio.run(api.delete_agent_session("s-foreign", request)))
        assert result["success"] is False
        assert "s-foreign" in api._agent_sessions
    finally:
        api._agent_sessions.clear()
        api._agent_sessions.update(saved)


@pytest.mark.parametrize("client_id,owner_id,expected_status", [
    ("client-old", "owner-a", 200),
    ("client-new", "owner-a", 200),
    ("client-new", "owner-b", 404),
])
def test_delete_transcript_only_session_after_restart(
    tmp_path, monkeypatch, client_id, owner_id, expected_status,
):
    transcripts = tmp_path / "transcripts"
    monkeypatch.setattr(session_store, "default_transcripts_dir", lambda: transcripts)
    monkeypatch.setattr(api, "owner_id_from_request", lambda _request: owner_id)
    saved = dict(api._agent_sessions)
    api._agent_sessions.clear()
    session_id = str(uuid.uuid4())
    session_store.save_transcript({
        "session_id": session_id, "client_id": "client-old", "owner_id": "owner-a",
        "status": "idle", "title": "重启前的历史会话",
        "messages": [{"role": "user", "content": "保留的对话"}], "steps": [],
    })
    try:
        # The directory includes transcripts even with no live state or anchor.
        own_entries = api._session_directory("owner-a")
        assert [item["session_id"] for item in own_entries] == [session_id]
        assert not session_store.load_anchors().get(session_id)
        assert session_id not in api._agent_sessions
        request = _bare_request()
        with _client(request, client_id, owner_id):
            response = asyncio.run(api.delete_agent_session(session_id, request))
        assert response.status_code == expected_status
        assert _json(response)["success"] is (expected_status == 200)
        if expected_status == 200:
            assert session_store.load_transcript(session_id) is None
            assert api._session_directory(owner_id) == []
        else:
            assert session_store.load_transcript(session_id) is not None
        assert session_id not in api._agent_sessions
    finally:
        api._agent_sessions.clear()
        api._agent_sessions.update(saved)


def test_anchor_roundtrip_keeps_title(tmp_path):
    session = {
        "session_id": "anchor-1",
        "client_id": "client-A",
        "owner_id": "client-A",
        "title": "烧写固件并跑 CTS",
        "status": "monitoring",
        "created_at": "2026-11-12T02:00:00+00:00",
        "updated_at": "2026-11-12T02:01:00+00:00",
        "active_run": {
            "automation_run_id": "run-1",
            "started_at": "2026-11-12T02:01:00+00:00",
        },
        "workspace_context": {"device_ids": ["D1"]},
        "messages": [{"role": "user", "content": "不应落盘"}],
    }
    store = tmp_path / "sessions.json"
    session_store.save_anchor(session, store)
    anchor = session_store.load_anchors(store)["anchor-1"]
    assert anchor["title"] == "烧写固件并跑 CTS"
    assert "messages" not in anchor
    entry = api._session_directory_entry("anchor-1", anchor)
    assert entry["title"] == "烧写固件并跑 CTS"
    assert entry["status"] == "monitoring"


def test_transcript_persist_and_restore_after_restart(tmp_path, monkeypatch):
    """强刷/重启恢复回归：消息落盘 → 内存清空 → 恢复正文。"""
    from features.assistant.session_log import _append_message

    transcripts = tmp_path / "transcripts"
    monkeypatch.setattr(session_store, "default_transcripts_dir", lambda: transcripts)
    saved_sessions = dict(api._agent_sessions)
    session = {
        "session_id": str(uuid.uuid4()),
        "client_id": "client-A",
        "owner_id": "client-A",
        "title": "",
        "status": "idle",
        "messages": [],
        "steps": [],
        "pending_plan": None,
        "active_run": None,
        "workspace_context": {"device_ids": ["D1"]},
        "created_at": "2026-11-12T02:00:00+00:00",
        "updated_at": "2026-11-12T02:00:00+00:00",
    }
    transcripts = tmp_path / "transcripts"
    session_store.save_transcript(session, transcripts)  # 无消息，不落盘
    assert not list(transcripts.glob("*.json"))

    _append_message(session, "user", "跑 CtsWifiTestCases 并 retry")
    _append_message(session, "assistant", "已解析为多阶段工作流（计划 v1）")
    files = list(transcripts.glob("*.json"))
    assert len(files) == 1
    assert files[0].stat().st_mode & 0o777 == 0o600

    # 重启后内存清空，从记录恢复；无锚点（active_run 为空）走纯记录恢复。
    record = session_store.load_transcript(session["session_id"], transcripts)
    assert [m["content"] for m in record["messages"]] == [
        "跑 CtsWifiTestCases 并 retry", "已解析为多阶段工作流（计划 v1）"]
    assert record["title"] == "跑 CtsWifiTestCases 并 retry"

    restored = api._restore_session_from_transcript(session["session_id"], "client-A", "client-A")
    assert restored is not None
    assert [m["content"] for m in restored["messages"]] == [
        "跑 CtsWifiTestCases 并 retry", "已解析为多阶段工作流（计划 v1）"]
    assert restored["status"] == "idle"
    # 立即清内存，避免污染同进程的其它目录断言。
    api._agent_sessions.pop(session["session_id"], None)

    # 他人不可恢复
    assert api._restore_session_from_transcript(session["session_id"], "client-B", "client-B") is None
    api._agent_sessions.clear()
    api._agent_sessions.update(saved_sessions)

    # DELETE 清记录
    session_store.drop_transcript(session["session_id"], transcripts, owner_id="client-A")
    assert session_store.load_transcript(session["session_id"], transcripts) is None


def test_transcript_running_status_downgrades_on_restore(tmp_path, monkeypatch):
    """记录里的 running 状态在重启后无人续接，恢复为 idle。"""
    session_id = str(uuid.uuid4())
    transcripts = tmp_path / "transcripts"
    transcripts.mkdir(parents=True)
    monkeypatch.setattr(session_store, "default_transcripts_dir", lambda: transcripts)
    (transcripts / f"{session_id}.json").write_text(json.dumps({
        "version": 1, "session_id": session_id, "client_id": "client-A",
        "owner_id": "client-A", "title": "运行中会话", "status": "running",
        "workspace_context": {}, "created_at": "2026-11-12T02:00:00+00:00",
        "updated_at": "2026-11-12T02:01:00+00:00",
        "messages": [], "steps": [],
    }), encoding="utf-8")
    restored = api._restore_session_from_transcript(session_id, "client-A", "client-A")
    assert restored is not None
    assert restored["status"] == "idle"
    assert restored["recovered"] is True
    api._agent_sessions.pop(session_id, None)


def test_directory_includes_transcript_only_sessions(tmp_path, monkeypatch):
    """重启后目录仍能看到会话（记录文件来源）。"""
    saved_sessions = dict(api._agent_sessions)
    session_id = str(uuid.uuid4())
    record = {
        "session_id": session_id, "client_id": "client-A", "owner_id": "client-A",
        "title": "重启前会话", "status": "done", "workspace_context": {},
        "created_at": "2026-11-12T02:00:00+00:00",
        "updated_at": "2026-11-12T02:01:00+00:00", "messages": [], "steps": [],
    }
    monkeypatch.setattr(session_store, "load_transcripts", lambda: {session_id: record})
    try:
        entries = api._session_directory("client-A")
        assert [e["session_id"] for e in entries] == [session_id]
        assert entries[0]["title"] == "重启前会话"
        assert entries[0]["active"] is False
    finally:
        api._agent_sessions.clear()
        api._agent_sessions.update(saved_sessions)


def test_transcript_rejects_non_uuid_session_id(tmp_path):
    """路径注入防护：非 uuid 会话 ID 不落盘也不读取。"""
    session = {"session_id": "../../etc/passwd", "client_id": "c",
               "messages": [{"role": "user", "content": "x"}], "steps": []}
    session_store.save_transcript(session, tmp_path)
    assert list(tmp_path.glob("*.json")) == []
    assert session_store.load_transcript("../../etc/passwd", tmp_path) is None
    assert session_store.drop_transcript("../../etc/passwd", tmp_path, owner_id="c") is None


def test_ownerless_legacy_transcript_is_never_restored_or_listed(tmp_path, monkeypatch):
    session_id = str(uuid.uuid4())
    transcripts = tmp_path / "transcripts"
    transcripts.mkdir()
    monkeypatch.setattr(session_store, "default_transcripts_dir", lambda: transcripts)
    path = transcripts / f"{session_id}.json"
    path.write_text(json.dumps({"session_id": session_id, "client_id": "client-A",
                                "owner_id": "", "messages": []}), encoding="utf-8")
    assert api._restore_session_from_transcript(session_id, "client-A", "client-A") is None
    assert not any(row["session_id"] == session_id for row in api._session_directory("client-A"))
    assert path.exists()


@pytest.mark.asyncio
async def test_session_reuse_requires_the_original_owner(monkeypatch):
    monkeypatch.setattr(registry, "_agent_sessions", {})
    first = await registry.get_or_create_session(None, "actor", "owner-a")
    first["messages"].append({"content": "private"})
    second = await registry.get_or_create_session(first["session_id"], "actor", "owner-b")
    assert first["session_id"] != second["session_id"]
    assert second["messages"] == []
    assert first["owner_id"] == "owner-a"
    assert not registry.session_owned_by(first, "owner-b")


def test_retained_owner_isolation_when_live_session_id_collides(monkeypatch):
    sid = str(uuid.uuid4())
    retained = {
        "session_id": sid, "client_id": "actor-a", "owner_id": "owner-a", "title": "recorded title",
        "messages": [{"role": "user", "content": "retained"}], "active_run": {"cluster_job_id": "one"},
    }
    live = {**retained, "client_id": "actor-b", "owner_id": "owner-b", "title": "another owner's title"}
    monkeypatch.setattr(registry, "_agent_sessions", {sid: live})
    session_store.save_anchor(retained)
    session_store.save_transcript(retained)

    assert [row["title"] for row in registry._session_directory("owner-a")] == ["recorded title"]
    assert registry.restore_session(sid, "actor-a", "owner-a") is None
    assert registry._restore_session_from_transcript(sid, "actor-a", "owner-a") is None
    with pytest.raises(ValueError, match="owner mismatch"):
        session_store.save_anchor(live)
    assert registry._agent_sessions[sid] is live
    assert registry.delete_session(sid, "actor-b", "owner-b").status_code == 200
    session_store.save_transcript(live)
    assert session_store.load_anchors()[sid]["owner_id"] == "owner-a"
    assert session_store.load_transcript(sid)["owner_id"] == "owner-a"


def test_deleted_session_cannot_be_written_by_a_late_callback(monkeypatch):
    sid = str(uuid.uuid4())
    live = {"session_id": sid, "client_id": "actor", "owner_id": "owner",
            "messages": [{"role": "user", "content": "text"}], "active_run": {"cluster_job_id": "one"}}
    monkeypatch.setattr(registry, "_agent_sessions", {sid: live})
    session_store.save_anchor(live)
    session_store.save_transcript(live)

    assert registry.delete_session(sid, "actor", "owner").status_code == 200
    session_store.save_anchor(live)
    session_store.save_transcript(live)
    assert sid not in session_store.load_anchors()
    assert session_store.load_transcript(sid) is None


def _agent_request(resource_owner_id: str = "user-42"):
    principal = CurrentUser(
        id="agent:t1",
        username="agent",
        role="agent_service",
        resource_owner_id=resource_owner_id,
    )
    return SimpleNamespace(
        state=SimpleNamespace(current_user=principal),
        headers={},
        cookies={},
        client=SimpleNamespace(host="127.0.0.1", port=80),
        method="POST",
        url=None,
        query_params={},
    )


def _tmp_store(tmp_path):
    return tmp_path / "agent_sessions.json"


def test_ats_submission_persists_run_id_without_restarting_legacy_execution(tmp_path):
    store = _tmp_store(tmp_path)
    session = {
        "session_id": "s-anchor", "client_id": "c1", "owner_id": "user-42",
        "status": "monitoring",
        "messages": [], "steps": [], "workspace_context": {},
        "active_run": {
            "automation_run_id": "ats-9",
            "monitor_token": "ats-token",
        },
    }
    with patch.object(registry.session_store, "default_sessions_path", return_value=store):
        registry.save_session_anchor(session)
    anchor = session_store.load_anchors(store)["s-anchor"]
    assert anchor["active_run"]["automation_run_id"] == "ats-9"
    assert anchor["client_id"] == "c1"


def test_anchor_never_persists_pre_actions_password(tmp_path):
    session = {
        "session_id": "s-secret",
        "client_id": "c1",
        "owner_id": "user-42",
        "status": "running",
        "active_run": {
            "plan": {"pre_actions": [{"type": "connect_wifi", "password": "wifi-secret-pw"}]},
            "cluster_job_id": "job-1",
            "attempt_id": "a",
        },
    }
    store = _tmp_store(tmp_path)
    with patch.object(session_store, "default_sessions_path", return_value=store):
        session_store.save_anchor(session)
    raw = store.read_text(encoding="utf-8")
    assert "wifi-secret-pw" not in raw
    assert "pre_actions" not in raw
    anchors = session_store.load_anchors(store)
    assert anchors["s-secret"]["active_run"]["cluster_job_id"] == "job-1"


def test_restored_session_rebuilds_monitoring_state_for_owner(tmp_path):
    store = _tmp_store(tmp_path)
    session_store.save_anchor({
        "session_id": "s-res",
        "client_id": "c1",
        "owner_id": "user-42",
        "status": "monitoring",
        "active_run": {"cluster_job_id": "job-7", "attempt_id": "a2", "worker_id": "w2", "monitor_token": "generation-7"},
        "workspace_context": {"scope_mode": "cluster", "worker_id": "w2"},
        "created_at": "2026-10-16T00:00:00",
        "updated_at": "2026-10-16T00:00:00",
    }, path=store)

    with patch.object(registry.session_store, "default_sessions_path", return_value=store):
        rebuilt = api._restore_session("s-res", "c1", "user-42")
        assert rebuilt is not None
        assert rebuilt["active_run"]["cluster_job_id"] == "job-7"
        assert rebuilt["active_run"]["monitor_token"] == "generation-7"
        assert rebuilt["status"] == "monitoring"
        assert rebuilt.get("recovered") is True
        # Matching the recorded actor does not authorize another owner.
        assert api._restore_session("s-res", "c1", "someone-else") is None
        # 无 cluster_job_id 的锚点不构成可恢复会话
        session_store.save_anchor({"session_id": "s-empty", "client_id": "c1", "owner_id": "user-42"}, path=store)
        assert api._restore_session("s-empty", "c1", "user-42") is None


def test_recovered_session_without_plan_still_tracked_to_terminal(tmp_path):
    """恢复会话无持久化 plan：降级为纯跟踪，等任务终态并清锚点。"""
    from features.assistant import test_runs

    session = {
        "session_id": "s-track",
        "client_id": "c1",
        "owner_id": "user-42",
        "status": "monitoring",
        "recovered": True,
        "active_run": {"cluster_job_id": "job-8", "attempt_id": "a1"},
        "workspace_context": {},
        "messages": [],
        "steps": [],
    }
    api._agent_sessions["s-track"] = session
    jobs = iter([
        {"id": "job-8", "status": "running", "assigned_worker_id": "w1"},
        {"id": "job-8", "status": "completed", "assigned_worker_id": "w1"},
    ])
    cluster = service_double(repository=SimpleNamespace(
        get_job=MagicMock(side_effect=lambda _id: next(jobs))
    ))
    report = {
        "timestamp": "cluster-job-8",
        "report_id": "cluster:job-8:attempt-1",
        "status": "completed",
        "fail": 0,
        "total": 1,
        "cluster_job_id": "job-8",
    }
    request = _agent_request("user-42")

    async def no_wait(_seconds):
        return None

    try:
        with (
            patch("features.cluster.get_cluster_service", return_value=cluster),
            patch.object(test_runs, "_report_for_cluster_job", return_value=report),
            patch.object(test_runs.asyncio, "sleep", side_effect=no_wait),
        ):
            asyncio.run(api._monitor_agent_run("s-track", request))
    finally:
        api._agent_sessions.pop("s-track", None)
        api._agent_monitor_tasks.pop("s-track", None)

    assert session["status"] == "done"
    assert session["active_run"] is None
    assert session["workspace_context"]["cluster_job_id"] == "job-8"
    assert session["workspace_context"]["report_timestamp"] == "cluster-job-8"


def test_get_agent_session_restores_and_resumes_monitoring(tmp_path):
    store = _tmp_store(tmp_path)
    session_store.save_anchor({
        "session_id": "s-api",
        "client_id": "c1",
        "owner_id": "user-42",
        "status": "monitoring",
        "active_run": {"cluster_job_id": "job-9", "attempt_id": "a1", "worker_id": "w1"},
        "created_at": "2026-10-16T00:00:00",
        "updated_at": "2026-10-16T00:00:00",
    }, path=store)

    request = _agent_request("user-42")

    async def monitor(*_args):
        await asyncio.Event().wait()

    async def scenario():
        with (
            patch.object(registry.session_store, "default_sessions_path", return_value=store),
            patch.object(api, "_monitor_agent_run", new=AsyncMock(side_effect=monitor)),
        ):
            request.state.current_user = CurrentUser("user-42", "operator", "user")
            request.state.auth_method = "session"
            try:
                response = await api.get_agent_session("s-api", request)
                body = json.loads(response.body.decode("utf-8"))
                assert body["data"]["session"]["active_run"]["cluster_job_id"] == "job-9"
                task = api._agent_monitor_tasks.get("s-api")
                assert task is not None and not task.done()
                intruder = _agent_request("intruder")
                intruder.state.current_user = CurrentUser(
                    id="someone-else", username="intruder", role="user",
                )
                intruder.state.auth_method = "session"
                response = await api.get_agent_session("s-api", intruder)
                body = json.loads(response.body.decode("utf-8"))
                assert body["data"]["expired"] is True
                assert api._agent_monitor_tasks.get("s-api") is task
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                assert "s-api" not in api._agent_monitor_tasks
            finally:
                api._agent_sessions.pop("s-api", None)
                api._agent_monitor_tasks.pop("s-api", None)

    asyncio.run(scenario())


def test_terminal_states_clear_anchor(tmp_path):
    store = _tmp_store(tmp_path)
    session = {
        "session_id": "s-term",
        "client_id": "c1",
        "owner_id": "user-42",
        "status": "monitoring",
        "messages": [],
        "steps": [],
        "active_run": {"cluster_job_id": "job-3", "attempt_id": "a"},
    }
    with patch.object(registry.session_store, "default_sessions_path", return_value=store):
        registry.save_session_anchor(session)
        assert json.loads(store.read_text(encoding="utf-8"))["sessions"].get("s-term")
        session["active_run"] = None
        registry.clear_session_anchor(session)
        assert not json.loads(store.read_text(encoding="utf-8"))["sessions"].get("s-term")


def test_corrupt_store_loads_empty(tmp_path):
    store = _tmp_store(tmp_path)
    store.write_text('{"sessions": {"x": broken', encoding="utf-8")
    assert session_store.load_anchors(store) == {}
    store.write_text("not json at all", encoding="utf-8")
    assert session_store.load_anchors(store) == {}


def test_anchor_store_file_and_tmp_are_owner_only(tmp_path):
    """锚点文件 0600：umask 022 下不得出现 0644。"""
    import os
    import stat

    store = _tmp_store(tmp_path)
    old_umask = os.umask(0o022)
    try:
        session_store.save_anchor(
            {"session_id": "s-mode", "client_id": "c1", "owner_id": "u1"},
            path=store,
        )
    finally:
        os.umask(old_umask)
    assert stat.S_IMODE(store.stat().st_mode) == 0o600
    # 原子替换后不残留临时文件。
    assert not list(tmp_path.glob("*.tmp"))


def test_save_anchor_failure_marks_session_unrecoverable(caplog):
    """持久化失败不再静默：日志提升为 warning，并在会话上标记不可恢复。"""
    import logging

    session = {"session_id": "s-fail", "client_id": "c1"}
    with caplog.at_level(logging.WARNING, logger=api.logger.name), patch.object(
        registry.session_store, "save_anchor", side_effect=OSError("disk full")
    ):
        registry.save_session_anchor(session)
    assert session.get("recovery_anchor_failed") is True
    assert any("不可恢复" in record.message for record in caplog.records)


def test_clear_anchor_success_resets_failure_flag():
    session = {
        "session_id": "s-reset",
        "client_id": "c1",
        "recovery_anchor_failed": True,
    }
    registry.clear_session_anchor(session)
    assert "recovery_anchor_failed" not in session


def test_restore_reuses_live_session_for_same_owner_instead_of_rebuild(tmp_path):
    """同属主第二客户端恢复时必须复用内存会话对象。

    监控任务正持有并更新内存对象；若从锚点重建覆盖，监控会继续写旧
    对象、新查询拿到停滞副本（同属主并发恢复竞态场景）。
    """
    store = _tmp_store(tmp_path)
    session_store.save_anchor({
        "session_id": "s-live",
        "client_id": "c1",
        "owner_id": "user-42",
        "status": "monitoring",
        "active_run": {"cluster_job_id": "job-x", "attempt_id": "a1", "worker_id": "w1"},
        "created_at": "2026-10-26T00:00:00",
        "updated_at": "2026-10-26T00:00:00",
    }, path=store)
    live_session = {
        "session_id": "s-live",
        "client_id": "c1",
        "owner_id": "user-42",
        "status": "monitoring",
        "messages": [{"role": "assistant", "content": "运行中"}],
        "steps": [{"title": "监控中"}],
        "active_run": {"cluster_job_id": "job-x", "monitor_token": "tok-live"},
        "workspace_context": {"cluster_job_id": "job-x"},
    }
    api._agent_sessions["s-live"] = live_session
    try:
        with patch.object(
            registry.session_store, "default_sessions_path", return_value=store,
        ):
            restored = api._restore_session("s-live", "client-b", "user-42")
        assert restored is live_session  # 同一对象，不是锚点重建
        assert restored["client_id"] == "client-b"
        assert restored["messages"] == [{"role": "assistant", "content": "运行中"}]
        assert restored["active_run"]["monitor_token"] == "tok-live"
        assert restored.get("recovered") is not True
    finally:
        api._agent_sessions.pop("s-live", None)


def test_failed_ats_monitor_clears_anchor_without_relaunching_test(tmp_path):
    store = _tmp_store(tmp_path)
    session = {
        "session_id": "s-failstart", "client_id": "c1", "owner_id": "user-42",
        "status": "monitoring", "messages": [], "steps": [],
        "active_run": {"automation_run_id": "ats-failed", "monitor_token": "ats-token"},
        "workspace_context": {},
    }
    with patch.object(registry.session_store, "default_sessions_path", return_value=store):
        registry.save_session_anchor(session)
        assert "s-failstart" in session_store.load_anchors(store)
        registry.finish_run_state(session, "error", monitor_token="ats-token")
    assert session["status"] == "error"
    assert session["active_run"] is None
    assert not session_store.load_anchors(store).get("s-failstart")


def test_monitor_recovery_reuses_business_steps_for_ats_and_cluster():
    from features.assistant.session_log import begin_monitor_recovery, confirm_monitor_recovery

    for active, title, data in (
        ({"automation_run_id": "ats-1"}, "创建 ATS 工作流", {"automation_run_id": "ats-1"}),
        ({"cluster_job_id": "job-1"}, "启动测试", {"correlation": {"cluster_job_id": "job-1"}}),
    ):
        active["started_at"] = "2026-11-30T09:00:00Z"
        step = {"id": "task", "title": title, "status": "running", "detail": "实际任务进度",
                "created_at": active["started_at"], "started_at": active["started_at"], "data": data}
        session = {"steps": [step], "active_run": active}
        begin_monitor_recovery(session, active)
        begin_monitor_recovery(session, active)
        assert session["steps"] == [step]
        assert active["monitor_step_id"] == "task"
        assert active["monitor_recovering"] is True
        confirm_monitor_recovery(session, active)
        assert "monitor_recovering" not in active
        assert session["steps"] == [step]
        assert step["status"] == "running"
        assert step["detail"] == "实际任务进度"
