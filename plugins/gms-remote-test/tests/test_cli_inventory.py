"""Command discovery must work on Python 3.8 and modular runtime payloads.

The module also owns command identity and registry matching for both the CLI
dispatcher and the MCP adapter, so these tests pin the accepted spellings and
the fail-closed behavior of malformed catalog content.
"""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


PACKAGE_ROOT = Path(__file__).resolve().parents[1]
RUNTIME = PACKAGE_ROOT / ("runtime" if (PACKAGE_ROOT / "runtime").is_dir() else "scripts")
MODULE = RUNTIME / "gms_agent" / "cli_inventory.py"
REGISTRY = RUNTIME / "cli" / "command-registry.json"

sys.path.insert(0, str(RUNTIME))
from gms_agent import cli_inventory  # noqa: E402


def _registry() -> list:
    return json.loads(REGISTRY.read_text(encoding="utf-8"))


class TestCliInventory(unittest.TestCase):
    def test_capability_metadata_comes_from_registered_commands(self):
        registry = cli_inventory.load_tool_registry(REGISTRY)
        routes, groups = registry.routes, registry.toolsets
        self.assertEqual([tool["name"] for tool in registry.tools][:4], [
            "gms_rt_context", "gms_rt_run", "gms_rt_commands", "gms_rt_describe",
        ])
        self.assertEqual(routes["gms-rt-jobs-status"], ("GET", "/cluster/jobs/{job_id}"))
        self.assertEqual(groups["gms_rt_shell"], {"device_evidence"})
        self.assertEqual(groups["gms_rt_shell_exec"], {"admin"})
        self.assertEqual(groups["gms_rt_apk_deployment_status"], {"core", "admin"})

    def test_capability_metadata_rejects_unsafe_route_and_missing_group(self):
        with tempfile.TemporaryDirectory() as directory:
            registry = Path(directory) / "command-registry.json"
            registry.with_name(cli_inventory.TOOL_SCHEMA_SHARD).write_text(json.dumps([
                {"name": "gms_rt_test_start", "description": "Start tests",
                 "inputSchema": {"type": "object", "properties": {}}, "handler": "test_start_tool"},
            ]), encoding="utf-8")
            entry = {
                "name": "gms-rt-test-start",
                "mode": "mutating",
                "agent_safe_unattended": False,
                "mcp_tools": ["gms_rt_test_start"],
                "mcp_toolsets": {"gms_rt_test_start": ["test"]},
                "sdk_route": {"method": "GET", "endpoint": "/test/start"},
            }
            registry.write_text(json.dumps([entry]), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "unsafe SDK route"):
                cli_inventory.load_tool_registry(registry)
            entry.pop("sdk_route")
            entry["mcp_toolsets"] = {}
            registry.write_text(json.dumps([entry]), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "tool groups"):
                cli_inventory.load_tool_registry(registry)


    def test_canonical_catalog_rejects_duplicate_identity_and_non_boolean_risk_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "command-registry.json"
            command = {"name": "gms-rt-example", "human_session_required": True}
            for entries in ([command, command], [{**command, "human_session_required": "false"}]):
                path.write_text(json.dumps(entries), encoding="utf-8")
                with self.assertRaises(ValueError):
                    cli_inventory.load_command_registry(path)
            path.write_text(json.dumps([command]), encoding="utf-8")
            self.assertEqual(cli_inventory.load_command_registry(path), [command])

    def test_native_schema_rejects_invalid_required_parameters_and_groups(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "command-registry.json"
            path.write_text("[]", encoding="utf-8")
            shard = path.with_name(cli_inventory.TOOL_SCHEMA_SHARD)
            record = {
                "name": "gms_rt_run", "description": "Run", "handler": "run_tool",
                "native": True, "toolsets": ["core"],
                "inputSchema": {"type": "object", "properties": {"command": {"type": "string"}},
                                "required": ["command"]},
            }
            for invalid in (
                {**record, "toolsets": ["typo"]},
                {**record, "inputSchema": {**record["inputSchema"], "required": ["missing"]}},
                {**record, "inputSchema": {**record["inputSchema"], "required": ["command", "command"]}},
            ):
                shard.write_text(json.dumps([invalid]), encoding="utf-8")
                with self.assertRaises(ValueError):
                    cli_inventory.load_tool_registry(path)


    def load_with_legacy_set(self):
        # Python 3.8's builtin set cannot be subscripted in an annotation.
        # object has the same restriction, even on newer test interpreters.
        namespace = {"set": object}
        exec(compile(MODULE.read_text(), str(MODULE), "exec", dont_inherit=True), namespace)
        return namespace["cli_command_names"]

    def test_python38_import_and_modular_discovery(self):
        discover = self.load_with_legacy_set()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cli = root / "gms-remote-test.sh"
            (root / "cli").mkdir()
            cli.write_text('source "$_gms_runtime_dir/cli/system.sh" || exit 7\n')
            (root / "cli" / "system.sh").write_text(
                "gms-rt-system-selfcheck() { :; }\n"
                "gms-rt-system-health() { :; }\n"
            )
            self.assertEqual(discover(cli), {
                "gms-rt-system-selfcheck", "gms-rt-system-health",
            })

    def test_shipped_runtime_discovers_client_commands(self):
        discover = self.load_with_legacy_set()
        commands = discover(RUNTIME / "gms-remote-test.sh")
        self.assertTrue({
            "gms-rt-system-selfcheck", "gms-rt-devices-diag",
            "gms-rt-agent-enroll", "gms-rt-system-update",
        }.issubset(commands))

    def test_accepted_spellings_map_to_one_canonical_name(self):
        canonical = cli_inventory.canonical_command_name
        for spelling in ("gms-rt-devices-list", "devices-list", "rt-devices-list",
                         "gms_rt_devices_list", "  DEVICES-LIST "):
            with self.subTest(spelling=spelling):
                self.assertEqual(canonical(spelling), "gms-rt-devices-list")

    def test_unsafe_or_empty_names_are_rejected(self):
        canonical = cli_inventory.canonical_command_name
        for spelling in ("", "   ", "gms-rt-", "devices list", "devices-list;id",
                         "devices-list$(id)", "gms-rt-devices-list\nrm", None,
                         ["devices-list"]):
            with self.subTest(spelling=spelling):
                self.assertIsNone(canonical(spelling))

    def test_group_filter_keeps_family_prefixes(self):
        matched = cli_inventory.matching_commands(_registry(), group="devices")
        self.assertTrue(matched)
        self.assertTrue(all(
            "devices" in entry["name"] or "devices" in entry["category"].casefold()
            for entry in matched
        ))
        self.assertIn("gms-rt-devices-list", {entry["name"] for entry in matched})

    def test_query_requires_every_term(self):
        registry = _registry()
        both = cli_inventory.matching_commands(registry, query="auth login")
        self.assertTrue(both)
        self.assertTrue(all(
            "auth" in (entry["name"] + entry.get("summary", "")).casefold()
            and "login" in (entry["name"] + entry.get("summary", "")).casefold()
            for entry in both
        ))
        self.assertEqual(
            cli_inventory.matching_commands(registry, query="devices zzzznotaterm"), []
        )

    def test_registry_metadata_participates_in_matching(self):
        entries = [{
            "name": "gms-rt-example", "category": "example", "summary": "Needle summary",
            "usage": "gms-rt-example --flag", "mcp_tools": ["gms_rt_example_tool"],
        }]
        for query in ("needle", "--flag", "example tool", "example"):
            with self.subTest(query=query):
                self.assertEqual(len(cli_inventory.matching_commands(entries, query=query)), 1)

    def test_malformed_content_fails_closed(self):
        malformed = (
            "not-a-list",
            [{"name": "gms-rt-example", "category": 3}],
            [{"name": "gms-rt-example", "mcp_tools": "gms_rt_example"}],
            [{"name": "gms-rt-example", "usage": 5}],
            [{"name": "gms-rt-example", "summary": ["x"]}],
            [{"summary": "no name"}],
            [None],
        )
        for catalog in malformed:
            with self.subTest(catalog=catalog), self.assertRaises(ValueError):
                cli_inventory.matching_commands(catalog)
        with self.assertRaises(ValueError):
            cli_inventory.matching_commands(_registry(), group=["devices"])
        with self.assertRaises(ValueError):
            cli_inventory.filter_catalog({"commands": "not-a-list"})
        with self.assertRaises(ValueError):
            cli_inventory.filter_catalog([])

    def test_filter_catalog_preserves_the_envelope(self):
        catalog = {"schema_version": 3, "cli_version": "test", "commands": _registry()}
        filtered = cli_inventory.filter_catalog(catalog, group="system")
        self.assertEqual(filtered["schema_version"], 3)
        self.assertEqual(filtered["cli_version"], "test")
        self.assertTrue(filtered["commands"])
        self.assertTrue(all(
            entry["name"].startswith("gms-rt-system-") for entry in filtered["commands"]
        ))
        # Filtering never mutates the source catalog.
        self.assertEqual(len(catalog["commands"]), len(_registry()))

    def test_script_entry_points_exit_codes(self):
        resolve = [sys.executable, str(MODULE), "--canonical-name"]
        self.assertEqual(
            subprocess.run([*resolve, "devices-list"], capture_output=True, text=True).stdout.strip(),
            "gms-rt-devices-list",
        )
        self.assertEqual(subprocess.run([*resolve, "bad name"], capture_output=True).returncode, 1)
        self.assertEqual(subprocess.run([*resolve], capture_output=True).returncode, 2)
        broken = subprocess.run(
            [sys.executable, str(MODULE), "devices", ""],
            input="not-a-list", capture_output=True, text=True,
        )
        self.assertEqual(broken.returncode, 1)
        self.assertIn("filter failed", broken.stderr)
        filtered = subprocess.run(
            [sys.executable, str(MODULE), "system", ""],
            input=json.dumps({"schema_version": 3, "commands": _registry()}),
            capture_output=True, text=True,
        )
        self.assertEqual(filtered.returncode, 0, filtered.stderr)
        self.assertTrue(json.loads(filtered.stdout)["commands"])


if __name__ == "__main__":
    unittest.main()
