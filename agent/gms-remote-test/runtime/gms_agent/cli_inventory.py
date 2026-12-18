"""Command identity, capability registry and static discovery.

The generated CLI (``gms-remote-test.sh`` and its ``cli/*.sh`` modules) keeps
the command registry under ``cli/command-registry.json``. This module is the
single owner of command *identity*: which spellings name the same command and
how ``--group`` / ``--query`` selection matches the registry. The CLI loads it
as a script, the MCP adapter imports it, and the contract audit exercises it,
so both discovery surfaces answer the same question the same way.

It is also the only parser of the capability registry. A command record binds
its typed MCP tools by name (``mcp_tools``) and disclosure groups
(``mcp_toolsets``); the adjacent ``mcp-tool-schemas.json`` shard carries every
tool's ``name`` / ``description`` / ``inputSchema`` / ``handler`` in listing
order. Protocol-native tools (``native: true``) have no CLI command and carry
their groups in the shard. Loading fails closed unless the shard's ordinary
names equal the command bindings, so neither side can advertise a tool the
other does not know. ``handler`` is an adapter identifier; only the MCP
adapter resolves it, through its explicit table of callable implementations.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path


COMMAND_PREFIX = "gms-rt-"
_SAFE_NAME_CHARACTERS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-")


TOOL_SCHEMA_SHARD = "mcp-tool-schemas.json"
_TOOL_NAME = re.compile(r"gms_rt_[a-z0-9_]+")
_ADAPTER_ID = re.compile(r"[a-z][a-z0-9_]*")
TOOL_RECORD_KEYS = ("name", "description", "inputSchema", "handler")
NATIVE_RECORD_KEYS = (*TOOL_RECORD_KEYS, "native", "toolsets")
ALLOWED_TOOLSETS = frozenset({"core", "admin", "test", "evidence", "device_evidence"})
SAFETY_METADATA_FIELDS = (
    "mode",
    "requires_auth",
    "requires_elevation",
    "requires_explicit_authorization",
    "human_session_required",
    "agent_safe_unattended",
    "external_side_effects",
    "required_scope",
)


class ToolRegistry:
    """Validated capability metadata for one installed package.

    ``tools`` lists every typed MCP tool in the shard's listing order; each
    record carries ``name`` / ``description`` / ``inputSchema`` / ``handler``.
    Protocol-native records (``native: true``) add their disclosure groups in
    ``toolsets`` because no CLI command record can carry them. ``toolsets``
    maps every tool name to its groups and ``routes`` maps a read-only CLI
    command to its ``(method, endpoint)`` transport binding.
    """

    def __init__(
        self,
        tools: list,
        toolsets: dict,
        routes: dict,
        *,
        tool_commands: dict | None = None,
        tool_safety: dict | None = None,
    ):
        self.tools = tools
        self.toolsets = toolsets
        self.routes = routes
        self.tool_commands = dict(tool_commands or {})
        self.tool_safety = dict(tool_safety or {})

    def safety_metadata(self, tool_name: str) -> dict | None:
        return dict(self.tool_safety[tool_name]) if tool_name in self.tool_safety else None


def _tool_records(shard_path: Path) -> list:
    """Read the typed-tool shard, rejecting duplicates and malformed records."""
    try:
        shard = json.loads(shard_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError(f"MCP tool schema shard unreadable: {error}") from error
    if not isinstance(shard, list) or not shard:
        raise ValueError("MCP tool schema shard must be a non-empty list")
    tools = []
    seen = set()
    for record in shard:
        if not isinstance(record, dict):
            raise ValueError("MCP tool schema shard entries must be objects")
        name = record.get("name")
        native = record.get("native", False)
        if not isinstance(name, str) or not _TOOL_NAME.fullmatch(name) or name in seen:
            raise ValueError(f"Invalid or duplicate MCP tool declaration: {name!r}")
        seen.add(name)
        expected = NATIVE_RECORD_KEYS if native is True else TOOL_RECORD_KEYS
        if set(record) != set(expected):
            raise ValueError(f"{name}: a tool record must carry exactly {sorted(expected)}")
        if not isinstance(record["description"], str) or not record["description"].strip():
            raise ValueError(f"{name} needs a text description")
        handler = record["handler"]
        if not isinstance(handler, str) or not _ADAPTER_ID.fullmatch(handler):
            raise ValueError(f"{name} handler must be one registered adapter identifier")
        schema = record["inputSchema"]
        if (
            not isinstance(schema, dict)
            or schema.get("type") != "object"
            or not isinstance(schema.get("properties"), dict)
            or not isinstance(schema.get("required", []), list)
        ):
            raise ValueError(f"{name} needs an object inputSchema")
        for param_name, param_spec in schema["properties"].items():
            if not isinstance(param_spec, dict) or not any(
                param_spec.get(key) for key in ("type", "enum", "oneOf", "anyOf")
            ):
                raise ValueError(f"{name} parameter {param_name!r} needs a declared JSON Schema type")
            if not isinstance(param_spec.get("description"), str) or not param_spec["description"].strip():
                raise ValueError(f"{name} parameter {param_name!r} needs a text description")
        required = schema.get("required", [])
        if (
            not all(isinstance(key, str) and key in schema["properties"] for key in required)
            or len(set(required)) != len(required)
        ):
            raise ValueError(f"{name} has invalid required input parameters")
        if native is True:
            groups = record["toolsets"]
            if (
                not isinstance(groups, list) or not groups
                or not all(isinstance(group, str) and group in ALLOWED_TOOLSETS | {"light"}
                           for group in groups)
                or len(set(groups)) != len(groups)
            ):
                raise ValueError(f"{name} needs non-empty native toolsets")
        tools.append(dict(record))
    return tools


def load_command_registry(path: Path) -> list:
    """Read one canonical command catalog for discovery, routing and MCP."""
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError(f"Command registry unreadable: {error}") from error
    if not isinstance(entries, list):
        raise ValueError("Command registry must be a list")
    names = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("Invalid command registry entry")
        name = entry.get("name")
        if not isinstance(name, str) or canonical_command_name(name) != name or name in names:
            raise ValueError("Invalid or duplicate command registry name")
        names[name] = True
        for flag in ("requires_auth", "requires_elevation", "requires_explicit_authorization",
                     "human_session_required", "agent_safe_unattended", "external_side_effects",
                     "supports_json", "resource_intensive"):
            if flag in entry and not isinstance(entry[flag], bool):
                raise ValueError(f"{name}: {flag} must be boolean")
    return entries


def load_tool_registry(path: Path) -> ToolRegistry:
    """Load and validate the capability registry next to ``path``.

    Tool groups affect disclosure, not authorization. Invalid metadata must
    not enable a direct HTTP route, introduce an unregistered tool or leave a
    bound command without a typed declaration.
    """
    entries = load_command_registry(path)
    routes: dict = {}
    toolsets: dict = {}
    bound: list = []
    tool_commands: dict = {}
    tool_safety: dict = {}
    for entry in entries:
        name = entry["name"]
        tools = entry.get("mcp_tools", [])
        groups = entry.get("mcp_toolsets", {})
        if (
            not isinstance(tools, list)
            or not all(isinstance(tool, str) and _TOOL_NAME.fullmatch(tool) for tool in tools)
            or len(set(tools)) != len(tools)
            or not isinstance(groups, dict)
            or set(groups) != set(tools)
        ):
            raise ValueError("MCP tool groups do not match command bindings: " + name)
        for tool, values in groups.items():
            if (
                tool in toolsets or not isinstance(values, list) or not values
                or not all(isinstance(value, str) and value in ALLOWED_TOOLSETS for value in values)
                or len(set(values)) != len(values)
            ):
                raise ValueError("Invalid or duplicate MCP tool group: " + tool)
            toolsets[tool] = set(values)
        bound.extend(tools)
        safety_snapshot = {
            field: entry[field] for field in SAFETY_METADATA_FIELDS if field in entry
        }
        for tool in tools:
            tool_commands[tool] = name
            tool_safety[tool] = dict(safety_snapshot)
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

    tools = _tool_records(path.with_name(TOOL_SCHEMA_SHARD))
    declared = [tool["name"] for tool in tools if tool.get("native") is not True]
    # Strict equality: every declared tool is bound to exactly one command
    # (duplicate bindings are rejected above) and every bound tool is declared.
    if set(declared) != set(bound):
        raise ValueError(
            "MCP tool declarations do not match command bindings: "
            + ", ".join(sorted(set(declared) ^ set(bound)))
        )
    for tool in tools:
        if tool.get("native") is True:
            toolsets[tool["name"]] = set(tool["toolsets"])
    return ToolRegistry(
        tools,
        toolsets,
        routes,
        tool_commands=tool_commands,
        tool_safety=tool_safety,
    )


def cli_command_names(cli: Path) -> set[str]:
    source = cli.read_text(encoding="utf-8")
    modules = re.findall(r'^source "\$_gms_runtime_dir/cli/([a-z0-9-]+\.sh)"', source, re.M)
    sources = [source, *((cli.parent / "cli" / name).read_text(encoding="utf-8")
                         for name in modules)]
    implemented = {name for text in sources
                   for name in re.findall(r"^(gms-rt-[a-z0-9-]+)\(\)", text, re.M)}
    registry = cli.parent / "cli" / "command-registry.json"
    if registry.is_file():
        names = {entry["name"] for entry in load_command_registry(registry)}
        if names != implemented:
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
