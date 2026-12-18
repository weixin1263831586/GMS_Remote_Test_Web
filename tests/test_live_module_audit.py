"""Contract for the allowlisted on-host feature probes."""

import json
from pathlib import Path

from tools.scripts.testing.audit_live_modules import PROBES, verdict


def test_live_allowlist_uses_only_declared_static_get_routes():
    root = Path(__file__).resolve().parents[1]
    data = json.loads((root / "tests/contract/snapshots/routes.json").read_text())
    known = {x["path"] for x in data if "GET" in x.get("methods", [])}
    assert len(PROBES) == len({x[1] for x in PROBES})
    assert len({x[0] for x in PROBES}) >= 15
    assert all(p in known for _domain, p, _required in PROBES)
    assert all(p.startswith("/api/") and "{" not in p for _, p, _ in PROBES)


def test_live_verdicts_distinguish_unavailable_and_broken():
    assert verdict(200, True) == "PASS"
    assert verdict(500, False) == "FAIL"
    assert verdict(503, False) == "UNAVAILABLE"
    assert verdict(401, True) == "FAIL"
    assert verdict(None, True) == "FAIL"


def test_gms_source_audit_entrypoints_import_current_module_owners():
    from tools.scripts.testing import (
        audit_critical_fix_live,
        audit_unified_gms_scan,
        audit_update_center_live,
        audit_update_center_sources,
    )

    assert callable(audit_critical_fix_live.main)
    assert callable(audit_unified_gms_scan.main)
    assert callable(audit_update_center_live.main)
    assert callable(audit_update_center_sources.main)


def test_gms_source_audit_honors_configured_https_controller(monkeypatch, tmp_path):
    from unittest.mock import MagicMock

    from tools.scripts.testing import audit_critical_fix_live

    monkeypatch.setenv("GMS_SOAK_BASE_URL", "https://lab.example.invalid:8443/")
    monkeypatch.setenv("GMS_SOAK_SESSION_TOKEN", "fixture-cookie")
    session = MagicMock()
    session.get.return_value.status_code = 200
    session.get.return_value.json.return_value = {"authenticated": True}
    session_factory = MagicMock(return_value=session)
    monkeypatch.setattr(audit_critical_fix_live.requests, "Session", session_factory)

    assert audit_critical_fix_live.auth(tmp_path) == (session, "https://lab.example.invalid:8443")
    session.get.assert_called_once_with(
        "https://lab.example.invalid:8443/api/auth/status", timeout=20, allow_redirects=False
    )
    session.cookies.set.assert_called_once_with(
        "gms_session", "fixture-cookie", domain="lab.example.invalid", path="/", secure=True
    )

    session.get.return_value.json.return_value = {"authenticated": False}
    assert audit_critical_fix_live.auth(tmp_path) is None
    session.close.assert_called_once()

    monkeypatch.setenv("GMS_SOAK_BASE_URL", "http://lab.example.invalid")
    assert audit_critical_fix_live.auth(tmp_path) is None
    assert session_factory.call_count == 2


def test_live_audit_verifies_admin_session_before_probes(monkeypatch, tmp_path):
    from unittest.mock import MagicMock

    from tools.scripts.testing import audit_live_modules as live

    monkeypatch.setenv("GMS_SOAK_BASE_URL", "https://example.invalid")
    monkeypatch.setenv("GMS_SOAK_USERNAME", "admin")
    monkeypatch.setenv("GMS_SOAK_PASSWORD", "fixture-only")
    monkeypatch.delenv("GMS_SOAK_SESSION_TOKEN", raising=False)
    monkeypatch.setattr(live, "PROBES", [("system", "/api/system/health", True)])
    monkeypatch.setattr(live, "browser_loading_evidence", lambda *_: {"fixture": True})
    monkeypatch.setattr(live, "read_git_head", lambda _: "")
    session = MagicMock()
    login = session.post.return_value.__enter__.return_value
    login.status_code = 200
    auth = session.get.return_value.__enter__.return_value
    auth.status_code = 200
    auth.json.return_value = {
        "authenticated": True,
        "credential_mode": "session_cookie",
        "elevated": True,
    }
    session.get.return_value.status_code = 200
    monkeypatch.setattr(live.requests, "Session", lambda: session)

    output = tmp_path / "audit.json"
    assert live.audit(output=output, host_repo=tmp_path) == 0
    assert session.post.call_count == 1
    assert session.post.call_args.args == ("https://example.invalid/api/auth/login",)
    assert session.get.call_args_list[0].args == ("https://example.invalid/api/auth/status",)
    report = json.loads(output.read_text())
    assert report["authentication"] == "PASS"
    assert report["counts"]["PASS"] == 1


def test_live_audit_rejects_unverified_cookie_before_probes(monkeypatch, tmp_path):
    from unittest.mock import MagicMock

    from tools.scripts.testing import audit_live_modules as live

    monkeypatch.setenv("GMS_SOAK_BASE_URL", "https://example.invalid")
    monkeypatch.setenv("GMS_SOAK_SESSION_TOKEN", "fixture-cookie")
    monkeypatch.setattr(live, "read_git_head", lambda _: "")
    session = MagicMock()
    auth = session.get.return_value.__enter__.return_value
    auth.status_code = 200
    auth.json.return_value = {
        "authenticated": True,
        "credential_mode": "session_cookie",
        "elevated": False,
    }
    monkeypatch.setattr(live.requests, "Session", lambda: session)

    output = tmp_path / "audit.json"
    assert live.audit(output=output, host_repo=tmp_path) == 1
    session.post.assert_not_called()
    assert session.get.call_count == 1
    report = json.loads(output.read_text())
    assert report["authentication"] == "FAIL"
    assert report["probes"] == []
    assert "fixture-cookie" not in output.read_text()



def test_browser_loading_evidence_distinguishes_legacy_documents(monkeypatch, tmp_path):
    from unittest.mock import MagicMock

    from tools.scripts.testing import audit_live_modules as live

    monkeypatch.setattr(live, "browser_deployment_generation", lambda _: "expected")
    monkeypatch.setattr(live.subprocess, "run", MagicMock(side_effect=OSError))
    session = MagicMock()
    shell, ats, cluster = (MagicMock() for _ in range(3))
    for response in (shell, ats, cluster):
        response.status_code = 200
        response.headers = {"X-GMS-Browser-Generation": "old"}
        response.__enter__.return_value = response
    shell.text = '<span class="embedded-frame-loading-spinner"></span>'
    ats.text = '<span id="task-list-empty-message">正在加载自动化任务…</span>'
    cluster.text = ""
    session.get.side_effect = [shell, ats, cluster]
    result = live.browser_loading_evidence(session, "https://example.invalid", tmp_path)
    assert result["shell"]["legacy_spinner"] is True
    assert result["ats"]["legacy_ats_text"] is True
    assert result["ats"]["ats_shared_host"] is False
    assert result["ats"]["generation"] != result["expected_generation"]
    assert "正在加载自动化任务" not in json.dumps(result, ensure_ascii=False)
