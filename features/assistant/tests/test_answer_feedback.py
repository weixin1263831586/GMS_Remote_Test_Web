"""Feedback stays with an eligible owned answer and survives a stale transcript save."""

from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from features.assistant import api, session_store
from foundation.web.error_model import register_api_error_handler


def test_answer_feedback_is_owner_scoped_idempotent_and_keeps_the_original_message(tmp_path, monkeypatch):
    session_id = str(uuid4())
    response = {"id": "policy", "role": "assistant", "content": "查阅授权索引",
                "data": {"gms_policy_lookup": "section:topic:Vulkan;android=17"}}
    session = {"session_id": session_id, "owner_id": "owner", "client_id": "browser",
               "messages": [{"id": "user", "role": "user", "content": "Vulkan 要求"}, response]}
    session_store.save_transcript(session, tmp_path)
    monkeypatch.setattr(session_store, "default_transcripts_dir", lambda: tmp_path)
    monkeypatch.setattr(api, "require_human_principal_when_auth_required", lambda _: None)
    monkeypatch.setattr(api, "get_client_id_from_request", lambda _: "browser")
    monkeypatch.setattr(api, "owner_id_from_request", lambda req: req.headers.get("X-Owner", ""))
    app = FastAPI()
    register_api_error_handler(app)
    app.include_router(api.router)
    url = f"/api/agent/sessions/{session_id}/messages/policy/feedback"
    with TestClient(app) as client:
        denied = client.put(url, json={"reason": "wrong_value"}, headers={"X-Owner": "other"})
        assert denied.status_code == 404 and denied.json()["code"] == "NOT_FOUND"
        assert client.put(url.replace("/policy/", "/user/"), json={"reason": "wrong_scope"},
                          headers={"X-Owner": "owner"}).status_code == 404
        assert client.put(url, json={"reason": "unknown"}, headers={"X-Owner": "owner"}).status_code == 422
        first = client.put(url, json={"reason": "wrong_value"}, headers={"X-Owner": "owner"})
        retry = client.put(url, json={"reason": "wrong_value"}, headers={"X-Owner": "owner"})
        assert first.status_code == retry.status_code == 200
        assert first.json()["data"] == retry.json()["data"]
    session_store.save_transcript(session, tmp_path)
    retained = session_store.load_transcript(session_id, tmp_path)["messages"][-1]
    assert retained["content"] == response["content"]
    assert retained["data"]["gms_policy_lookup"] == response["data"]["gms_policy_lookup"]
    assert retained["data"]["answer_feedback"]["reason"] == "wrong_value"


def test_transcript_cannot_be_overwritten_by_different_owner(tmp_path):
    original = {"session_id": "c8546e18-b921-47c3-a108-60f465d4208a", "client_id": "actor-a",
                "owner_id": "account-a", "messages": [{"role": "assistant", "content": "A"}]}
    session_store.save_transcript(original, tmp_path)
    session_store.save_transcript({**original, "owner_id": "account-b",
                                   "messages": [{"role": "assistant", "content": "B"}]}, tmp_path)
    retained = session_store.load_transcript("c8546e18-b921-47c3-a108-60f465d4208a", tmp_path)
    assert retained["owner_id"] == "account-a"
    assert retained["messages"][0]["content"] == "A"


def test_ownerless_image_is_not_restored_by_actor():
    import pytest

    session = {"session_id": "c8546e18-b921-47c3-a108-60f465d4208a", "client_id": "actor-a", "messages": []}
    with pytest.raises(ValueError, match="Missing image owner"):
        session_store.save_session_images(session, [])
    assert session_store.read_session_image(session, "a" * 32, "actor-a") is None
