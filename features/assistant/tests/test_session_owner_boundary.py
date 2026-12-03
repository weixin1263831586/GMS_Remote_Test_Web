"""Private session ownership is consistent across live state and retained records."""
import uuid

import pytest

from features.assistant import session_registry as registry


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
    from features.assistant import session_store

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
    from features.assistant import session_store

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
