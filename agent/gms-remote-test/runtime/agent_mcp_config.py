#!/usr/bin/env python3
"""Desired-state reconciler for agent MCP registrations.

Historically the installer treated an existing registration as done: if
``mcp_servers.gms`` was present it skipped, so a migrated Controller URL, a
rotated CA bundle or a new token path kept serving the OLD configuration
forever. This module is a real reconciler:

  * parse the existing client config,
  * if invalid → FAIL (back up the file first, never silently overwrite),
  * if a gms block exists → compare it to the desired state and update only
    the gms block (user's other MCP servers stay untouched),
  * if absent → insert it.

Used by scripts/install.sh and by the `gms-agent` installer CLI.
"""
from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path
from typing import Any


DESIRED_ENV_KEYS = (
    "GMS_REMOTE_TEST_SERVER",
    "GMS_RT_PROFILE",
    "GMS_AGENT_CLIENT",
    "GMS_AUTH_TOKEN_FILE",
    "GMS_AGENT_AUTH_MODE",
    "GMS_CURL_CA_CERT",
)

SUPPORTED_CLIENTS: tuple[str, ...] = (
    "codex",
    "kimi",
    "kkagent",
    "claude",
    "gemini",
    "agy",
    "grok",
    "deepseek",
    "generic",
)


class ReconcileError(RuntimeError):
    """The client config exists but cannot be parsed — never overwrite it."""


def _backup(path: Path) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(f"{path.name}.bak.{stamp}")
    backup.write_bytes(path.read_bytes())
    return backup


def _desired_env(
    server_url: str, profile: str, token_file: str, ca_cert: str, client: str = ""
) -> dict[str, str]:
    env = {
        "GMS_REMOTE_TEST_SERVER": server_url,
        "GMS_RT_PROFILE": profile,
        # The registered client identity is authoritative for profile selection.
        "GMS_AGENT_CLIENT": client,
        "GMS_AUTH_TOKEN_FILE": token_file,
        # 注册进客户端配置的 MCP 环境必须显式声明
        # service-token 模式——否则 mcp_server.py 会注册密码登录/提权/
        # 自助审批工具，重新打开高危边界。
        "GMS_AGENT_AUTH_MODE": "service-token",
    }
    if ca_cert:
        env["GMS_CURL_CA_CERT"] = ca_cert
    return {k: v for k, v in env.items() if v}


def _desired_block(mcp_server_path: str, env: dict[str, str]) -> dict[str, Any]:
    return {"command": "python3", "args": [mcp_server_path], "env": env}


def reconcile_json_mcp_servers(
    config_path: str | Path,
    mcp_server_path: str,
    server_url: str,
    profile: str,
    token_file: str,
    ca_cert: str = "",
    *,
    client: str = "kimi",
    server_key: str = "gms",
) -> str:
    """Reconcile a JSON ``mcpServers.<server_key>`` block (Kimi/Claude/Gemini/AGY)."""
    path = Path(config_path).expanduser()
    env = _desired_env(server_url, profile, token_file, ca_cert, client)
    desired = _desired_block(mcp_server_path, env)

    config: dict[str, Any] = {}
    existed = path.exists()
    if existed:
        try:
            parsed = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("top level is not an object")
            config = parsed
        except (ValueError, OSError) as error:
            # A single comma error must never let the installer
            # rewrite the user's whole mcp.json down to only-GMS.
            backup = _backup(path)
            raise ReconcileError(
                f"{path} 无法解析（{error}）。已备份到 {backup}；"
                "请修复或删除该文件后重新安装。安装器拒绝覆盖损坏的用户配置。"
            ) from error

    servers = config.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ReconcileError(f"{path} 的 mcpServers 不是对象；拒绝修改。")

    action = "registered"
    if server_key in servers:
        if servers[server_key] == desired:
            return f"unchanged: {path}"
        action = "updated"
    servers[server_key] = desired

    path.parent.mkdir(parents=True, exist_ok=True)
    if existed:
        _backup(path)
    path.write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return f"{action}: {path}"


