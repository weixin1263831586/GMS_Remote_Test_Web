#!/usr/bin/env python3
"""Fail when the GMS CLI, docs, and MCP adapter drift apart."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _common import find_repo_root


ROOT = find_repo_root()
AGENT_ROOT = ROOT / "agent" / "gms-remote-test"
CLI = AGENT_ROOT / "runtime" / "gms-remote-test.sh"
MCP = AGENT_ROOT / "runtime" / "mcp_server.py"
CATALOG = AGENT_ROOT / "skill" / "references" / "api-catalog.md"


def bash_executable() -> str:
    configured = os.environ.get("SHELL", "")
    if (
        Path(configured).name.lower() in {"bash", "bash.exe"}
        and Path(configured).is_file()
    ):
        return configured
    return "bash"


def main() -> int:
    errors: list[str] = []
    sys.path.insert(0, str(CLI.parent))
    from gms_agent.cli_inventory import cli_command_names

    implemented = cli_command_names(CLI)
    documented = set(
        re.findall(
            r"`(gms-rt-[a-z0-9-]+)(?:\s[^`]*)?`",
            CATALOG.read_text(encoding="utf-8"),
        )
    )

    with tempfile.TemporaryDirectory() as temporary:
        env = {
            **os.environ,
            "XDG_CONFIG_HOME": str(Path(temporary) / "config"),
            "XDG_STATE_HOME": str(Path(temporary) / "state"),
            "GMS_AUTH_COOKIE_JAR": str(Path(temporary) / "cookies"),
        }
        # Contract discovery must not inherit a developer's selected Controller,
        # token, or installed profiles. The command catalog is local and should
        # produce the same result on a configured workstation and in fresh CI.
        for variable in (
            "GMS_AGENT_PROFILE",
            "GMS_AUTH_TOKEN_FILE",
            "GMS_CURL_CA_CERT",
            "GMS_CURL_INSECURE",
            "GMS_REMOTE_TEST_SERVER",
            "GMS_RT_HUMAN_SESSION",
            "GMS_RT_PROFILE",
        ):
            env.pop(variable, None)
        completed = subprocess.run(
            [
                bash_executable(),
                CLI.as_posix(),
                "gms-rt-system-commands",
                "--json",
                "--non-interactive",
            ],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    if completed.returncode:
        errors.append(f"CLI catalog failed: {(completed.stderr or '').strip()}")
        catalog_commands: dict[str, object] = {}
    else:
        payload = json.loads(completed.stdout or "{}")
        items = payload.get("data", payload).get("commands", [])
        catalog_commands = {item["name"]: item for item in items}

    previous_auth_mode = os.environ.get("GMS_AGENT_AUTH_MODE")
    previous_agent_process = os.environ.get("GMS_AGENT_PROCESS")
    os.environ["GMS_AGENT_AUTH_MODE"] = "service-token"
    os.environ["GMS_AGENT_PROCESS"] = "1"
    try:
        spec = importlib.util.spec_from_file_location("gms_contract_mcp", MCP)
        if spec is None or spec.loader is None:
            raise RuntimeError("cannot load MCP adapter")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        if previous_auth_mode is None:
            os.environ.pop("GMS_AGENT_AUTH_MODE", None)
        else:
            os.environ["GMS_AGENT_AUTH_MODE"] = previous_auth_mode
        if previous_agent_process is None:
            os.environ.pop("GMS_AGENT_PROCESS", None)
        else:
            os.environ["GMS_AGENT_PROCESS"] = previous_agent_process

    tool_names = {tool["name"] for tool in module.tools()}
    handler_names = set(module._TOOL_HANDLERS)
    schema_names = {tool["name"] for tool in module._all_tools()}
    # The generic dispatcher and detached operation polling are MCP-native.
    native_tools = {"gms_rt_run", "gms_rt_burn_status"}
    bindings = Counter(
        name for item in catalog_commands.values() for name in item.get("mcp_tools", ())
    )
    cli_references = set(
        re.findall(r"[\"'](gms-rt-[a-z0-9-]+)[\"']", MCP.read_text(encoding="utf-8"))
    )

    checks = {
        "documented_vs_implemented": documented ^ implemented,
        "catalog_vs_implemented": set(catalog_commands) ^ implemented,
        "tools_without_handlers": tool_names - handler_names,
        "handlers_without_schema": handler_names - schema_names,
        "schema_handler_drift": schema_names ^ handler_names,
        "mcp_cli_binding_drift": set(bindings) ^ (schema_names - native_tools),
        "duplicate_mcp_cli_bindings": {name for name, count in bindings.items() if count != 1},
        "sdk_fast_path_without_cli": set(module._SDK_CLI_ROUTES) - implemented,
        "unknown_cli_references": cli_references - implemented,
        "hyphenated_mcp_names": {name for name in tool_names if "-" in name},
    }
    for label, values in checks.items():
        if values:
            errors.append(f"{label}: {', '.join(sorted(values))}")

    result = {
        "ok": not errors,
        "cli_commands": len(implemented),
        "service_token_tools": len(tool_names),
        "all_mcp_tools": len(schema_names),
        "mcp_cli_bindings": len(bindings),
        "sdk_fast_path_bindings": len(module._SDK_CLI_ROUTES),
        "documented_commands": len(documented),
        "errors": errors,
    }
    print(json.dumps(result, ensure_ascii=True, indent=2))
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
