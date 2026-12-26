"""Tests for multi-agent MCP config rendering, in-process catalog loading, and Build/Knowledge SDK APIs."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest


_BASE = Path(__file__).resolve().parents[1]
RUNTIME = _BASE / (
    "runtime"
    if (_BASE / "runtime" / "agent_mcp_config.py").is_file()
    else "scripts"
)
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

import agent_mcp_config  # noqa: E402
import mcp_server  # noqa: E402
from gms_agent.api import BuildApi, KnowledgeApi  # noqa: E402
from gms_agent.client import GmsAgentSdk  # noqa: E402


def _url(host: str = "controller:5001") -> str:
    return f"https://{host}"


@pytest.mark.parametrize(
    "client",
    ["codex", "kimi", "kkagent", "claude", "gemini", "agy", "grok", "deepseek", "generic"],
)
def test_render_client_config_http_and_stdio_all_agents(client):
    http_cfg = agent_mcp_config.render_client_config(
        client,
        _url(),
        transport="http",
        toolsets="build,debug",
        readonly=True,
    )
    assert http_cfg["client"] == client
    assert http_cfg["transport"] == "streamable-http"
    assert http_cfg["endpoint"].endswith("/mcp/x/build,debug/readonly")

    stdio_cfg = agent_mcp_config.render_client_config(
        client,
        _url(),
        transport="stdio",
        mcp_server_path="/opt/gms/mcp_launcher.py",
        profile="work",
        token_file="/tmp/tok",
    )
    assert stdio_cfg["client"] == client
    assert stdio_cfg["transport"] == "stdio"


def test_reconcile_claude_gemini_agy_preserves_other_servers(tmp_path):
    cfg = tmp_path / "settings.json"
    cfg.write_text(
        json.dumps({"mcpServers": {"other": {"command": "echo"}}}),
        encoding="utf-8",
    )
    action = agent_mcp_config.reconcile_gemini(
        cfg,
        "/opt/gms/mcp_launcher.py",
        _url(),
        "gemini-prod",
        "/tmp/tok",
    )
    assert action.startswith("registered:")
    parsed = json.loads(cfg.read_text(encoding="utf-8"))
    assert "other" in parsed["mcpServers"]
    assert parsed["mcpServers"]["gms-remote-test"]["env"]["GMS_AGENT_AUTH_MODE"] == "service-token"
    assert parsed["mcpServers"]["gms-remote-test"]["env"]["GMS_AGENT_CLIENT"] == "gemini"


def test_load_catalog_reads_command_registry_in_process_without_bash(monkeypatch):
    mcp_server._CATALOG_CACHE["commands"] = None
    mcp_server._CATALOG_CACHE["loaded_at"] = 0.0
    mcp_server._CATALOG_CACHE["registry_stamp"] = None

    def _forbid_run_cli(*args, **kwargs):
        raise AssertionError("run_cli must not be spawned when command-registry.json is present")

    monkeypatch.setattr(mcp_server, "run_cli", _forbid_run_cli)
    catalog = mcp_server._load_catalog(force=True)
    assert isinstance(catalog, dict)
    assert "gms-rt-devices-list" in catalog


def test_sdk_build_and_knowledge_apis():
    mock_client = MagicMock()
    mock_client.request.return_value = {"data": {"items": []}}

    sdk = GmsAgentSdk(client=mock_client)
    assert isinstance(sdk.build, BuildApi)
    assert isinstance(sdk.knowledge, KnowledgeApi)

    sdk.build.servers()
    mock_client.request.assert_called_with("GET", "/build/servers")

    sdk.build.jobs(status="running", limit=20)
    mock_client.request.assert_called_with("GET", "/build/jobs", params={"limit": 20, "status": "running"})

    sdk.knowledge.android_internals_search("lmkd", android_api_level=35, cdd_only=False)
    mock_client.request.assert_called_with(
        "POST",
        "/knowledge/external/search",
        {"query": "lmkd", "limit": 5, "cdd_only": False, "android_api_level": 35},
    )


def test_render_client_config_rejects_unknown_toolset():
    with pytest.raises(ValueError, match="Unknown toolset"):
        agent_mcp_config.render_client_config(
            "claude",
            _url(),
            transport="http",
            toolsets="nonexistent_domain",
        )


def test_doctor_recognizes_streamable_http_registration_for_all_local_clients(tmp_path, monkeypatch):
    from gms_agent.installation_health import mcp_registration_status

    codex_dir = tmp_path / ".codex"
    codex_dir.mkdir()
    (codex_dir / "config.toml").write_text(
        '[mcp_servers.gms_remote_test]\nurl = "https://controller:5001/mcp/x/build"\n',
        encoding="utf-8",
    )
    codex_status = mcp_registration_status("codex", lambda _c: codex_dir / "skills")
    assert codex_status["registered"] is True
    assert codex_status["transport"] == "streamable-http"
    assert codex_status["launchable"] is True

    gemini_dir = tmp_path / ".gemini"
    gemini_dir.mkdir()
    (gemini_dir / "settings.json").write_text(
        json.dumps({"mcpServers": {"gms-remote-test": {"httpUrl": "https://controller:5001/mcp"}}}),
        encoding="utf-8",
    )
    gemini_status = mcp_registration_status("gemini", lambda _c: gemini_dir / "skills")
    assert gemini_status["registered"] is True
    assert gemini_status["transport"] == "streamable-http"
    assert gemini_status["launchable"] is True

    claude_cfg = tmp_path / ".claude.json"
    claude_cfg.write_text(
        json.dumps({"mcpServers": {"gms-remote-test": {"type": "http", "url": "https://controller:5001/mcp/readonly"}}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("CLAUDE_CONFIG_PATH", str(claude_cfg))
    claude_status = mcp_registration_status("claude", lambda _c: tmp_path / ".claude" / "skills")
    assert claude_status["registered"] is True
    assert claude_status["transport"] == "streamable-http"
    assert claude_status["launchable"] is True
