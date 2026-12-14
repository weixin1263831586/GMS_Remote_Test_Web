#!/usr/bin/env python3
"""MCP discovery must answer the same questions as the CLI dispatcher.

`gms_rt_commands` and `gms_rt_describe` are the Agent-facing view of the
installed command registry. These tests pin the two properties that make
discovery trustworthy: one shared matching/identity rule with
`gms-rt-system-commands --group/--query` and `gms-rt-system-command-describe`,
and a compact inventory that never inlines typed input schemas.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path


_TEST_DIR = Path(__file__).resolve().parent
_AGENT_PKG = _TEST_DIR.parent
if (_AGENT_PKG / "runtime" / "mcp_server.py").is_file():
    RUNTIME_DIR = _AGENT_PKG / "runtime"
else:  # generated-plugin copy
    RUNTIME_DIR = _TEST_DIR.parent / "scripts"

sys.path.insert(0, str(RUNTIME_DIR))

import mcp_server  # noqa: E402


def _reset_catalog_cache() -> None:
    mcp_server._CATALOG_CACHE["loaded_at"] = 0.0
    mcp_server._CATALOG_CACHE["commands"] = None
    mcp_server._CATALOG_CACHE["registry_stamp"] = None


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        _reset_catalog_cache()
        self.addCleanup(_reset_catalog_cache)
        self._original_cli = mcp_server.cli_script
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cli_path = Path(self._tmp.name) / "gms-remote-test.sh"
        self._write_catalog_stub()

    def tearDown(self):
        mcp_server.cli_script = self._original_cli

    def _write_catalog_stub(self) -> None:
        envelope = json.dumps({
            "ok": True,
            "command": "gms-rt-system-commands",
            "exit_code": 0,
            "data": {
                "commands": [
                    {
                        "name": "gms-rt-devices-list",
                        "mode": "read_only",
                        "usage": "gms-rt-devices-list",
                        "summary": "List devices",
                        "category": "devices",
                        "requires_elevation": False,
                        "agent_safe_unattended": True,
                    },
                    {
                        "name": "gms-rt-burn-firmware",
                        "mode": "mutating",
                        "usage": "gms-rt-burn-firmware <fw> <dev>",
                        "summary": "Burn firmware",
                        "category": "burn",
                        "requires_elevation": True,
                        "agent_safe_unattended": False,
                    },
                ]
            },
        })
        self.cli_path.write_text(
            f"#!/bin/bash\ncat <<'EOJ'\n{envelope}\nEOJ\n", encoding="utf-8"
        )
        self.cli_path.chmod(0o755)
        mcp_server.cli_script = lambda: self.cli_path
        mcp_server._load_catalog(force=True)

    def test_module_uses_the_shared_identity_helper(self):
        # normalize_command is a view of cli_inventory, not a second parser.
        for spelling in ("devices-list", "gms-rt-devices-list", "rt-devices-list",
                         "gms_rt_devices_list"):
            with self.subTest(spelling=spelling):
                self.assertEqual(
                    mcp_server.normalize_command(spelling), "gms-rt-devices-list"
                )
                self.assertEqual(
                    mcp_server.cli_inventory.canonical_command_name(spelling),
                    "gms-rt-devices-list",
                )

    def test_describe_tool_serves_from_catalog(self):
        text, is_error = mcp_server.describe_tool({"command": "burn-firmware"})
        self.assertFalse(is_error)
        self.assertEqual(json.loads(text)["name"], "gms-rt-burn-firmware")

    def test_describe_tool_matches_the_cli_spelling_rules(self):
        expected, _is_error = mcp_server.describe_tool(
            {"command": "gms-rt-devices-list"}
        )
        for spelling in ("devices-list", "rt-devices-list", "  DEVICES-LIST "):
            with self.subTest(spelling=spelling):
                text, is_error = mcp_server.describe_tool({"command": spelling})
                self.assertFalse(is_error)
                self.assertEqual(text, expected)

    def test_describe_tool_keeps_the_mcp_tool_namespace_separate(self):
        # gms_rt_* names are MCP tool identifiers, never CLI spellings: an
        # invisible tool must not fall back to the CLI catalog.
        text, is_error = mcp_server.describe_tool({"command": "gms_rt_devices_list"})
        self.assertTrue(is_error)
        self.assertIn("unknown tool", text)

    def test_describe_tool_fails_closed_on_a_non_command_name(self):
        text, is_error = mcp_server.describe_tool({"command": "devices-list;id"})
        self.assertTrue(is_error)
        self.assertIn("invalid command name", text)

    def test_commands_tool_selects_with_the_shared_inventory_rules(self):
        catalog = mcp_server._load_catalog()
        for arguments in (
            {"group": "burn"},
            {"group": "dev"},
            {"query": "devices list"},
            {"group": "devices", "query": "list"},
        ):
            with self.subTest(arguments=arguments):
                text, is_error = mcp_server.commands_tool(dict(arguments))
                self.assertFalse(is_error)
                expected = {
                    entry["name"]
                    for entry in mcp_server.cli_inventory.matching_commands(
                        [catalog[name] for name in sorted(catalog)],
                        group=arguments.get("group", ""),
                        query=arguments.get("query", ""),
                    )
                }
                rendered = {
                    line.split(" | ")[0]
                    for line in text.splitlines()
                    if not line.startswith("#")
                }
                self.assertEqual(rendered, expected)

    def test_commands_tool_rejects_a_malformed_filter(self):
        text, is_error = mcp_server.commands_tool({"group": ["devices"]})
        self.assertTrue(is_error)
        self.assertIn("invalid command filter", text)

    def test_commands_tool_catalog_stays_compact_without_typed_schemas(self):
        text, is_error = mcp_server.commands_tool({})
        self.assertFalse(is_error)
        lines = text.splitlines()
        self.assertEqual(len(lines), 3)  # header + two commands
        self.assertNotIn("inputSchema", text)
        self.assertNotIn('"type"', text)
        for line in lines[1:]:
            self.assertIn(line.count(" | "), (2, 3), line)


if __name__ == "__main__":
    unittest.main()
