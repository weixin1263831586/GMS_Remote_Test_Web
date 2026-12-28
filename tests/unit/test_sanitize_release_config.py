"""Unit tests for release-time config sanitization."""

from __future__ import annotations

import json
from pathlib import Path

from scripts.security.sanitize_release_config import (
    sanitize_file,
    sanitize_product_config,
    sanitize_runtime_config,
)


def test_sanitize_product_config_scrubs_infrastructure_and_identity_sections():
    raw = {
        "ubuntu_user": "alice",
        "ubuntu_host": "10.10.10.10",
        "ubuntu_pswd": "secret-pass",
        "local_server": "alice@10.10.10.20",
        "firmware_shares": {
            "default_host": "10.10.10.20",
            "default_user": "alice",
            "default_path": "/srv/firmware",
            "hosts": {"10.10.10.20": {"password_env": "FIRMWARE_SHARE_PASSWORD"}},
        },
        "sdk_sources": {
            "providers": [
                {
                    "source_id": "internal-aosp",
                    "provider": "ssh_git",
                    "ssh_host": "git.corp.local",
                    "ssh_username": "alice",
                    "repo_root": "/srv/aosp",
                }
            ]
        },
        "smtp": {
            "enabled": True,
            "smtp_host": "smtp.corp.local",
            "smtp_port": 465,
            "use_ssl": True,
            "use_tls": False,
            "username": "bot@corp.local",
            "encrypted_password": "enc:v1:abc",
            "from_addr": "bot@corp.local",
            "sender_name": "GMS Bot",
        },
        "ops_alerts": {
            "enabled": True,
            "webhook_url": "https://hooks.corp.local/secret",
            "webhook_format": "generic",
            "webhook_token_file": "configs/secrets/ops_webhook_token",
            "email_to": "ops@corp.local",
            "suppress_minutes": 60,
        },
        "vpn_gateways": ["10.10.0.1"],
        "vpn_target": ["internal.corp.local"],
        "static_routes": {
            "enabled": True,
            "routes": [{"destination": "10.20.0.0/16", "gateway": "10.10.0.1"}],
        },
        "redmine_dashboard": {
            "dashboard_profiles": [{"id": "team", "user_ids": [1, 2], "email_to": "team@corp.local"}],
            "project_profiles": [{"id": "p1", "name": "SecretProject"}],
            "email": {
                "smtp_host": "mail.corp.local",
                "smtp_port": 465,
                "from_addr": "legacy@corp.local",
                "username": "legacy",
                "password": "plain-password",
                "encrypted_password": "enc:v1:legacy",
                "use_tls": True,
            },
        },
        "wifi": {"ssid": "CorpWiFi", "password": "wifi-password"},
        "wifi_profiles": [{"ssid": "CorpWiFi-5G", "password": "wifi-5g-password"}],
    }

    sanitized = sanitize_product_config(raw)

    assert sanitized["ubuntu_user"] == ""
    assert sanitized["ubuntu_host"] == "127.0.0.1"
    assert sanitized["ubuntu_pswd"] == ""
    assert sanitized["firmware_shares"] == {
        "default_host": "",
        "default_user": "",
        "default_path": "",
        "hosts": {},
    }
    assert sanitized["sdk_sources"] == {"providers": []}
    assert sanitized["smtp"] == {
        "enabled": False,
        "smtp_host": "",
        "smtp_port": 465,
        "use_ssl": True,
        "use_tls": False,
        "username": "",
        "encrypted_password": "",
        "from_addr": "",
        "sender_name": "",
    }
    assert sanitized["ops_alerts"] == {
        "enabled": False,
        "webhook_url": "",
        "webhook_format": "generic",
        "webhook_token_file": "",
        "email_to": "",
        "suppress_minutes": 60,
    }
    assert sanitized["vpn_gateways"] == []
    assert sanitized["vpn_target"] == []
    assert sanitized["static_routes"] == {"enabled": False, "routes": []}
    assert sanitized["redmine_dashboard"]["dashboard_profiles"] == []
    assert sanitized["redmine_dashboard"]["project_profiles"] == []
    assert sanitized["redmine_dashboard"]["email"] == {
        "smtp_host": "",
        "smtp_port": 465,
        "from_addr": "",
        "username": "",
        "password": "",
        "encrypted_password": "",
        "use_tls": True,
    }
    assert sanitized["wifi"] == {"ssid": "", "password": ""}
    assert sanitized["wifi_profiles"] == []


def test_sanitize_runtime_config_clears_origins_hosts_and_secrets():
    raw = {
        "GMS_ENV": "production",
        "GMS_ALLOWED_ORIGINS": "https://gms.corp.local",
        "TRUSTED_HOSTS": "gms.corp.local",
        "GMS_FORWARDED_ALLOW_IPS": "10.0.0.5",
        "GMS_AUTOMATION_OWNER_ID": "user-42",
        "GMS_HOST_TOOLS_JDK_URL": "https://mirror.corp.local/jdk.tar.gz",
        "GMS_UBUNTU_PASSWORD": "real-password",
        "GMS_LOCAL_AI_API_KEY": "real-key",
        "GMS_METRICS_TOKEN": "real-token",
    }

    sanitized = sanitize_runtime_config(raw)

    assert sanitized["GMS_ENV"] == "production"
    for key in (
        "GMS_ALLOWED_ORIGINS",
        "TRUSTED_HOSTS",
        "GMS_FORWARDED_ALLOW_IPS",
        "GMS_AUTOMATION_OWNER_ID",
        "GMS_HOST_TOOLS_JDK_URL",
        "GMS_UBUNTU_PASSWORD",
        "GMS_LOCAL_AI_API_KEY",
        "GMS_METRICS_TOKEN",
    ):
        assert sanitized[key] == ""


def test_sanitize_file_materializes_runtime_from_example(tmp_path: Path):
    examples = tmp_path / "configs" / "examples"
    examples.mkdir(parents=True)
    (examples / "runtime.example.json").write_text(
        json.dumps(
            {
                "GMS_ENV": "production",
                "GMS_ALLOWED_ORIGINS": "https://gms.corp.local",
                "GMS_BOOTSTRAP_TOKEN": "secret-token",
            }
        ),
        encoding="utf-8",
    )

    target = tmp_path / "configs" / "local" / "runtime.json"
    sanitize_file(target)

    payload = json.loads(target.read_text(encoding="utf-8"))
    assert payload["GMS_ENV"] == "production"
    assert payload["GMS_ALLOWED_ORIGINS"] == ""
    assert payload["GMS_BOOTSTRAP_TOKEN"] == ""
