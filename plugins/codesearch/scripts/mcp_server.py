#!/usr/bin/env python3
"""Minimal stdio MCP adapter for the bundled codesearch client.

The adapter and the client it drives (scripts/codesearch.py plus
config/config.json) live inside the plugin directory, so the plugin is
self-contained. stdout is reserved for newline-delimited JSON-RPC; child
stdout/stderr is captured and returned as MCP tool content.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any


SERVER_NAME = "codesearch"


def read_package_version(manifest: Path) -> str:
    metadata = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(metadata, dict):
        raise ValueError("invalid CodeSearch package identity")
    version = metadata.get("version")
    if metadata.get("name") != SERVER_NAME or not isinstance(version, str) or not re.fullmatch(
        r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)", version
    ):
        raise ValueError("invalid CodeSearch package identity")
    return version


SERVER_VERSION = read_package_version(Path(__file__).resolve().parents[1] / "kk.plugin.json")
DEFAULT_TIMEOUT_SECONDS = 75
MAX_OUTPUT_BYTES = 1024 * 1024


def codesearch_script() -> Path:
    script = Path(__file__).resolve().parent / "codesearch.py"
    if not script.is_file():
        raise FileNotFoundError(f"bundled codesearch client is missing: {script}")
    return script


def bounded_text(data) -> str:
    """Truncate long output, keeping head and tail. Accepts str or bytes."""
    if isinstance(data, bytes):
        data = data.decode("utf-8", errors="replace")
    if len(data) <= MAX_OUTPUT_BYTES:
        return data
    head = data[: MAX_OUTPUT_BYTES // 2]
    tail = data[-MAX_OUTPUT_BYTES // 2 :]
    return (
        head
        + "\n...[output truncated by codesearch MCP adapter]...\n"
        + tail
    )


def run_codesearch(arguments: list[str]) -> tuple[str, bool]:
    """Isolate each OpenGrok request with a hard wall-clock timeout.

    In-process module.main() could block indefinitely on a slow index and
    stall the entire single-threaded MCP server, including ping and projects.
    Subprocess isolation also prevents each call from mutating sys.argv or
    module globals belonging to the JSON-RPC process.
    """
    command = [sys.executable, str(codesearch_script()), *arguments]
    try:
        completed = subprocess.run(
            command,
            cwd=os.getcwd(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=DEFAULT_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return (
            f"search timed out after {DEFAULT_TIMEOUT_SECONDS} seconds",
            True,
        )

    stdout = bounded_text(completed.stdout).strip()
    stderr = bounded_text(completed.stderr).strip()
    if completed.returncode == 0:
        return stdout or "No results", False
    detail = stderr or stdout or f"codesearch.py exited with {completed.returncode}"
    return f"search failed: {detail}", True


def search_tool(arguments: dict[str, Any]) -> tuple[str, bool]:
    keywords = str(arguments.get("keywords", "")).strip()
    if not keywords:
        return "Missing required argument: keywords", True

    command = ["search", "--keywords", keywords]
    optional_strings = (
        ("keyword_mode", "--keyword-mode"),
        ("search_field", "--search-field"),
        ("project", "--project"),
        ("type", "--type"),
        ("path", "--path"),
    )
    for key, flag in optional_strings:
        value = arguments.get(key)
        if value is not None and str(value).strip():
            command.extend([flag, str(value).strip()])

    if arguments.get("limit") is not None:
        try:
            limit = max(1, min(50, int(arguments["limit"])))
        except (TypeError, ValueError):
            return "limit must be an integer", True
        command.extend(["--limit", str(limit)])
    return run_codesearch(command)


def tools() -> list[dict[str, Any]]:
    return [
        {
            "name": "search",
            "description": (
                "Search configured remote source indexes for definitions, references, "
                "paths, or text. Results contain project-relative paths and line numbers. "
                "Prefer this over local grep for large repos. Use path (e.g. "
                "'frameworks/base/services', 'drivers/android') to narrow a previous hit "
                "to a subsystem. Wrap multi-word phrases in double quotes inside keywords."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "keywords": {
                        "type": "string",
                        "description": (
                            "One token or comma-separated tokens; wrap an exact "
                            'multi-word phrase in double quotes, e.g. "bind to service"'
                        ),
                    },
                    "keyword_mode": {
                        "type": "string",
                        "enum": ["and", "or"],
                        "default": "and",
                    },
                    "search_field": {
                        "type": "string",
                        "enum": ["smart", "def", "symbol", "path", "full"],
                        "default": "smart",
                    },
                    "project": {
                        "type": "string",
                        "description": "Optional comma-separated project names",
                    },
                    "path": {
                        "type": "string",
                        "description": (
                            "Optional path scope, AND-matched against file paths: "
                            "'frameworks/base', 'drivers/net/ethernet'. Combine with "
                            "full/def/symbol/path fields to focus on a subsystem."
                        ),
                    },
                    "type": {
                        "type": "string",
                        "enum": [
                            "c",
                            "cxx",
                            "java",
                            "kotlin",
                            "python",
                            "sh",
                            "golang",
                            "rust",
                        ],
                    },
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                },
                "required": ["keywords"],
                "additionalProperties": False,
            },
        },
        {
            "name": "projects",
            "description": "List projects available from the configured code-search service.",
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        },
    ]


def response(request_id: Any, result: Any = None, error: Any = None) -> None:
    payload: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id}
    if error is None:
        payload["result"] = result
    else:
        payload["error"] = error
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle(message: dict[str, Any]) -> None:
    method = message.get("method")
    request_id = message.get("id")
    if request_id is None:
        return

    if method == "initialize":
        requested = message.get("params", {}).get("protocolVersion")
        response(
            request_id,
            {
                "protocolVersion": requested or "2024-11-05",
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        )
        return
    if method == "ping":
        response(request_id, {})
        return
    if method == "tools/list":
        response(request_id, {"tools": tools()})
        return
    if method == "tools/call":
        params = message.get("params") or {}
        name = params.get("name")
        arguments = params.get("arguments") or {}
        try:
            if name == "search":
                text, is_error = search_tool(arguments)
            elif name == "projects":
                text, is_error = run_codesearch(["list_projects"])
            else:
                response(
                    request_id,
                    error={"code": -32601, "message": f"Unknown tool: {name}"},
                )
                return
            response(
                request_id,
                {
                    "content": [{"type": "text", "text": text}],
                    "isError": is_error,
                },
            )
        except Exception as error:  # MCP boundary: convert failures to tool errors.
            response(
                request_id,
                {
                    "content": [{"type": "text", "text": f"search failed: {error}"}],
                    "isError": True,
                },
            )
        return
    response(
        request_id,
        error={"code": -32601, "message": f"Method not found: {method}"},
    )


def main() -> None:
    for line in sys.stdin:
        try:
            message = json.loads(line)
            if isinstance(message, dict):
                handle(message)
        except Exception as error:
            print(f"codesearch MCP protocol error: {error}", file=sys.stderr)


if __name__ == "__main__":
    main()
