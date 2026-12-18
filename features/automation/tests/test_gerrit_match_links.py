import asyncio

import pytest

from features.automation.build_inputs import gerrit_change_link, resolve_gerrit_match_links
from features.gerrit import GerritSourceError


BASE = "https://gerrit.example"
LINK = BASE + "/c/rk/rkbin/+/337413"


def test_link_defaults_to_current_patchset_and_accepts_explicit_patchset():
    assert gerrit_change_link(LINK, BASE) == {
        "project": "rk/rkbin", "change_id": "337413", "patchset": "",
    }
    assert gerrit_change_link(LINK + "/7", BASE)["patchset"] == "7"
    assert gerrit_change_link(BASE + "/gerrit/c/rk%2Frkbin/+/337413", BASE + "/gerrit")["project"] == "rk/rkbin"


@pytest.mark.parametrize("url", [
    "https://other.example/c/rk/rkbin/+/337413",
    "https://gerrit.example:8443/c/rk/rkbin/+/337413",
    "https://user@gerrit.example/c/rk/rkbin/+/337413",
    "http://gerrit.example/c/rk/rkbin/+/337413",
    BASE + "/c/rk/../rkbin/+/337413",
    BASE + "/c/rk/%2e%2e/rkbin/+/337413",
    BASE + "/c/rk/rkbin/+/337413?redirect=other",
    BASE + "/c/rk/rkbin/+/0",
])
def test_untrusted_or_invalid_link_is_rejected(url):
    with pytest.raises(ValueError):
        gerrit_change_link(url, BASE)


def test_batch_resolves_order_and_rejects_duplicates_before_network(monkeypatch):
    from features import gerrit

    class Config:
        def get_gerrit_dashboard_config(self):
            return {"base_url": BASE}

    monkeypatch.setattr(gerrit.gerrit_config_manager, "for_owner", lambda owner: Config())
    calls = []

    async def resolve(config, *, change_id, patchset):
        assert config["base_url"] == BASE
        calls.append((change_id, patchset))
        return {"change_id": change_id, "patchset": patchset or "3",
                "project": "rk/rkbin", "branch": "master"}

    monkeypatch.setattr(gerrit, "resolve_patchset_source", resolve)
    links = [LINK, BASE + "/c/rk/rkbin/+/337414/2"]
    results = asyncio.run(resolve_gerrit_match_links("owner", links))
    assert calls == [("337413", ""), ("337414", "2")]
    assert [item["patchset"] for item in results] == ["3", "2"]
    calls.clear()
    with pytest.raises(ValueError):
        asyncio.run(resolve_gerrit_match_links("owner", [LINK, LINK + "/4"]))
    assert calls == []
    with pytest.raises(ValueError):
        asyncio.run(resolve_gerrit_match_links("owner", [LINK, "https://other.example/c/rk/rkbin/+/337414"]))
    assert calls == []
    with pytest.raises(GerritSourceError):
        asyncio.run(resolve_gerrit_match_links("owner", [BASE + "/c/rk/wrong/+/337413"]))
