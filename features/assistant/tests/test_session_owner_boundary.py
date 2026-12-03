"""An actor identifier never overrides an explicit private session owner."""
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
    assert not registry.session_owned_by(first, "actor", "owner-b")