def reconcile_kimi(
    config_path: str | Path,
    mcp_server_path: str,
    server_url: str,
    profile: str,
    token_file: str,
    ca_cert: str = "",
    client: str = "kimi",
) -> str:
    """Reconcile ~/.kimi-code/mcp.json. Returns a human-readable action."""
    return reconcile_json_mcp_servers(
        config_path,
        mcp_server_path,
        server_url,
        profile,
        token_file,
        ca_cert,
        client=client,
        server_key="gms",
    )


def reconcile_claude(
    config_path: str | Path,
    mcp_server_path: str,
    server_url: str,
    profile: str,
    token_file: str,
    ca_cert: str = "",
    client: str = "claude",
) -> str:
    """Reconcile Claude Code's ``mcpServers.gms-remote-test`` JSON block."""
    return reconcile_json_mcp_servers(
        config_path,
        mcp_server_path,
        server_url,
        profile,
        token_file,
        ca_cert,
        client=client,
        server_key="gms-remote-test",
    )


def reconcile_gemini(
    config_path: str | Path,
    mcp_server_path: str,
    server_url: str,
    profile: str,
    token_file: str,
    ca_cert: str = "",
    client: str = "gemini",
) -> str:
    """Reconcile Gemini CLI's ``~/.gemini/settings.json`` ``mcpServers`` block."""
    return reconcile_json_mcp_servers(
        config_path,
        mcp_server_path,
        server_url,
        profile,
        token_file,
        ca_cert,
        client=client,
        server_key="gms-remote-test",
    )


def reconcile_agy(
    config_path: str | Path,
    mcp_server_path: str,
    server_url: str,
    profile: str,
    token_file: str,
    ca_cert: str = "",
    client: str = "agy",
) -> str:
    """Reconcile AGY/Antigravity's ``mcpServers.gms-remote-test`` JSON block."""
    return reconcile_json_mcp_servers(
        config_path,
        mcp_server_path,
        server_url,
        profile,
        token_file,
        ca_cert,
        client=client,
        server_key="gms-remote-test",
    )


def _reconcile_toml(
    config_path: str | Path,
    mcp_server_path: str,
    server_url: str,
    profile: str,
    token_file: str,
    ca_cert: str,
    *,
    table_name: str,
    client: str,
) -> str:
    """Reconcile one client-owned ``[mcp_servers.*]`` TOML table.

    TOML is edited with a targeted block replace: everything between the
    selected table header and the next unrelated ``[`` header (or EOF) is
    regenerated from the desired state; the rest of the file is preserved
    byte-for-byte.
    """
    path = Path(config_path).expanduser()
    env = _desired_env(server_url, profile, token_file, ca_cert, client)

    def toml_str(value: str) -> str:
        escaped = (
            value.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\t", "\\t")
            .replace("\n", "\\n")
        )
        return f'"{escaped}"'

    lines = [
        f"[mcp_servers.{table_name}]",
        'command = "python3"',
        f"args = [{toml_str(mcp_server_path)}]",
        "",
        f"[mcp_servers.{table_name}.env]",
    ]
    for key in DESIRED_ENV_KEYS:
        if key in env:
            lines.append(f"{key} = {toml_str(env[key])}")
    desired_block = "\n".join(lines) + "\n"

    text = path.read_text(encoding="utf-8") if path.exists() else ""
    marker = f"[mcp_servers.{table_name}]"
    table_prefix = f"[mcp_servers.{table_name}"
    if marker in text:
        start = text.index(marker)
        # The block runs to the next TOML section header (a line starting
        # with '[') or EOF. Scan line-wise so nested "[mcp_servers...env]"
        # lines inside the block are not mistaken for the boundary — only a
        # header that is NOT part of this gms table ends the block.
        next_section = len(text)
        for match in re.finditer(r"^(\[.+)\]$", text[start + 1:], flags=re.M):
            header = match.group(1)
            if header == table_prefix or header.startswith(table_prefix + "."):
                continue
            next_section = start + 1 + match.start()
            break
        existing_block = text[start:next_section]
        if existing_block.strip() + "\n" == desired_block:
            return f"unchanged: {path}"
        new_text = text[:start] + desired_block + text[next_section:]
        action = "updated"
    else:
        new_text = (text + ("\n" if text and not text.endswith("\n") else "")) + "\n" + desired_block
        action = "registered"

    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        _backup(path)
    path.write_text(new_text, encoding="utf-8")
    return f"{action}: {path}"


