"""Command identity and static discovery shared by the CLI and the MCP adapter.

The generated CLI (``gms-remote-test.sh`` and its ``cli/*.sh`` modules) keeps
the command registry under ``cli/command-registry.json``. This module is the
single owner of command *identity*: which spellings name the same command and
how ``--group`` / ``--query`` selection matches the registry. The CLI loads it
as a script, the MCP adapter imports it, and the contract audit exercises it,
so both discovery surfaces answer the same question the same way.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path


COMMAND_PREFIX = "gms-rt-"
_SAFE_NAME_CHARACTERS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-")


def load_adapter_metadata(path: Path) -> tuple[dict, dict]:
    """Load transport bindings and tool groups from the command registry.

    Tool groups affect disclosure, not authorization. Invalid metadata must
    not enable a direct HTTP route or introduce an unregistered tool.
    """
    entries = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(entries, list):
        raise ValueError("Command registry must be a list")
    routes: dict = {}
    groups: dict = {}
    names: set = set()
    allowed_groups = {"core", "admin", "test", "evidence", "device_evidence"}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("Invalid command registry entry")
        name = entry.get("name")
        if not isinstance(name, str) or canonical_command_name(name) != name or name in names:
            raise ValueError("Invalid or duplicate command registry name")
        names.add(name)
        tools = entry.get("mcp_tools", [])
        toolsets = entry.get("mcp_toolsets", {})
        if (
            not isinstance(tools, list)
            or not all(isinstance(tool, str) and re.fullmatch(r"gms_rt_[a-z0-9_]+", tool) for tool in tools)
            or len(set(tools)) != len(tools)
            or not isinstance(toolsets, dict)
            or set(toolsets) != set(tools)
        ):
            raise ValueError("MCP tool groups do not match command bindings: " + name)
        for tool, values in toolsets.items():
            if (
                tool in groups or not isinstance(values, list) or not values
                or not all(isinstance(value, str) and value in allowed_groups for value in values)
                or len(set(values)) != len(values)
            ):
                raise ValueError("Invalid or duplicate MCP tool group: " + tool)
            groups[tool] = set(values)
        route = entry.get("sdk_route")
        if route is not None:
            if (
                not isinstance(route, dict) or set(route) != {"method", "endpoint"}
                or route["method"] != "GET"
                or not isinstance(route["endpoint"], str)
                or not re.fullmatch(r"/[a-z][a-z0-9_/-]*(?:/\{job_id\}(?:/[a-z][a-z0-9_/-]*)?)?", route["endpoint"])
                or "//" in route["endpoint"]
                or entry.get("mode") != "read_only"
                or entry.get("agent_safe_unattended") is not True
                or any(entry.get(key) for key in (
                    "requires_elevation", "requires_explicit_authorization",
                    "human_session_required", "external_side_effects",
                ))
            ):
                raise ValueError("Invalid or unsafe SDK route: " + name)
            routes[name] = (route["method"], route["endpoint"])
    return routes, groups


def cli_command_names(cli: Path) -> set[str]:
    source = cli.read_text(encoding="utf-8")
    modules = re.findall(r'^source "\$_gms_runtime_dir/cli/([a-z0-9-]+\.sh)"', source, re.M)
    sources = [source, *((cli.parent / "cli" / name).read_text(encoding="utf-8")
                         for name in modules)]
    implemented = {name for text in sources
                   for name in re.findall(r"^(gms-rt-[a-z0-9-]+)\(\)", text, re.M)}
    registry = cli.parent / "cli" / "command-registry.json"
    if registry.is_file():
        names = [entry["name"] for entry in json.loads(registry.read_text(encoding="utf-8"))]
        if len(names) != len(frozenset(names)) or frozenset(names) != implemented:
            raise ValueError("CLI command registry does not match implementations")
    elif any("command-registry.json" in text for text in sources):
        raise ValueError("CLI command registry missing")
    return implemented


def normalize_command_name(command: object) -> str:
    """Map an accepted CLI spelling onto its canonical ``gms-rt-*`` name.

    Accepted spellings are the bare action (``devices-list``), the
    ``gms-rt-`` form, the shortened ``rt-`` form, and underscore or
    upper-case variants of any of them, optionally padded with whitespace.
    The mapping is total so callers can turn any input into a lookup key; use
    :func:`canonical_command_name` where only a well-formed name may proceed.
    """
    value = str(command or "").strip().replace("_", "-").lower()
    if value.startswith(COMMAND_PREFIX):
        return value
    if value.startswith("rt-"):
        return "gms-" + value
    return COMMAND_PREFIX + value


def canonical_command_name(command: object) -> str | None:
    """Return the canonical name, or None when the spelling cannot be one.

    None means the input is not a command name at all (foreign characters,
    embedded whitespace, missing action), so callers fail closed instead of
    echoing arbitrary text back or probing the registry with it.
    """
    name = normalize_command_name(command)
    action = name[len(COMMAND_PREFIX):]
    if not action or not _SAFE_NAME_CHARACTERS.issuperset(action):
        return None
    return name


def _filter_text(value: object, field: str) -> str:
    """Reject non-text filter values instead of guessing their intent."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"command filter {field} must be text")
    return value


