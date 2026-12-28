"""Unit and API tests for multi-Wi-Fi profile configuration and connection history."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from features.users.config_api import router as config_router
from foundation.config import ConfigManager
from foundation.config.runtime_store import CREDENTIAL_KEYS, _extract_secrets
from foundation.security.secrets import encrypt_secret


def _make_manager(tmp_path: Path, static_config: dict) -> ConfigManager:
    (tmp_path / "foundation").mkdir(parents=True, exist_ok=True)
    local_dir = tmp_path / "configs" / "local"
    local_dir.mkdir(parents=True, exist_ok=True)
    (local_dir / "config.json").write_text(json.dumps(static_config), encoding="utf-8")
    return ConfigManager(base_dir=str(tmp_path / "foundation"))


def test_wifi_profiles_key_is_partitioned_into_credentials():
    assert "wifi_profiles" in CREDENTIAL_KEYS
    public, private = _extract_secrets({
        "local_server": "op@192.0.2.20",
        "wifi_profiles": [{"ssid": "Lab-5G", "encrypted_password": "enc:secret"}],
    })
    assert "wifi_profiles" not in public
    assert private["wifi_profiles"][0]["ssid"] == "Lab-5G"


def test_single_wifi_backward_compatibility_and_env_override(tmp_path: Path):
    manager = _make_manager(tmp_path, {
        "wifi": {"ssid": "AndroidWifi", "password": "plain-password"},
    })
    assert manager.get_wifi_defaults() == {"ssid": "AndroidWifi", "password": "plain-password"}
    assert manager.get_wifi_defaults(strict_ssid="AndroidWifi") == {
        "ssid": "AndroidWifi",
        "password": "plain-password",
    }
    with patch("foundation.config.env_get", side_effect=lambda key, default="": "env-secret" if key == "GMS_WIFI_PASSWORD" else default):
        assert manager.get_wifi_defaults() == {"ssid": "AndroidWifi", "password": "env-secret"}
        assert manager.get_wifi_defaults(strict_ssid="AndroidWifi") == {
            "ssid": "AndroidWifi",
            "password": "env-secret",
        }
    with pytest.raises(ValueError, match="does not match"):
        manager.get_wifi_defaults(strict_ssid="UnknownWifi")


def test_static_and_runtime_wifi_profiles_merge_encrypt_and_order(tmp_path: Path):
    manager = _make_manager(tmp_path, {
        "wifi": {"ssid": "DefaultNet", "password": "default-pass"},
        "wifi_profiles": [
            {"ssid": "Lab-2.4G", "password": "lab-24-pass"},
            {"ssid": "Lab-5G", "encrypted_password": encrypt_secret("lab-5g-pass")},
        ],
    })

    # Initially, default comes first among unused profiles.
    initial = manager.list_wifi_profiles()
    assert [item["ssid"] for item in initial] == ["DefaultNet", "Lab-2.4G", "Lab-5G"]
    assert all("password" not in item and "encrypted_password" not in item for item in initial)
    assert all(item["has_password"] is True for item in initial)
    assert initial[0]["is_default"] is True

    # Upsert a brand-new historical Wi-Fi profile: stored encrypted at rest, never plaintext.
    saved = manager.upsert_wifi_profile("Office-Guest", "guest-secret-123", mark_used=True, source="history")
    assert saved["ssid"] == "Office-Guest"
    assert saved["has_password"] is True
    assert saved["removable"] is True
    assert saved["last_used_at"]

    credentials_file = tmp_path / "configs" / "secrets" / "runtime_credentials.json"
    assert credentials_file.is_file()
    raw_runtime = credentials_file.read_text(encoding="utf-8")
    assert "guest-secret-123" not in raw_runtime
    assert "encrypted_password" in raw_runtime

    # Recently used profile bubbles to the top of the dropdown list.
    profiles = manager.list_wifi_profiles()
    assert profiles[0]["ssid"] == "Office-Guest"
    assert {item["ssid"] for item in profiles} == {"Office-Guest", "DefaultNet", "Lab-2.4G", "Lab-5G"}

    # strict_ssid & resolve_wifi_credentials work across static + runtime profiles.
    assert manager.get_wifi_defaults(strict_ssid="Lab-5G") == {
        "ssid": "Lab-5G",
        "password": "lab-5g-pass",
    }
    assert manager.get_wifi_defaults(strict_ssid="Office-Guest") == {
        "ssid": "Office-Guest",
        "password": "guest-secret-123",
    }
    assert manager.resolve_wifi_credentials(ssid="Office-Guest", password="") == {
        "ssid": "Office-Guest",
        "password": "guest-secret-123",
    }
    assert manager.resolve_wifi_credentials(ssid="Office-Guest", password="override-pw") == {
        "ssid": "Office-Guest",
        "password": "override-pw",
    }

    # Re-connecting with omitted password preserves stored encrypted password and updates last_used_at.
    manager.upsert_wifi_profile("Office-Guest", password=None, mark_used=True, source="history")
    assert manager.resolve_wifi_credentials(ssid="Office-Guest", password="") == {
        "ssid": "Office-Guest",
        "password": "guest-secret-123",
    }

    # Deleting runtime history removes Office-Guest, while static profiles remain intact.
    assert manager.delete_wifi_profile("Office-Guest") is True
    assert manager.delete_wifi_profile("Office-Guest") is False
    remaining = [item["ssid"] for item in manager.list_wifi_profiles()]
    assert "Office-Guest" not in remaining
    assert remaining == ["DefaultNet", "Lab-2.4G", "Lab-5G"]


def test_wifi_profiles_api_crud_and_sanitization(tmp_path: Path):
    manager = _make_manager(tmp_path, {
        "wifi": {"ssid": "Corp-WiFi", "password": "corp-secret"},
        "wifi_profiles": [{"ssid": "Lab-WiFi", "password": "lab-secret"}],
    })
    app = FastAPI()
    app.include_router(config_router)
    client = TestClient(app)

    with (
        patch("features.users.config_api.config_manager", manager),
        patch("features.users.config_api.require_authenticated_user_when_auth_required", return_value=None),
        patch("features.users.config_api.runtime.get_or_create_user_state", return_value={}),
        patch("features.users.config_api.get_effective_local_server", return_value="op@192.0.2.20"),
    ):
        resp = client.get("/api/config/wifi-profiles")
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["default_ssid"] == "Corp-WiFi"
        assert [item["ssid"] for item in body["wifi_profiles"]] == ["Corp-WiFi", "Lab-WiFi"]
        assert "corp-secret" not in resp.text
        assert "lab-secret" not in resp.text

        # Opt-in include_password=true returns saved passwords with Cache-Control: no-store
        # for human sessions (used by the Connect Wi-Fi modal to prefill the masked field).
        pwd_resp = client.get("/api/config/wifi-profiles", params={"include_password": "true"})
        assert pwd_resp.status_code == 200
        assert pwd_resp.headers.get("cache-control") == "no-store"
        pwd_map = {item["ssid"]: item.get("password") for item in pwd_resp.json()["wifi_profiles"]}
        assert pwd_map["Corp-WiFi"] == "corp-secret"
        assert pwd_map["Lab-WiFi"] == "lab-secret"

        # Save a new profile via POST.
        post_resp = client.post(
            "/api/config/wifi-profiles",
            json={"ssid": "QA-Hotspot/5G", "password": "qa-password"},
        )
        assert post_resp.status_code == 200
        post_body = post_resp.json()
        assert post_body["profile"]["ssid"] == "QA-Hotspot/5G"
        assert post_body["profile"]["has_password"] is True
        assert "qa-password" not in post_resp.text

        # GET /api/config/client includes sanitized wifi_profiles.
        client_resp = client.get("/api/config/client")
        assert client_resp.status_code == 200
        client_body = client_resp.json()
        assert "wifi_profiles" in client_body
        assert any(item["ssid"] == "QA-Hotspot/5G" for item in client_body["wifi_profiles"])
        assert "qa-password" not in client_resp.text

        # DELETE via query parameter safely handles SSIDs containing '/'.
        del_resp = client.delete("/api/config/wifi-profiles", params={"ssid": "QA-Hotspot/5G"})
        assert del_resp.status_code == 200
        assert all(item["ssid"] != "QA-Hotspot/5G" for item in del_resp.json()["wifi_profiles"])


def test_wifi_profiles_include_password_rejects_agent_principal(tmp_path: Path, monkeypatch):
    from features.auth import CurrentUser

    monkeypatch.setenv("GMS_AUTH_REQUIRED", "true")
    manager = _make_manager(tmp_path, {
        "wifi": {"ssid": "Corp-WiFi", "password": "corp-secret"},
    })
    app = FastAPI()

    @app.middleware("http")
    async def attach_agent(request, call_next):
        request.state.current_user = CurrentUser(id="agent-1", username="bot", role="agent")
        request.state.auth_method = "agent_token"
        return await call_next(request)

    app.include_router(config_router)
    with patch("features.users.config_api.config_manager", manager), TestClient(app) as client:
        sanitized = client.get("/api/config/wifi-profiles")
        assert sanitized.status_code == 200
        assert "corp-secret" not in sanitized.text

        denied = client.get("/api/config/wifi-profiles", params={"include_password": "true"})
        assert denied.status_code == 403
        assert "corp-secret" not in denied.text


def test_wifi_modal_and_ats_ui_combobox_contracts():
    wifi_html = Path("web/shell/dialogs/wifi.html").read_text(encoding="utf-8")
    assert 'id="wifi-ssid-combobox"' in wifi_html
    assert 'role="combobox"' in wifi_html
    assert 'id="wifi-ssid-toggle"' in wifi_html
    assert 'id="wifi-ssid-listbox"' in wifi_html
    assert 'id="wifi-profile-hint"' in wifi_html

    devices_js = Path("web/static/js/pages/test-suite-browser-devices.js").read_text(encoding="utf-8")
    assert "/api/config/wifi-profiles?include_password=1" in devices_js
    assert "loadWifiProfiles({includePassword: true})" in devices_js
    assert "已自动填充已存密码，可直接连接或修改更新。" in devices_js

    ats_html = Path("features/automation/ui/page.html").read_text(encoding="utf-8")
    assert 'list="automation-wifi-ssid-options"' in ats_html
    assert '<datalist id="automation-wifi-ssid-options"></datalist>' in ats_html