def reconcile_codex(
    config_path: str | Path,
    mcp_server_path: str,
    server_url: str,
    profile: str,
    token_file: str,
    ca_cert: str = "",
    client: str = "codex",
) -> str:
    """Reconcile Codex's ``[mcp_servers.gms_remote_test]`` table."""

    return _reconcile_toml(
        config_path,
        mcp_server_path,
        server_url,
        profile,
        token_file,
        ca_cert,
        table_name="gms_remote_test",
        client=client,
    )


def reconcile_kkagent(
    config_path: str | Path,
    mcp_server_path: str,
    server_url: str,
    profile: str,
    token_file: str,
    ca_cert: str = "",
    client: str = "kkagent",
) -> str:
    """Reconcile kkagent's ``[mcp_servers.gms]`` table."""

    return _reconcile_toml(
        config_path,
        mcp_server_path,
        server_url,
        profile,
        token_file,
        ca_cert,
        table_name="gms",
        client=client,
    )


VALID_TOOLSETS: frozenset[str] = frozenset(
    {"core", "build", "debug", "gms", "redmine", "internals", "ops", "all"}
)


def _mcp_http_url(server_url: str, toolsets: str = "core", readonly: bool = False) -> str:
    origin = server_url.rstrip("/")
    parts = [part.strip().lower() for part in (toolsets or "core").split(",") if part.strip()]
    if not parts:
        parts = ["core"]
    deduped: list[str] = []
    for part in parts:
        if part not in VALID_TOOLSETS:
            raise ValueError(
                f"Unknown toolset {part!r}. Valid toolsets: {', '.join(sorted(VALID_TOOLSETS))}"
            )
        if part not in deduped:
            deduped.append(part)
    if deduped == ["core"]:
        path = "/mcp/readonly" if readonly else "/mcp"
    else:
        slug = ",".join(deduped)
        path = f"/mcp/x/{slug}/readonly" if readonly else f"/mcp/x/{slug}"
    return f"{origin}{path}"


