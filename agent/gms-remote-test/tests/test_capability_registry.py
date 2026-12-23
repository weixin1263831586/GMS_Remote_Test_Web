"""The capability registry is the single owner of typed MCP tool metadata.

``cli/command-registry.json`` binds each CLI command to its typed tools and
disclosure groups; ``cli/mcp-tool-schemas.json`` declares every tool's name,
description, input schema and handler identifier in listing order. These tests
pin the published contract that migration must preserve and the fail-closed
rules that keep both files describing the same capability set.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest


ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / ("runtime" if (ROOT / "runtime").is_dir() else "scripts")
REGISTRY = RUNTIME / "cli" / "command-registry.json"
SHARD = RUNTIME / "cli" / "mcp-tool-schemas.json"
sys.path.insert(0, str(RUNTIME))
import mcp_server as server  # noqa: E402
from gms_agent import cli_inventory  # noqa: E402


# tools/list order is part of the client contract.
LISTING_ORDER = [
    "gms_rt_context",
    "gms_rt_run",
    "gms_rt_commands",
    "gms_rt_describe",
    "gms_rt_devices",
    "gms_rt_device_console",
    "gms_rt_device_info",
    "gms_rt_device_wait",
    "gms_rt_cluster_workers",
    "gms_rt_cluster_devices",
    "gms_rt_auth_status",
    "gms_rt_auth_login",
    "gms_rt_auth_elevate",
    "gms_rt_agent_enroll",
    "gms_rt_approval_create",
    "gms_rt_burn_firmware",
    "gms_rt_burn_status",
    "gms_rt_test_start",
    "gms_rt_jobs_list",
    "gms_rt_jobs_status",
    "gms_rt_jobs_wait",
    "gms_rt_jobs_cancel",
    "gms_rt_jobs_events",
    "gms_rt_jobs_follow",
    "gms_rt_test_suites_list",
    "gms_rt_devices_ui_dump",
    "gms_rt_devices_snapshot",
    "gms_rt_shell",
    "gms_rt_logcat",
    "gms_rt_shell_exec",
    "gms_rt_reports_list",
    "gms_rt_apk_resolve",
    "gms_rt_apk_analyze",
    "gms_rt_apk_status",
    "gms_rt_apk_manifest",
    "gms_rt_apk_search",
    "gms_rt_apk_source",
    "gms_rt_redmine_issue_fetch",
    "gms_rt_redmine_issue",
    "gms_rt_redmine_references",
    "gms_rt_redmine_history_search",
    "gms_rt_redmine_triage",
    "gms_rt_redmine_journals",
    "gms_rt_redmine_attachments",
    "gms_rt_redmine_attachment_download",
    "gms_rt_redmine_artifact_failures",
    "gms_rt_redmine_artifact_search",
    "gms_rt_redmine_artifact_search_batch",
    "gms_rt_redmine_artifact_read",
    "gms_rt_devices_screencap",
    "gms_rt_redmine_image",
    "gms_rt_apk_analyze_attachment",
    "gms_rt_apk_source_search",
    "gms_rt_apk_source_read",
    "gms_rt_sdk_sources",
    "gms_rt_sdk_search",
    "gms_rt_sdk_read",
    "gms_rt_knowledge_search",
    "gms_rt_apk_deploy",
    "gms_rt_apk_deployment_status",
    "gms_rt_devices_db_query",
    "gms_rt_debug_session_request",
    "gms_rt_debug_session_status",
    "gms_rt_debug_session_revoke",
    "gms_rt_debug_action",
    "gms_rt_convergence_list",
    "gms_rt_convergence_status",
    "gms_rt_convergence_evidence",
    "gms_rt_convergence_propose_patch",
    "gms_rt_convergence_full_regression",
    "gms_rt_convergence_export_patches",
    "gms_rt_convergence_read_source",
]
NATIVE_TOOLSETS = {"gms_rt_run": {"core", "light"}}
HUMAN_SESSION_TOOLS = {"gms_rt_auth_login", "gms_rt_auth_elevate", "gms_rt_approval_create"}


def _isolated_env(tmp_path: Path) -> dict[str, str]:
    """Environment for a real subprocess that cannot reach developer state.

    HOME and every XDG root point at empty temporary directories and no
    ``GMS_*`` setting is inherited, so no installed profile, token or
    Controller can be read.
    """
    roots = {name: tmp_path / name for name in ("home", "config", "state")}
    for root in roots.values():
        root.mkdir(parents=True, exist_ok=True)
    env = {key: value for key, value in os.environ.items() if not key.startswith("GMS_")}
    env.update({
        "HOME": str(roots["home"]),
        "XDG_CONFIG_HOME": str(roots["config"]),
        "XDG_STATE_HOME": str(roots["state"]),
    })
    return env


class _Declared:
    """Minimal registry view: only the tool list ``_bind_handlers`` reads."""

    def __init__(self, tools):
        self.tools = tools


def _copy_registry(tmp_path: Path, *, commands=None, shard=None) -> Path:
    """Write a disposable registry pair and return the command registry path."""
    registry = tmp_path / "command-registry.json"
    registry.write_text(json.dumps(
        commands if commands is not None else json.loads(REGISTRY.read_text(encoding="utf-8")),
    ), encoding="utf-8")
    registry.with_name(cli_inventory.TOOL_SCHEMA_SHARD).write_text(json.dumps(
        shard if shard is not None else json.loads(SHARD.read_text(encoding="utf-8")),
    ), encoding="utf-8")
    return registry


def test_registry_lists_every_tool_in_the_published_order():
    registry = cli_inventory.load_tool_registry(REGISTRY)
    assert [tool["name"] for tool in registry.tools] == LISTING_ORDER
    assert [tool["name"] for tool in server._all_tools()] == LISTING_ORDER
    assert len(set(LISTING_ORDER)) == len(LISTING_ORDER) == 72



def test_manual_test_cli_and_mcp_cannot_impersonate_ats_run_or_auto_retry():
    commands = json.loads(REGISTRY.read_text(encoding="utf-8"))
    declared = json.loads(SHARD.read_text(encoding="utf-8"))
    command = next(item for item in commands if item["name"] == "gms-rt-test-start")
    tool = next(item for item in declared if item["name"] == "gms_rt_test_start")
    assert command["mode"] == "mutating"
    assert command["requires_explicit_authorization"] is True
    assert command["agent_safe_unattended"] is False
    assert "manual single Cluster test" in command["summary"]
    assert command["mcp_tools"] == ["gms_rt_test_start"]
    description = tool["description"]
    assert "does NOT create an ATS Automation Run" in description
    assert "NOT the ATS governed Retry policy" in description
    assert "durable Cluster Job" in description


def test_protocol_native_tools_are_declared_in_the_shard_without_a_command():
    registry = cli_inventory.load_tool_registry(REGISTRY)
    natives = {tool["name"]: tool for tool in registry.tools if tool.get("native") is True}
    assert set(natives) == set(NATIVE_TOOLSETS)
    for name, tool in natives.items():
        assert tool["toolsets"] == sorted(NATIVE_TOOLSETS[name])
        assert registry.toolsets[name] == NATIVE_TOOLSETS[name]
    commands = json.loads(REGISTRY.read_text(encoding="utf-8"))
    bindings = [tool for entry in commands for tool in entry.get("mcp_tools", [])]
    # A native tool has no CLI command; every other tool is bound exactly once.
    assert not set(natives) & set(bindings)
    assert len(bindings) == len(set(bindings)) == 71
    assert set(registry.toolsets) == set(LISTING_ORDER)


def test_public_projection_never_leaks_binding_fields():
    for tool in server._all_tools():
        assert set(tool) == {"name", "description", "inputSchema"}
        assert tool["inputSchema"]["type"] == "object"


def test_handler_identifiers_resolve_only_through_the_adapter_table():
    registry = server._TOOL_REGISTRY
    assert {tool["handler"] for tool in registry.tools} == set(server._ADAPTERS)
    assert set(server._TOOL_HANDLERS) == set(LISTING_ORDER)
    assert all(callable(handler) for handler in server._TOOL_HANDLERS.values())
    for name, tool in zip(LISTING_ORDER, registry.tools):
        assert server._TOOL_HANDLERS[name] is server._ADAPTERS[tool["handler"]]


@pytest.mark.parametrize("identifier", [
    "not_registered", "run_cli", "subprocess", "json", "__import__", "tools", "",
])
def test_unknown_handler_identifier_fails_closed(identifier):
    # run_cli/subprocess/json exist in the adapter's namespace: an
    # identifier is not a name lookup, it must be in the explicit table.
    with pytest.raises(ValueError, match="unknown MCP handler identifier"):
        server._bind_handlers(_Declared([{"name": "gms_rt_example", "handler": identifier}]))


def test_adapter_table_is_a_bijection_with_the_declared_tools():
    # Visibility and the repair policy are keyed by tool name: no trusted
    # adapter may answer under a second declared tool, and no entry of the
    # table may exist without a tool that declares it.
    declared = {tool["handler"] for tool in server._TOOL_REGISTRY.tools}
    assert set(server._ADAPTERS) == declared
    assert len(declared) == len(server._TOOL_REGISTRY.tools)


def test_shared_or_orphaned_adapters_fail_closed():
    with pytest.raises(ValueError, match="adapter shared by gms_rt_context and gms_rt_alias"):
        server._bind_handlers(_Declared([
            {"name": "gms_rt_context", "handler": "context_tool"},
            {"name": "gms_rt_alias", "handler": "context_tool"},
        ]))
    without_context = [tool for tool in server._TOOL_REGISTRY.tools if tool["name"] != "gms_rt_context"]
    with pytest.raises(ValueError, match="adapters without a declared tool: context_tool"):
        server._bind_handlers(_Declared(without_context))


def test_toolset_filtering_follows_registered_groups():
    groups = server._TOOL_REGISTRY.toolsets
    always = {"gms_rt_context", "gms_rt_commands", "gms_rt_describe", "gms_rt_auth_status"}
    with patch.object(server, "_SERVICE_TOKEN_MODE", False), \
            patch.object(server, "_load_catalog", return_value={}), \
            patch.dict(os.environ, {"GMS_MCP_TOOLSETS": "light"}):
        assert [tool["name"] for tool in server.tools()] == [
            "gms_rt_context", "gms_rt_run", "gms_rt_commands", "gms_rt_describe",
        ]
    # The filter reads registered groups: the native burn poll (declared in
    # the shard) and the command-bound approved shell exec are both admin.
    with patch.object(server, "_SERVICE_TOKEN_MODE", False), \
            patch.object(server, "_load_catalog", return_value={}), \
            patch.dict(os.environ, {"GMS_MCP_TOOLSETS": "admin"}):
        names = [tool["name"] for tool in server.tools()]
    assert names == [
        name for name in LISTING_ORDER
        if name in always or "admin" in groups.get(name, ())
    ]
    assert {"gms_rt_burn_status", "gms_rt_shell_exec", "gms_rt_apk_deploy"} <= set(names)
    assert not {"gms_rt_run", "gms_rt_test_start", "gms_rt_devices"} & set(names)


def test_service_token_visibility_keeps_the_listing_order(tmp_path):
    # Service-token mode is decided at import; load the real server in a
    # fresh process so the human-session tools are hidden as in production.
    with patch.dict(os.environ, {"GMS_MCP_TOOLSETS": ""}):
        code = (
            f"import sys, json; sys.path.insert(0, {str(RUNTIME)!r}); "
            "import mcp_server as m; m._load_catalog = lambda *_, **__: {}; "
            "print(json.dumps([tool['name'] for tool in m.tools()]))"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            env={**_isolated_env(tmp_path), "GMS_AGENT_AUTH_MODE": "service-token", "GMS_AGENT_PROCESS": "1"},
            capture_output=True, text=True, check=False,
        )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [name for name in LISTING_ORDER if name not in HUMAN_SESSION_TOOLS]


def test_stdio_tools_list_serves_the_registry(tmp_path):
    """The production stdio path answers tools/list from the same registry."""
    requests = "".join(json.dumps(message) + "\n" for message in (
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ))
    result = subprocess.run(
        [sys.executable, (RUNTIME / "mcp_server.py").as_posix()],
        input=requests, capture_output=True, text=True, check=False,
        env={**_isolated_env(tmp_path), "GMS_AGENT_AUTH_MODE": "service-token", "GMS_AGENT_PROCESS": "1"},
    )
    assert result.returncode == 0, result.stderr
    replies = [json.loads(line) for line in result.stdout.splitlines()]
    assert replies[0]["result"]["serverInfo"]["version"] == server.SERVER_VERSION
    tools = replies[1]["result"]["tools"]
    assert [tool["name"] for tool in tools] == [
        name for name in LISTING_ORDER if name not in HUMAN_SESSION_TOOLS
    ]
    assert all(set(tool) >= {"name", "description", "inputSchema", "annotations"} for tool in tools)
    assert not any("handler" in tool or "native" in tool for tool in tools)


def test_public_cli_catalog_hides_tool_declarations(tmp_path):
    """CLI inventory/describe keep their public projection: bindings stay, typed
    schemas and handler identifiers do not enter the command catalog."""
    env = _isolated_env(tmp_path)
    cli = (RUNTIME / "gms-remote-test.sh").as_posix()
    listed = subprocess.run(
        ["bash", cli, "gms-rt-system-commands", "--json", "--non-interactive"],
        env=env, capture_output=True, text=True, check=False,
    )
    described = subprocess.run(
        ["bash", cli, "gms-rt-system-command-describe", "gms-rt-apk-deploy", "--json", "--non-interactive"],
        env=env, capture_output=True, text=True, check=False,
    )
    assert listed.returncode == described.returncode == 0, (listed.stderr, described.stderr)
    assert "inputSchema" not in listed.stdout and "handler" not in listed.stdout
    commands = json.loads(listed.stdout)["data"]["commands"]
    assert commands == json.loads(REGISTRY.read_text(encoding="utf-8"))
    # The command record still publishes its tool binding for discovery.
    deploy = json.loads(described.stdout)
    assert deploy["ok"] is True and deploy["command"] == "gms-rt-system-command-describe"
    assert deploy["data"] == next(
        entry for entry in commands if entry["name"] == "gms-rt-apk-deploy"
    )
    assert deploy["data"]["mcp_tools"] == ["gms_rt_apk_deploy"]


@pytest.mark.parametrize("mutate, message", [
    ("unbound", "do not match"),
    ("undeclared", "do not match"),
    ("duplicate", "duplicate MCP tool"),
    ("native_without_groups", "native toolsets"),
    ("stray_native_key", "must carry exactly"),
    ("bad_handler", "adapter identifier"),
    ("missing_param_desc", "needs a text description"),
])
def test_declarations_and_bindings_must_agree(tmp_path, mutate, message):
    commands = json.loads(REGISTRY.read_text(encoding="utf-8"))
    shard = json.loads(SHARD.read_text(encoding="utf-8"))
    record = next(item for item in shard if item["name"] == "gms_rt_apk_deploy")
    if mutate == "unbound":
        shard.append({**record, "name": "gms_rt_unbound_tool"})
    elif mutate == "undeclared":
        shard.remove(record)
    elif mutate == "duplicate":
        shard.append(dict(record))
    elif mutate == "native_without_groups":
        record.update(native=True, toolsets=[])
    elif mutate == "stray_native_key":
        record["native"] = False
    elif mutate == "missing_param_desc":
        record["inputSchema"]["properties"]["apk_file"].pop("description", None)
    else:
        record["handler"] = "../mcp_server.run_cli"
    registry = _copy_registry(tmp_path, commands=commands, shard=shard)
    with pytest.raises(ValueError, match=message):
        cli_inventory.load_tool_registry(registry)


def test_command_bindings_cannot_repeat_a_tool(tmp_path):
    commands = json.loads(REGISTRY.read_text(encoding="utf-8"))
    other = next(entry for entry in commands if entry["name"] == "gms-rt-apk-deployment-status")
    other["mcp_tools"].append("gms_rt_apk_deploy")
    other["mcp_toolsets"]["gms_rt_apk_deploy"] = ["core"]
    registry = _copy_registry(tmp_path, commands=commands)
    with pytest.raises(ValueError, match="duplicate MCP tool group"):
        cli_inventory.load_tool_registry(registry)


def test_missing_or_malformed_shard_fails_closed(tmp_path):
    commands = json.loads(REGISTRY.read_text(encoding="utf-8"))
    registry = tmp_path / "command-registry.json"
    registry.write_text(json.dumps(commands), encoding="utf-8")
    with pytest.raises(ValueError, match="shard unreadable"):
        cli_inventory.load_tool_registry(registry)
    for content in ("{}", "[]", "null", '[{"name": "gms_rt_apk_deploy"}]'):
        registry.with_name(cli_inventory.TOOL_SCHEMA_SHARD).write_text(content, encoding="utf-8")
        with pytest.raises(ValueError):
            cli_inventory.load_tool_registry(registry)


def test_tool_registry_derives_command_bindings_safety_and_typed_parameters():
    registry = cli_inventory.load_tool_registry(REGISTRY)
    assert registry.tool_commands["gms_rt_devices"] == "gms-rt-devices-list"
    safety = registry.safety_metadata("gms_rt_devices")
    assert safety is not None
    assert safety["mode"] == "read_only"
    assert safety["agent_safe_unattended"] is True
    assert registry.safety_metadata("gms_rt_unknown_tool") is None