def _registry_text(entry: dict, field: str, name: str) -> str:
    value = entry.get(field)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"command registry field {field} of {name} must be text")
    return value


def matching_commands(commands: object, *, group: object = "", query: object = "") -> list[dict]:
    """Select registry entries whose metadata matches the filters.

    ``group`` matches the registered name or category as a substring, which
    keeps the documented family prefixes (``devices``, ``apk``, ``redmine``)
    working. Every ``query`` term must appear in the searchable metadata.
    Malformed catalogs raise ``ValueError`` so a truncated or hand-edited
    registry can never be mistaken for an empty result set.
    """
    if not isinstance(commands, list):
        raise ValueError("command registry must be a list of entries")
    group = _filter_text(group, "group").strip().casefold()
    terms = _filter_text(query, "query").casefold().split()
    matches = []
    for entry in commands:
        if not isinstance(entry, dict):
            raise ValueError("command registry entries must be objects")
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError("command registry entry without a name")
        category = _registry_text(entry, "category", name)
        mcp_tools = entry.get("mcp_tools") or ()
        if not isinstance(mcp_tools, (list, tuple)) or not all(
            isinstance(tool, str) for tool in mcp_tools
        ):
            raise ValueError(f"command registry field mcp_tools of {name} must be text")
        if group and group not in name and group not in category.casefold():
            continue
        text = " ".join([
            name, name.replace("-", " "), category,
            _registry_text(entry, "summary", name), _registry_text(entry, "usage", name),
            *mcp_tools,
        ]).casefold()
        if all(term in text for term in terms):
            matches.append(entry)
    return matches


def filter_catalog(catalog: object, group: object = "", query: object = "") -> dict:
    """Return the CLI catalog envelope carrying only the matching commands."""
    if not isinstance(catalog, dict) or not isinstance(catalog.get("commands"), list):
        raise ValueError("command catalog must carry a command list")
    filtered = dict(catalog)
    filtered["commands"] = matching_commands(catalog["commands"], group=group, query=query)
    return filtered


def main(argv: list[str]) -> int:
    if argv[:1] == ["--canonical-name"]:
        if len(argv) != 2:
            print("usage: cli_inventory.py --canonical-name COMMAND", file=sys.stderr)
            return 2
        name = canonical_command_name(argv[1])
        if name is None:
            print(f"invalid command name: {argv[1]}", file=sys.stderr)
            return 1
        print(name)
        return 0
    if len(argv) != 2:
        print("usage: cli_inventory.py GROUP QUERY < catalog.json", file=sys.stderr)
        return 2
    try:
        catalog = filter_catalog(json.load(sys.stdin), argv[0], argv[1])
    except ValueError as error:
        print(f"command catalog filter failed: {error}", file=sys.stderr)
        return 1
    print(json.dumps(catalog, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