def render_client_config(
    client: str,
    server_url: str,
    *,
    transport: str = "http",
    toolsets: str = "core",
    readonly: bool = False,
    token_env: str = "GMS_AGENT_TOKEN",
    mcp_server_path: str = "",
    profile: str = "",
    token_file: str = "",
    ca_cert: str = "",
) -> dict[str, Any]:
    """Render ready-to-paste MCP config for any of the 8 supported Agents + generic."""
    normalized = (client or "").strip().lower()
    if normalized not in SUPPORTED_CLIENTS:
        raise ValueError(
            f"Unsupported client {client!r}. Supported: {', '.join(SUPPORTED_CLIENTS)}"
        )
    mode = (transport or "http").strip().lower()
    if mode not in {"http", "stdio"}:
        raise ValueError(f"Unsupported transport {transport!r}. Expected 'http' or 'stdio'.")

    if mode == "stdio":
        env = _desired_env(server_url, profile, token_file, ca_cert, normalized)
        block = _desired_block(mcp_server_path or "mcp_launcher.py", env)
        if normalized in {"codex", "kkagent"}:
            table = "gms_remote_test" if normalized == "codex" else "gms"
            env_lines = "\n".join(f'{k} = "{v}"' for k, v in env.items())
            return {
                "client": normalized,
                "transport": "stdio",
                "config_file": "~/.codex/config.toml" if normalized == "codex" else "~/.kkagent/config.toml",
                "snippet_toml": (
                    f"[mcp_servers.{table}]\n"
                    f'command = "python3"\n'
                    f'args = ["{block["args"][0]}"]\n\n'
                    f"[mcp_servers.{table}.env]\n"
                    f"{env_lines}\n"
                ),
            }
        server_key = "gms" if normalized == "kimi" else "gms-remote-test"
        return {
            "client": normalized,
            "transport": "stdio",
            "snippet": {"mcpServers": {server_key: block}},
        }

    endpoint = _mcp_http_url(server_url, toolsets=toolsets, readonly=readonly)
    if normalized == "claude":
        return {
            "client": "claude",
            "transport": "streamable-http",
            "endpoint": endpoint,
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
        }
    if normalized in {"codex", "kkagent"}:
        table = "gms_remote_test" if normalized == "codex" else "gms"
        cfg_file = "~/.codex/config.toml" if normalized == "codex" else "~/.kkagent/config.toml"
        return {
            "client": normalized,
            "transport": "streamable-http",
            "endpoint": endpoint,
            "config_file": cfg_file,
            "snippet_toml": (
                f"[mcp_servers.{table}]\n"
                f'url = "{endpoint}"\n'
                f'bearer_token_env_var = "{token_env}"\n'
            ),
        }
    if normalized == "gemini":
        return {
            "client": "gemini",
            "transport": "streamable-http",
            "endpoint": endpoint,
            "config_file": "~/.gemini/settings.json",
            "snippet": {
                "mcpServers": {
                    "gms-remote-test": {
                        "httpUrl": endpoint,
                        "headers": {"Authorization": f"Bearer ${{{token_env}}}"},
                    }
                }
            },
        }
    if normalized == "agy":
        return {
            "client": "agy",
            "transport": "streamable-http",
            "endpoint": endpoint,
            "config_file": "~/.gemini/antigravity/mcp_config.json",
            "snippet": {
                "mcpServers": {
                    "gms-remote-test": {
                        "serverUrl": endpoint,
                        "headers": {"Authorization": f"Bearer ${{{token_env}}}"},
                    }
                }
            },
        }
    if normalized == "kimi":
        return {
            "client": "kimi",
            "transport": "streamable-http",
            "endpoint": endpoint,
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
        }
    if normalized == "grok":
        return {
            "client": "grok",
            "transport": "streamable-http",
            "endpoint": endpoint,
            "config_file": "xAI Responses API tools[]",
            "snippet": {
                "type": "mcp",
                "server_label": "gms_remote_test",
                "server_url": endpoint,
                "authorization": f"Bearer ${{{token_env}}}",
            },
        }
    if normalized == "deepseek":
        return {
            "client": "deepseek",
            "transport": "streamable-http",
            "endpoint": endpoint,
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
        }
    return {
        "client": "generic",
        "transport": "streamable-http",
        "endpoint": endpoint,
        "snippet": {
            "url": endpoint,
            "method": "POST",
            "headers": {
                "Authorization": f"Bearer ${{{token_env}}}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        },
    }


def main() -> int:
    # Thin CLI wrapper: agent_mcp_config.py <client> <config> <mcp_server>
    #                    <server_url> <profile> <token_file> [ca_cert]
    if len(sys.argv) < 7:
        print(
            "usage: agent_mcp_config.py codex|kimi|kkagent|claude|gemini|agy CONFIG MCP_SERVER SERVER_URL "
            "PROFILE TOKEN_FILE [CA_CERT]",
            file=sys.stderr,
        )
        return 2
    client, config, mcp_server, server_url, profile, token_file = sys.argv[1:7]
    ca_cert = sys.argv[7] if len(sys.argv) > 7 else ""
    reconcilers = {
        "kimi": reconcile_kimi,
        "codex": reconcile_codex,
        "kkagent": reconcile_kkagent,
        "claude": reconcile_claude,
        "gemini": reconcile_gemini,
        "agy": reconcile_agy,
    }
    fn = reconcilers.get(client)
    if fn is None:
        print(f"unknown client: {client}", file=sys.stderr)
        return 2
    try:
        print(fn(config, mcp_server, server_url, profile, token_file, ca_cert, client))
    except ReconcileError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
