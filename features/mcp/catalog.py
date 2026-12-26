"""Unified MCP Capability Catalog projected from ``features.assistant.tools.registry``.

Projects the Controller's authoritative tool registry into cross-LLM safe MCP
tool descriptors (JSON Schema draft-2020-12 without ``oneOf``/``anyOf``/``$ref``),
domain toolsets (keeping the default ``core`` slice <= 12 tools and < 4K tokens),
accurate ``ToolAnnotations``, built-in dynamic discovery (``mcp_search_tools``),
and multi-agent client configuration snippets for all 8 supported Agents.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable
from typing import Any


SUPPORTED_PROTOCOL_VERSIONS: tuple[str, ...] = (
    "2026-07-28",
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
DEFAULT_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]

MCP_SEARCH_TOOL_NAME = "mcp_search_tools"

# Default core slice: <= 12 tools covering all 5 daily engineering workflows
# (Android firmware build, device debugging, GMS testing, Redmine analysis,
# Android internals) plus on-demand discovery via mcp_search_tools.
CORE_TOOL_NAMES: tuple[str, ...] = (
    MCP_SEARCH_TOOL_NAME,
    "system_health",
    "devices_list",
    "devices_info",
    "test_status",
    "test_suites",
    "reports_list",
    "reports_diagnose",
    "build_servers_list",
    "redmine_workload_stats",
    "knowledge_search",
    "android_internals_search",
)

TOOLSET_CATEGORIES: dict[str, frozenset[str]] = {
    "build": frozenset({"build", "gerrit", "sdk"}),
    "debug": frozenset({"device", "serial", "apk", "terminal", "desktop", "usbip"}),
    "gms": frozenset({"test", "report", "automation", "cluster", "gms"}),
    "redmine": frozenset({"redmine"}),
    "internals": frozenset({"knowledge", "apk", "file"}),
    "ops": frozenset({"ops", "audit", "notification", "system", "users", "config", "email"}),
}

TOOLSET_EXTRA_TOOLS: dict[str, tuple[str, ...]] = {
    "redmine": ("knowledge_search", "knowledge_ask"),
}

TOOLSET_DESCRIPTIONS: dict[str, str] = {
    "core": "Default compact slice (<=12 tools, <4K tokens) covering all 5 daily workflows + mcp_search_tools",
    "build": "Android firmware compilation, build servers/templates/jobs, Gerrit changes, and SDK sources",
    "debug": "ADB devices, Config Explorer, RRO Override, serial console, APK decompile, and USB/IP",
    "gms": "GMS/CTS/VTS/GTS/STS suites, test execution, reports diagnosis, ATS automation, and cluster",
    "redmine": "Redmine issue analysis, workload/department stats, reply drafts, and knowledge cross-lookup",
    "internals": "Android internals/CDD/AOSP search, knowledge space, OpenGrok code search, and APK analysis",
    "ops": "System health, ops monitoring, audit logs, notifications, users, config, and email outbox",
    "all": "All executable platform tools registered in the Controller",
}

VALID_TOOLSETS: frozenset[str] = frozenset(TOOLSET_DESCRIPTIONS.keys())

_OPEN_WORLD_CATEGORIES: frozenset[str] = frozenset({
    "redmine",
    "gerrit",
    "build",
    "gms",
    "knowledge",
    "ssh",
    "vpn",
    "email",
    "file",
})

_DEFAULT_EXCLUDED_TOOL_NAMES: frozenset[str] = frozenset({
    "apk_upload",
    "terminal_push",
    "test_logs_stream",
    "system_websocket_{client_id}",
    "burn_firmware",
    "burn_gsi",
    "test_start",
    "home",
})

_SENSITIVE_PARAM_NAMES: frozenset[str] = frozenset({
    "password",
    "server_password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "private_key",
    "access_token",
    "refresh_token",
})

_TYPE_MAP: dict[str, str] = {
    "str": "string",
    "string": "string",
    "int": "integer",
    "integer": "integer",
    "float": "number",
    "number": "number",
    "bool": "boolean",
    "boolean": "boolean",
    "list": "array",
    "array": "array",
    "dict": "object",
    "object": "object",
}

SUPPORTED_CLIENTS: tuple[str, ...] = (
    "claude",
    "codex",
    "gemini",
    "agy",
    "kimi",
    "kkagent",
    "grok",
    "deepseek",
    "generic",
)


def _is_sensitive_param(param: dict[str, Any]) -> bool:
    name = str(param.get("name") or "").strip().lower()
    return name in _SENSITIVE_PARAM_NAMES or name.endswith("_password") or name.endswith("_secret")


def is_tool_exposable(
    tool: Any,
    handler_names: frozenset[str],
    excluded_names: frozenset[str] = _DEFAULT_EXCLUDED_TOOL_NAMES,
) -> bool:
    """Return True if ``tool`` is safely executable through the MCP gateway."""
    if tool.name in excluded_names:
        return False
    if tool.method.upper() == "WEBSOCKET":
        return False
    if not tool.executor_ref and tool.name not in handler_names:
        return False
    for param in tool.params or ():
        if isinstance(param, dict):
            if str(param.get("type") or "").strip().lower() == "file":
                return False
            if _is_sensitive_param(param) and param.get("required"):
                return False
    return True


def build_mcp_input_schema(params: list[dict[str, Any]] | None) -> dict[str, Any]:
    """Build a cross-LLM safe JSON Schema draft-2020-12 object.

    Compatible with Claude, OpenAI/Codex Strict Mode, Gemini, Grok, DeepSeek,
    and Kimi: no ``oneOf``/``anyOf``/``$ref``, explicit ``items`` on arrays,
    and ``additionalProperties: False``.
    """
    properties: dict[str, Any] = {}
    required: list[str] = []

    for param in params or ():
        if not isinstance(param, dict):
            continue
        name = str(param.get("name") or "").strip()
        if not name or _is_sensitive_param(param):
            continue
        raw_type = str(param.get("type") or "string").strip().lower()
        json_type = _TYPE_MAP.get(raw_type, "string")
        prop: dict[str, Any] = {"type": json_type}
        desc = str(param.get("desc") or param.get("description") or "").strip()
        if desc:
            prop["description"] = desc
        if json_type == "array":
            item_type = _TYPE_MAP.get(str(param.get("item_type") or "string").strip().lower(), "string")
            prop["items"] = {"type": item_type}
        elif json_type == "object":
            prop["additionalProperties"] = True
        if isinstance(param.get("enum"), list) and param["enum"]:
            prop["enum"] = list(param["enum"])
        properties[name] = prop
        if bool(param.get("required")):
            required.append(name)

    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = required
    return schema


def sanitize_tool_arguments(
    input_schema: dict[str, Any],
    arguments: dict[str, Any] | None,
) -> dict[str, Any]:
    """Strip ``None`` values for optional properties (OpenAI Strict Mode / Grok / DeepSeek parity)."""
    if not isinstance(arguments, dict):
        return {}
    required = set(input_schema.get("required") or ())
    cleaned: dict[str, Any] = {}
    for key, value in arguments.items():
        if value is None and key not in required:
            continue
        cleaned[key] = value
    return cleaned


def build_tool_annotations(tool: Any) -> dict[str, Any]:
    """Build standard MCP ``ToolAnnotations`` from ``AgentTool`` metadata."""
    return {
        "title": tool.display_name,
        "readOnlyHint": bool(tool.is_readonly),
        "destructiveHint": bool(tool.is_dangerous),
        "idempotentHint": bool(tool.is_readonly),
        "openWorldHint": tool.category in _OPEN_WORLD_CATEGORIES,
    }


def _mcp_search_tool_descriptor() -> dict[str, Any]:
    return {
        "name": MCP_SEARCH_TOOL_NAME,
        "description": (
            "按关键词或领域动态检索平台全部可用 MCP 工具及其参数 Schema。"
            "默认 core 工具集仅含 12 个高频工具，调用此工具可按需发现编译、设备配置、"
            "RRO 覆盖、串口、GMS 自动化、Redmine、Android 机制与运维等全部工具并直接调用。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "中英文关键词（如 build、rro、serial、redmine、cdd、gerrit、ats）",
                },
                "domain": {
                    "type": "string",
                    "description": "可选领域过滤：core/build/debug/gms/redmine/internals/ops/all",
                    "enum": list(TOOLSET_DESCRIPTIONS.keys()),
                },
                "readonly_only": {
                    "type": "boolean",
                    "description": "仅返回只读工具",
                },
                "limit": {
                    "type": "integer",
                    "description": "返回数量上限（1-30，默认 10）",
                },
            },
            "additionalProperties": False,
        },
        "annotations": {
            "title": "搜索平台 MCP 工具",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    }


def parse_toolsets(raw: str | None) -> tuple[str, ...]:
    """Parse comma-separated toolset names, raising ``ValueError`` on unknown names."""
    if not raw or not raw.strip():
        return ("core",)
    parts = [item.strip().lower() for item in raw.split(",") if item.strip()]
    if not parts:
        return ("core",)
    invalid = [item for item in parts if item not in VALID_TOOLSETS]
    if invalid:
        valid_str = ", ".join(sorted(VALID_TOOLSETS))
        raise ValueError(f"Unknown MCP toolset(s): {', '.join(invalid)}. Valid: {valid_str}")
    # Preserve order while deduplicating
    return tuple(dict.fromkeys(parts))


def estimate_tools_tokens(tools: list[dict[str, Any]]) -> int:
    """Estimate prompt token overhead for a ``tools/list`` payload (~4 chars/token)."""
    serialized = json.dumps(tools, ensure_ascii=False, separators=(",", ":"))
    return math.ceil(len(serialized) / 4)


class McpCatalog:
    """Read-only projection of the Controller's injected tool registry for MCP."""

    def __init__(self) -> None:
        self._tool_registry: Any = None
        self._handler_names: frozenset[str] = frozenset()
        self._excluded_names: frozenset[str] = _DEFAULT_EXCLUDED_TOOL_NAMES

    def configure(
        self,
        *,
        tool_registry: Any,
        handler_names: Iterable[str] = (),
        unsupported_tools: Iterable[str] = (),
    ) -> None:
        self._tool_registry = tool_registry
        self._handler_names = frozenset(handler_names)
        self._excluded_names = _DEFAULT_EXCLUDED_TOOL_NAMES | frozenset(unsupported_tools)

    def all_exposable_tools(self) -> list[Any]:
        if self._tool_registry is None:
            return []
        return [
            t
            for t in self._tool_registry.get_all_tools()
            if is_tool_exposable(t, self._handler_names, self._excluded_names)
        ]

    def get_tool(self, name: str) -> Any | None:
        if self._tool_registry is None:
            return None
        tool = self._tool_registry.get(name)
        if tool is None:
            return None
        return (
            tool
            if is_tool_exposable(tool, self._handler_names, self._excluded_names)
            else None
        )

    def to_mcp_descriptor(self, tool: Any) -> dict[str, Any]:
        return {
            "name": tool.name,
            "description": tool.description or tool.display_name,
            "inputSchema": build_mcp_input_schema(tool.params),
            "annotations": build_tool_annotations(tool),
        }

    def list_tools(
        self,
        toolsets: tuple[str, ...] = ("core",),
        *,
        readonly: bool = False,
    ) -> list[dict[str, Any]]:
        """Return MCP tool descriptors for the requested toolset union."""
        exposable_map = {t.name: t for t in self.all_exposable_tools()}
        selected_names: list[str] = [MCP_SEARCH_TOOL_NAME]
        seen: set[str] = {MCP_SEARCH_TOOL_NAME}

        def _add(name: str) -> None:
            if name in seen:
                return
            tool = exposable_map.get(name)
            if tool is None:
                return
            if readonly and not tool.is_readonly:
                return
            seen.add(name)
            selected_names.append(name)

        for ts in toolsets:
            if ts == "core":
                for name in CORE_TOOL_NAMES:
                    if name != MCP_SEARCH_TOOL_NAME:
                        _add(name)
            elif ts == "all":
                for name in sorted(exposable_map):
                    _add(name)
            else:
                cats = TOOLSET_CATEGORIES.get(ts, frozenset())
                for name in sorted(exposable_map):
                    if exposable_map[name].category in cats:
                        _add(name)
                for extra in TOOLSET_EXTRA_TOOLS.get(ts, ()):
                    _add(extra)

        result: list[dict[str, Any]] = []
        for name in selected_names:
            if name == MCP_SEARCH_TOOL_NAME:
                result.append(_mcp_search_tool_descriptor())
            else:
                result.append(self.to_mcp_descriptor(exposable_map[name]))
        return result

    def search_tools(
        self,
        *,
        query: str = "",
        domain: str = "all",
        readonly_only: bool = False,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Dynamic tool discovery used by ``mcp_search_tools``."""
        bounded_limit = max(1, min(int(limit or 10), 30))
        toolsets = parse_toolsets(domain or "all")
        candidates = [
            item
            for item in self.list_tools(toolsets, readonly=readonly_only)
            if item["name"] != MCP_SEARCH_TOOL_NAME
        ]
        exposable_map = {t.name: t for t in self.all_exposable_tools()}
        terms = [tok.strip().lower() for tok in (query or "").replace("_", " ").split() if tok.strip()]

        scored: list[tuple[float, dict[str, Any]]] = []
        for descriptor in candidates:
            name = descriptor["name"]
            tool = exposable_map.get(name)
            if not terms:
                scored.append((1.0, descriptor))
                continue
            haystack = " ".join([
                name,
                name.replace("_", " "),
                descriptor.get("description", ""),
                tool.category if tool else "",
                " ".join(tool.keywords) if tool else "",
            ]).lower()
            score = 0.0
            for term in terms:
                if term == name.lower():
                    score += 10.0
                elif term in name.lower():
                    score += 4.0
                elif term in haystack:
                    score += 1.5
            if score > 0:
                scored.append((score, descriptor))

        scored.sort(key=lambda pair: (-pair[0], pair[1]["name"]))
        matches = [item for _, item in scored[:bounded_limit]]
        return {
            "query": query,
            "domain": domain or "all",
            "readonly_only": bool(readonly_only),
            "total_catalog_tools": len(exposable_map),
            "matched_count": len(scored),
            "returned_count": len(matches),
            "tools": matches,
            "hint": "返回的工具可直接通过 MCP tools/call 按 name 调用。",
        }

    def toolset_summary(self) -> dict[str, dict[str, Any]]:
        summary: dict[str, dict[str, Any]] = {}
        for ts in ("core", "build", "debug", "gms", "redmine", "internals", "ops", "all"):
            tools = self.list_tools((ts,))
            summary[ts] = {
                "description": TOOLSET_DESCRIPTIONS[ts],
                "tool_count": len(tools),
                "estimated_tokens": estimate_tools_tokens(tools),
            }
        return summary


def build_mcp_endpoint_url(
    base_url: str,
    *,
    toolsets: str = "core",
    readonly: bool = False,
) -> str:
    """Build the canonical Controller Streamable HTTP MCP URL."""
    origin = base_url.rstrip("/")
    parsed = parse_toolsets(toolsets)
    if parsed == ("core",):
        path = "/mcp/readonly" if readonly else "/mcp"
    else:
        slug = ",".join(parsed)
        path = f"/mcp/x/{slug}/readonly" if readonly else f"/mcp/x/{slug}"
    return f"{origin}{path}"


def build_client_config(
    base_url: str,
    *,
    client: str = "all",
    toolsets: str = "core",
    readonly: bool = False,
    token_env: str = "GMS_AGENT_TOKEN",
) -> dict[str, Any]:
    """Generate ready-to-paste Streamable HTTP MCP configs for all 8 Agents."""
    endpoint = build_mcp_endpoint_url(base_url, toolsets=toolsets, readonly=readonly)
    normalized_client = (client or "all").strip().lower()
    if normalized_client != "all" and normalized_client not in SUPPORTED_CLIENTS:
        raise ValueError(
            f"Unsupported client {client!r}. Supported: all, {', '.join(SUPPORTED_CLIENTS)}"
        )

    configs: dict[str, dict[str, Any]] = {
        "claude": {
            "client": "claude",
            "transport": "streamable-http",
            "cli_command": (
                f'claude mcp add --transport http gms-remote-test "{endpoint}" '
                f'--header "Authorization: Bearer ${{{token_env}}}"'
            ),
            "config_file": "~/.claude.json",
            "snippet": {
                "mcpServers": {
                    "gms-remote-test": {
                        "type": "http",
                        "url": endpoint,
                        "headers": {"Authorization": f"Bearer ${{{token_env}}}"},
                    }
                }
            },
        },
        "codex": {
            "client": "codex",
            "transport": "streamable-http",
            "config_file": "~/.codex/config.toml",
            "snippet_toml": (
                "[mcp_servers.gms_remote_test]\n"
                f'url = "{endpoint}"\n'
                f'bearer_token_env_var = "{token_env}"\n'
            ),
        },
        "gemini": {
            "client": "gemini",
            "transport": "streamable-http",
            "config_file": "~/.gemini/settings.json",
            "snippet": {
                "mcpServers": {
                    "gms-remote-test": {
                        "httpUrl": endpoint,
                        "headers": {"Authorization": f"Bearer ${{{token_env}}}"},
                    }
                }
            },
        },
        "agy": {
            "client": "agy",
            "transport": "streamable-http",
            "config_file": "~/.gemini/antigravity/mcp_config.json",
            "snippet": {
                "mcpServers": {
                    "gms-remote-test": {
                        "serverUrl": endpoint,
                        "headers": {"Authorization": f"Bearer ${{{token_env}}}"},
                    }
                }
            },
        },
        "kimi": {
            "client": "kimi",
            "transport": "streamable-http",
            "config_file": "~/.kimi-code/mcp.json",
            "snippet": {
                "mcpServers": {
                    "gms": {
                        "type": "http",
                        "url": endpoint,
                        "headers": {"Authorization": f"Bearer ${{{token_env}}}"},
                    }
                }
            },
        },
        "kkagent": {
            "client": "kkagent",
            "transport": "streamable-http",
            "config_file": "~/.kkagent/config.toml",
            "snippet_toml": (
                "[mcp_servers.gms]\n"
                f'url = "{endpoint}"\n'
                f'bearer_token_env_var = "{token_env}"\n'
            ),
        },
        "grok": {
            "client": "grok",
            "transport": "streamable-http",
            "config_file": "xAI Responses API tools[]",
            "snippet": {
                "type": "mcp",
                "server_label": "gms_remote_test",
                "server_url": endpoint,
                "authorization": f"Bearer ${{{token_env}}}",
            },
        },
        "deepseek": {
            "client": "deepseek",
            "transport": "streamable-http",
            "config_file": "OpenAI-compatible MCP client (Cline / Roo / Cherry Studio / OpenWebUI)",
            "snippet": {
                "mcpServers": {
                    "gms-remote-test": {
                        "type": "streamableHttp",
                        "url": endpoint,
                        "headers": {"Authorization": f"Bearer ${{{token_env}}}"},
                    }
                }
            },
        },
        "generic": {
            "client": "generic",
            "transport": "streamable-http",
            "config_file": "Standard MCP Streamable HTTP",
            "snippet": {
                "url": endpoint,
                "method": "POST",
                "headers": {
                    "Authorization": f"Bearer ${{{token_env}}}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
            },
        },
    }

    selected = configs if normalized_client == "all" else {normalized_client: configs[normalized_client]}
    return {
        "endpoint": endpoint,
        "toolsets": list(parse_toolsets(toolsets)),
        "readonly": bool(readonly),
        "protocol_versions": list(SUPPORTED_PROTOCOL_VERSIONS),
        "token_env": token_env,
        "clients": selected,
    }


mcp_catalog = McpCatalog()
