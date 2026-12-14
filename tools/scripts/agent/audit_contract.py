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
REGISTRY = CLI.parent / "cli" / "command-registry.json"

# Discovery filters the CLI and MCP adapter must answer identically, plus one
# describe spelling each adapter accepts. Both are local, credential-free reads.
DISCOVERY_FILTERS = (
    {"group": "devices"},
    {"group": "APK"},
    {"query": "artifact"},
    {"group": "system", "query": "command"},
)
DESCRIBE_SAMPLE = "devices-list"


def bash_executable() -> str:
    configured = os.environ.get("SHELL", "")
    if (
        Path(configured).name.lower() in {"bash", "bash.exe"}
        and Path(configured).is_file()
    ):
        return configured
    return "bash"


def isolated_env(temporary: str) -> dict[str, str]:
    """Return an environment that cannot reach a developer's Controller."""
    env = {
        **os.environ,
        "XDG_CONFIG_HOME": str(Path(temporary) / "config"),
        "XDG_STATE_HOME": str(Path(temporary) / "state"),
        "GMS_AUTH_COOKIE_JAR": str(Path(temporary) / "cookies"),
    }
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
    return env


def run_cli(env: dict[str, str], *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [bash_executable(), CLI.as_posix(), *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def catalog_names(rendered: str) -> set[str]:
    """Command names in a names-only listing (`name | ...` lines)."""
    return {
        line.split(" | ")[0]
        for line in rendered.splitlines()
        if line and not line.startswith("#")
    }


def completion_words(rendered: str) -> dict[str, list[str]]:
    """Option word lists a completion program emits from the runtime table."""
    return {
        key: value.split()
        for key, value in re.findall(
            r"^(_gms_rt_completion_[a-z_]+_words)='([^']*)'$", rendered, re.M
        )
    }


def completion_names(rendered: str) -> set[str]:
    """Registered completion targets in a generated Bash completion program."""
    return {
        line.split()[-1]
        for line in rendered.splitlines()
        if line.startswith("complete -F ")
    }


def main() -> int:
    errors: list[str] = []
    sys.path.insert(0, str(CLI.parent))
    from gms_agent.cli_inventory import cli_command_names, matching_commands

    implemented = cli_command_names(CLI)
    documented = set(
        re.findall(
            r"`(gms-rt-[a-z0-9-]+)(?:\s[^`]*)?`",
            CATALOG.read_text(encoding="utf-8"),
        )
    )
    try:
        registry_entries = json.loads(REGISTRY.read_text(encoding="utf-8"))
    except (ValueError, OSError) as error:
        registry_entries = []
        errors.append(f"command registry unreadable: {error}")

    with tempfile.TemporaryDirectory() as temporary:
        env = isolated_env(temporary)
        completed = run_cli(env, "gms-rt-system-commands", "--json", "--non-interactive")
        filtered: dict[str, set[str]] = {}
        for filters in DISCOVERY_FILTERS:
            args = ["gms-rt-system-commands", "--json", "--non-interactive"]
            for key, value in filters.items():
                args.extend([f"--{key}", value])
            result = run_cli(env, *args)
            try:
                filtered[repr(filters)] = {
                    item["name"]
                    for item in json.loads(result.stdout)["data"]["commands"]
                }
            except (ValueError, KeyError, TypeError):
                filtered[repr(filters)] = set()
                errors.append(
                    f"CLI discovery filter {filters} failed: "
                    f"{(result.stderr or result.stdout).strip()[:200]}"
                )
        capabilities = run_cli(env, "gms-rt-system-capabilities", "--json", "--non-interactive")
        try:
            global_options = {
                str(token).split()[0]
                for token in json.loads(capabilities.stdout)["data"]["global_options"]
            }
        except (ValueError, KeyError, TypeError):
            global_options = set()
            errors.append("CLI capabilities did not report global options")
        help_result = run_cli(env, "gms-rt-system-help")
        help_options = set(
            re.findall(r"^  (--[a-z-]+)", help_result.stdout or "", re.M)
        )
        completion = run_cli(env, "gms-rt-system-help", "--bash-completion")
        zsh_completion = run_cli(env, "gms-rt-system-help", "--zsh-completion")
        described = run_cli(
            env, "gms-rt-system-command-describe", DESCRIBE_SAMPLE, "--json",
            "--non-interactive",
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
    # Protocol-native tools are declared in the registry shard and bound to
    # no CLI command (the generic runner, the detached-operation poll).
    native_tools = {
        tool["name"] for tool in module._TOOL_REGISTRY.tools if tool.get("native") is True
    }
    bindings = Counter(
        name for item in catalog_commands.values() for name in item.get("mcp_tools", ())
    )
    cli_references = set(
        re.findall(r"[\"'](gms-rt-[a-z0-9-]+)[\"']", MCP.read_text(encoding="utf-8"))
    )
    # One registry, one match rule: the CLI filter, the MCP discovery tool and
    # cli_inventory must select the same commands, and neither published
    # catalog may inline typed input schemas (those stay with their owners).
    discovery_drift: set[str] = set()
    for filters in DISCOVERY_FILTERS:
        cli_names = filtered.get(repr(filters), set())
        try:
            mcp_names = catalog_names(
                module._catalog_lines(catalog_commands, **filters)
            )
            registry_names = {
                entry["name"] for entry in matching_commands(registry_entries, **filters)
            }
        except ValueError as error:
            errors.append(f"command registry filter failed: {error}")
            continue
        discovery_drift |= (cli_names ^ mcp_names) | (cli_names ^ registry_names)
    catalog_schema_leaks = {
        name for name, item in catalog_commands.items()
        if {"inputSchema", "input_schema", "handler", "native"}.intersection(
            item if isinstance(item, dict) else ()
        )
    }
    # Command identity is owned by cli_inventory: the describe alias and the
    # MCP describe answer must be the same descriptor for the same spelling.
    cli_described = (catalog_commands.get(f"gms-rt-{DESCRIBE_SAMPLE}"), described)
    mcp_text, mcp_error = module.describe_tool({"command": DESCRIBE_SAMPLE})
    try:
        describe_drift = (
            {"gms-rt-" + DESCRIBE_SAMPLE}
            if mcp_error
            or json.loads(mcp_text) != cli_described[0]
            or cli_described[0] is None
            else set()
        )
    except ValueError:
        describe_drift = {"gms-rt-" + DESCRIBE_SAMPLE}
    # Registered help and completion come from the same runtime option table and
    # registry; neither may keep a second hand-kept list.
    completed_names = completion_names(completion.stdout or "") - {"gms-rt"}
    completion_drift = completed_names ^ implemented
    conditional_options = {"--dry-run"}
    option_drift = (
        (help_options - global_options - conditional_options)
        | (global_options - help_options)
    )
    for key, expected in (
        ("_gms_rt_completion_global_words", global_options),
        ("_gms_rt_completion_preview_words", conditional_options),
    ):
        found = re.findall(rf"^{key}='([^']*)'$", completion.stdout or "", re.M)
        option_drift |= (set(found[0].split()) ^ expected) if len(found) == 1 else {key}

    # Both shells are generated from the same registry and option table, so
    # their emitted words and their inventory must agree with each other and
    # with the runtime contract.
    bash_words = completion_words(completion.stdout or "")
    zsh_words = completion_words(zsh_completion.stdout or "")
    if not bash_words or not zsh_words:
        option_drift.add("<missing completion assignments>")
    else:
        option_drift |= {
            key for key in set(bash_words) | set(zsh_words)
            if bash_words.get(key) != zsh_words.get(key)
        }
    zsh_drift: set[str] = set()
    if zsh_completion.returncode:
        zsh_drift.add("--zsh-completion failed")
    else:
        registrations = [
            line.strip() for line in (zsh_completion.stdout or "").splitlines()
            if line.strip().startswith("compdef")
        ]
        if sorted(registrations) != sorted([
            "compdef _gms_rt_complete gms-rt",
            "compdef -p _gms_rt_complete 'gms-rt-*'",
        ]):
            zsh_drift.add("zsh pattern registration")
        if zsh_words and zsh_words != completion_words(completion.stdout or ""):
            zsh_drift.add("zsh option parity")
        # The umbrella form must resolve its subcommand like the standalone
        # link. Zsh keeps one normalization expression; without it a
        # subcommand word would silently complete no options.
        if "name=gms-rt-${${words[2]}#gms-rt-}" not in (zsh_completion.stdout or ""):
            zsh_drift.add("zsh umbrella subcommand normalization")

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
        "discovery_filter_drift": discovery_drift,
        "catalog_input_schema_leaks": catalog_schema_leaks,
        "describe_spelling_drift": describe_drift,
        "completion_inventory_drift": completion_drift,
        "help_completion_option_drift": option_drift,
        "zsh_completion_drift": zsh_drift,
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
        "discovery_filters": len(DISCOVERY_FILTERS),
        "completion_names": len(completed_names),
        "completion_shells": ["bash", "zsh"],
        "errors": errors,
    }
    print(json.dumps(result, ensure_ascii=True, indent=2))
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
