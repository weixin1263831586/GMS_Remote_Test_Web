#!/usr/bin/env python3
"""Remove machine credentials and runtime identity from packaged JSON config."""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any


if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

# 敏感键清单与发布树校验/源码扫描共用，见 scripts/security/_sensitive_keys.py。
from scripts.security._sensitive_keys import SENSITIVE_KEYS, SENSITIVE_SUFFIXES


def _empty_like(value: Any) -> Any:
    if isinstance(value, dict):
        return {}
    if isinstance(value, list):
        return []
    return ""


def sanitize_value(value: Any, key: str = "") -> Any:
    normalized = key.strip().lower()
    if normalized in SENSITIVE_KEYS or normalized.endswith(SENSITIVE_SUFFIXES):
        return _empty_like(value)
    if isinstance(value, dict):
        return {item_key: sanitize_value(item, item_key) for item_key, item in value.items()}
    if isinstance(value, list):
        return [sanitize_value(item) for item in value]
    return value


def sanitize_product_config(config: dict[str, Any]) -> dict[str, Any]:
    result = sanitize_value(config)
    result.update(
        {
            "ubuntu_user": "",
            "ubuntu_host": "127.0.0.1",
            "local_server": "",
            "private_key_path": "",
            "client_hosts": {},
            "client_ssh_credentials": [],
            "device_groups": [],
            "product_branding": {
                "company_name": "Organization",
                "company_url": "",
                "company_icon": "🏢",
                "company_keywords": [],
                "tool_icon_overrides": {},
                "browser_icon_candidates": {},
            },
        }
    )
    for section_name in ("external_services", "opengrok", "redmine"):
        section = result.get(section_name)
        if isinstance(section, dict):
            result[section_name] = {
                section_key: _empty_like(section_value)
                for section_key, section_value in section.items()
            }
    redmine_auth = result.get("redmine_auth")
    if isinstance(redmine_auth, dict):
        redmine_auth.update({key: "" for key in redmine_auth})
    gerrit = result.get("gerrit_dashboard")
    if isinstance(gerrit, dict):
        for key in (
            "base_url",
            "rest_username",
            "ssh_host",
            "ssh_user",
            "ssh_identity_file",
            "default_owner",
        ):
            if key in gerrit:
                gerrit[key] = ""
        for key in (
            "department_defaults",
            "dashboard_profiles",
            "personal_profiles",
            "department_profiles",
        ):
            if key in gerrit:
                gerrit[key] = _empty_like(gerrit[key])
    ai_models = result.get("ai_models")
    if isinstance(ai_models, dict) and isinstance(ai_models.get("providers"), dict):
        for provider in ai_models["providers"].values():
            if isinstance(provider, dict):
                for key in ("base_url", "endpoint"):
                    if key in provider:
                        provider[key] = ""
    firmware_shares = result.get("firmware_shares")
    if isinstance(firmware_shares, dict):
        for key in ("default_host", "default_user", "default_path"):
            if key in firmware_shares:
                firmware_shares[key] = ""
        if "hosts" in firmware_shares:
            firmware_shares["hosts"] = {}
    sdk_sources = result.get("sdk_sources")
    if isinstance(sdk_sources, dict) and "providers" in sdk_sources:
        sdk_sources["providers"] = []
    smtp = result.get("smtp")
    if isinstance(smtp, dict):
        if "enabled" in smtp:
            smtp["enabled"] = False
        for key in (
            "smtp_host",
            "username",
            "from_addr",
            "sender_name",
            "password",
            "encrypted_password",
        ):
            if key in smtp:
                smtp[key] = ""
    ops_alerts = result.get("ops_alerts")
    if isinstance(ops_alerts, dict):
        if "enabled" in ops_alerts:
            ops_alerts["enabled"] = False
        for key in ("webhook_url", "email_to", "webhook_token_file"):
            if key in ops_alerts:
                ops_alerts[key] = ""
    for list_key in ("vpn_gateways", "vpn_target", "wifi_profiles"):
        if list_key in result:
            result[list_key] = []
    static_routes = result.get("static_routes")
    if isinstance(static_routes, dict):
        if "enabled" in static_routes:
            static_routes["enabled"] = False
        if "routes" in static_routes:
            static_routes["routes"] = []
    redmine_dashboard = result.get("redmine_dashboard")
    if isinstance(redmine_dashboard, dict):
        for key in ("dashboard_profiles", "project_profiles"):
            if key in redmine_dashboard:
                redmine_dashboard[key] = []
        legacy_email = redmine_dashboard.get("email")
        if isinstance(legacy_email, dict):
            for key in (
                "smtp_host",
                "from_addr",
                "username",
                "password",
                "encrypted_password",
            ):
                if key in legacy_email:
                    legacy_email[key] = ""
    wifi = result.get("wifi")
    if isinstance(wifi, dict):
        for key in ("ssid", "password"):
            if key in wifi:
                wifi[key] = ""
    return result


