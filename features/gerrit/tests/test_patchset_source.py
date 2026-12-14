"""Gerrit patch set source resolution and review binding.

A review — especially a Verified vote — is only trustworthy if it lands on a
revision the Controller can identify by immutable commit. These tests drive the
real resolver against stubbed transports: REST answering, REST failing over to
SSH, an ambiguous SSH answer, and the review path refusing to vote when the
patch set cannot be resolved.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from features.gerrit import service
from features.gerrit.service import (
    GerritSourceError,
    compare_patchset_source,
    patchset_source_payload,
    post_gerrit_review,
    resolve_patchset_source,
)


SHA_1 = "1" * 40
SHA_2 = "2" * 40
CFG = {
    "base_url": "https://gerrit.example",
    "rest_username": "bot",
    "rest_password": "secret",
    "ssh_host": "gerrit.example",
    "ssh_user": "bot",
}


def _change(**overrides):
    change = {
        "_number": 4242,
        "change_id": "Iabc",
        "project": "rk/android",
        "branch": "master",
        "status": "NEW",
        "current_revision": SHA_2,
        "revisions": {
            SHA_1: {"_number": 1},
            SHA_2: {"_number": 2},
        },
    }
    change.update(overrides)
    return change


def test_payload_pins_an_explicit_patchset():
    payload = patchset_source_payload(_change(), patchset="1", source="rest")
    assert payload["evidence_kind"] == "gerrit_patchset"
    assert payload["patchset"] == "1"
    assert payload["commit"] == SHA_1
    assert payload["patchset_explicit"] is True
    assert payload["commit_is_current"] is False
    assert payload["reproducible"] is True


def test_payload_without_a_patchset_uses_the_current_one():
    payload = patchset_source_payload(_change(), source="rest")
    assert payload["patchset"] == "2"
    assert payload["commit"] == SHA_2
    assert payload["patchset_explicit"] is False
    assert payload["commit_is_current"] is True


def test_payload_rejects_a_change_without_identity():
    for broken in (
        _change(project=""),
        _change(_number=""),
        _change(branch=""),
    ):
        with pytest.raises(GerritSourceError) as ctx:
            patchset_source_payload(broken)
        assert ctx.value.status_code == 502


def test_payload_rejects_an_unknown_patchset():
    with pytest.raises(GerritSourceError) as ctx:
        patchset_source_payload(_change(), patchset="9")
    assert ctx.value.status_code == 422


def test_payload_rejects_a_short_or_missing_commit():
    change = _change(current_revision="")
    change["revisions"] = {SHA_1: {"_number": 1}}
    # Patch set 2 is no longer present and nothing claims to be current.
    with pytest.raises(GerritSourceError) as ctx:
        patchset_source_payload(change, patchset="2")
    assert ctx.value.status_code == 422


def test_compare_confirms_a_matching_commit_and_rejects_a_foreign_one():
    payload = patchset_source_payload(_change(), patchset="2")
    assert compare_patchset_source(payload, commit=SHA_2)["verified"] is True
    with pytest.raises(GerritSourceError) as ctx:
        compare_patchset_source(payload, commit=SHA_1)
    assert ctx.value.status_code == 409
    with pytest.raises(GerritSourceError) as ctx:
        compare_patchset_source(payload, change_id="999")
    assert ctx.value.status_code == 409
    # No claim is not a confirmation, and it is not silently a conflict either.
    unclaimed = compare_patchset_source(payload)
    assert unclaimed["verified"] is False
    assert unclaimed["missing"] == ["claimed commit"]


def test_resolver_uses_rest_when_credentials_are_configured(monkeypatch):
    async def rest(_cfg, _change_id):
        return _change()

    async def ssh(_cfg, _change_id):  # pragma: no cover - must not be reached
        raise AssertionError("SSH fallback must not run when REST answers")

    monkeypatch.setattr(service, "_fetch_change_detail_rest", rest)
    monkeypatch.setattr(service, "_fetch_change_detail_ssh", ssh)
    payload = asyncio.run(resolve_patchset_source(CFG, change_id="4242", patchset="1"))
    assert payload["source"] == "rest"
    assert payload["commit"] == SHA_1


def test_resolver_falls_back_to_ssh_when_rest_fails(monkeypatch):
    async def rest(_cfg, _change_id):
        raise GerritSourceError("REST 500", status_code=502)

    async def ssh(_cfg, _change_id):
        return _change()

    monkeypatch.setattr(service, "_fetch_change_detail_rest", rest)
    monkeypatch.setattr(service, "_fetch_change_detail_ssh", ssh)
    payload = asyncio.run(resolve_patchset_source(CFG, change_id="4242", patchset="2"))
    assert payload["source"] == "ssh"
    assert payload["commit"] == SHA_2


def test_resolver_fails_closed_when_no_transport_answers(monkeypatch):
    async def rest(_cfg, _change_id):
        raise GerritSourceError("REST 401", status_code=502)

    async def ssh(_cfg, _change_id):
        raise GerritSourceError("ssh refused", status_code=502)

    monkeypatch.setattr(service, "_fetch_change_detail_rest", rest)
    monkeypatch.setattr(service, "_fetch_change_detail_ssh", ssh)
    with pytest.raises(GerritSourceError) as ctx:
        asyncio.run(resolve_patchset_source(CFG, change_id="4242"))
    assert ctx.value.status_code == 502
    assert "REST 401" in str(ctx.value)
    assert "ssh refused" in str(ctx.value)


def test_resolver_requires_a_change_id():
    with pytest.raises(GerritSourceError) as ctx:
        asyncio.run(resolve_patchset_source(CFG, change_id="  "))
    assert ctx.value.status_code == 422


def test_ssh_detail_rejects_an_ambiguous_answer(monkeypatch):
    class Process:
        returncode = 0

        async def communicate(self):
            rows = [json.dumps(_change()), json.dumps(_change(_number=4343))]
            return ("\n".join(rows) + "\n").encode(), b""

    async def spawn(*_cmd, **_kwargs):
        return Process()

    monkeypatch.setattr(service, "_gerrit_ssh_prefix", lambda _cfg: ["ssh", "gerrit.example"])
    monkeypatch.setattr(service.asyncio, "create_subprocess_exec", spawn)

    with pytest.raises(GerritSourceError) as ctx:
        asyncio.run(service._fetch_change_detail_ssh(CFG, "4242"))
    assert ctx.value.status_code == 409


def test_ssh_detail_requires_a_full_commit(monkeypatch):
    class Process:
        returncode = 0

        async def communicate(self):
            change = _change(revisions={"abc1234": {"_number": 1}}, current_revision="")
            return (json.dumps(change) + "\n").encode(), b""

    async def spawn(*_cmd, **_kwargs):
        return Process()

    monkeypatch.setattr(service, "_gerrit_ssh_prefix", lambda _cfg: ["ssh", "gerrit.example"])
    monkeypatch.setattr(service.asyncio, "create_subprocess_exec", spawn)

    # The transport returns what Gerrit said; only the resolver decides whether
    # that answer can be an immutable source identity.
    answer = asyncio.run(service._fetch_change_detail_ssh(CFG, "4242"))
    with pytest.raises(GerritSourceError):
        patchset_source_payload(answer, patchset="1")


def test_review_refuses_to_vote_when_the_patchset_is_unresolvable(monkeypatch):
    async def unresolvable(_cfg, **_kwargs):
        raise GerritSourceError("patch set 9 not found", status_code=422)

    sent: list[dict] = []

    async def rest_review(*_args, **_kwargs):
        sent.append({"transport": "rest"})
        return {"sent": True}

    monkeypatch.setattr(service, "resolve_patchset_source", unresolvable)
    monkeypatch.setattr(service, "_post_gerrit_review_rest", rest_review)

    result = asyncio.run(
        post_gerrit_review(CFG, change_id="4242", patchset="9", message="ci", verified=1)
    )

    assert result["sent"] is False
    assert "不可信" in result["error"]
    assert sent == []


def test_review_publishes_the_resolved_patchset(monkeypatch):
    resolved: list[dict] = []

    async def resolves(_cfg, **_kwargs):
        return patchset_source_payload(_change(), patchset="1", source="rest")

    async def rest_review(_cfg, **kwargs):
        resolved.append(dict(kwargs))
        return {"sent": True, "source": "rest"}

    monkeypatch.setattr(service, "resolve_patchset_source", resolves)
    monkeypatch.setattr(service, "_post_gerrit_review_rest", rest_review)

    result = asyncio.run(
        post_gerrit_review(CFG, change_id="4242", patchset="1", message="ci", verified=1)
    )

    assert result["sent"] is True
    assert result["patchset_commit"] == SHA_1
    assert resolved[0]["revision"] == "1"


def test_review_without_a_patchset_keeps_the_moving_target_semantics(monkeypatch):
    async def resolves(_cfg, **_kwargs):  # pragma: no cover - must not be reached
        raise AssertionError("no patch set was claimed, so nothing is resolved")

    published: list[dict] = []

    async def rest_review(_cfg, **kwargs):
        published.append(dict(kwargs))
        return {"sent": True}

    monkeypatch.setattr(service, "resolve_patchset_source", resolves)
    monkeypatch.setattr(service, "_post_gerrit_review_rest", rest_review)

    result = asyncio.run(post_gerrit_review(CFG, change_id="4242", message="ci"))
    assert result["sent"] is True
    assert "patchset_commit" not in result
    assert published[0]["revision"] == "current"