def sanitize_runtime_config(config: dict[str, Any]) -> dict[str, Any]:
    """Remove deployment-specific origins, hosts, and credentials from runtime env JSON."""
    result = sanitize_value(config)
    for key in (
        "GMS_ALLOWED_ORIGINS",
        "TRUSTED_HOSTS",
        "GMS_FORWARDED_ALLOW_IPS",
        "GMS_AUTOMATION_OWNER_ID",
        "GMS_HOST_TOOLS_JDK_URL",
        "GMS_HOST_TOOLS_PLATFORM_URL",
        "GMS_HOST_TOOLS_CA_CERT",
    ):
        if key in result:
            result[key] = ""
    return result


def sanitize_cluster_config(config: dict[str, Any]) -> dict[str, Any]:
    """Keep capacity defaults while removing the source deployment identity."""
    result = sanitize_value(config)
    result.update(
        {
            "enabled": False,
            "controller_url": "",
            "local_worker_id": "ats-worker-controller",
            "remote_dispatch_enabled": False,
            "global_device_pool_enabled": False,
            "lease_enforcement_enabled": False,
        }
    )
    return result


def sanitize_named_config(path: Path, raw: Any) -> Any:
    if path.name == "config.json" and path.parent.name in {"configs", "local"}:
        return sanitize_product_config(raw if isinstance(raw, dict) else {})
    if path.name == "automation_profiles.json":
        return {"profiles": []}
    if path.name == "build_servers.json":
        return {"servers": [], "templates": []}
    if path.name == "cluster.json":
        return sanitize_cluster_config(raw if isinstance(raw, dict) else {})
    if path.name == "runtime.json":
        return sanitize_runtime_config(raw if isinstance(raw, dict) else {})
    return sanitize_value(raw)


def _example_for(path: Path) -> Path | None:
    """Find the grouped configuration template."""
    examples = {
        "config.json": "config.example.json",
        "runtime.json": "runtime.example.json",
        "automation_profiles.json": "automation_profiles.example.json",
        "build_servers.json": "build_servers.example.json",
        "cluster.json": "cluster.example.json",
    }
    example = examples.get(path.name)
    if not example:
        return None
    root = path.parent.parent if path.parent.name == "local" else path.parent
    return root / "examples" / example


def sanitize_file(path: Path) -> None:
    if not path.is_file():
        # 真实 config.json 等已不入库；打包全新 checkout 时从 example 起步，
        # 让发布包仍带完整脱敏默认值。
        example = _example_for(path)
        if example and example.is_file():
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(example, path)
            sanitize_file(path)
            return
        raise SystemExit(f"required config is missing: {path}")
    raw = json.loads(path.read_text(encoding="utf-8") or "{}")
    sanitized = sanitize_named_config(path, raw)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(
        json.dumps(sanitized, ensure_ascii=False, indent=4) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("usage: sanitize_release_config.py <config.json> [...]", file=sys.stderr)
        return 2
    for value in argv[1:]:
        path = Path(value)
        if path.is_file() or _example_for(path) is not None:
            sanitize_file(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
