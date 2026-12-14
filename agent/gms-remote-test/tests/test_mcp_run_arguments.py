"""MCP argument schemas, cached-client interoperability and routing fences."""

import io
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import pytest


ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / ("runtime" if (ROOT / "runtime").is_dir() else "scripts")
sys.path.insert(0, str(RUNTIME))
import mcp_server as server  # noqa: E402


@pytest.fixture
def runner(monkeypatch):
    entries = json.loads((RUNTIME / "cli" / "command-registry.json").read_text())
    catalog = {entry["name"]: entry for entry in entries}
    monkeypatch.setattr(server, "_load_catalog", lambda *_, **__: catalog)
    run = Mock(return_value=('{"ok":true}', False))
    monkeypatch.setattr(server, "run_cli", run)
    return run


def test_generic_runner_schema_declares_string_array():
    tool = next(t for t in server._all_tools() if t["name"] == "gms_rt_run")
    schema = tool["inputSchema"]["properties"]["args"]
    assert schema["type"] == "array"
    assert schema["items"] == {"type": "string"}
    assert "shell-like" not in schema["description"]


def test_mcp_tool_arguments_all_declare_a_type_for_clients():
    for tool in server._all_tools():
        for name, schema in tool["inputSchema"].get("properties", {}).items():
            assert any(key in schema for key in ("type", "anyOf", "oneOf", "$ref")), (tool["name"], name)
    logcat = next(t for t in server._all_tools() if t["name"] == "gms_rt_logcat")
    assert logcat["inputSchema"]["properties"]["args"]["anyOf"] == [
        {"type": "array", "items": {"type": "string"}}, {"type": "string"},
    ]


@pytest.mark.parametrize("encoded", [False, True])
def test_real_jsonrpc_call_accepts_array_and_legacy_encoded_array(runner, encoded):
    args = ["task-1", "package/Source with spaces.java"]
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "gms_rt_run", "arguments": {
            "command": "apk-source-read", "args": json.dumps(args) if encoded else args,
        },
    }}
    output = io.StringIO()
    with patch("sys.stdin", io.StringIO(json.dumps(message) + "\n")), patch("sys.stdout", output):
        server.main()
    assert json.loads(output.getvalue())["result"]["isError"] is False
    # Optional None-valued kwargs may be omitted by the stdio adapter, while
    # the executed CLI argv and timeout semantics must remain unchanged.
    runner.assert_called_once()
    assert runner.call_args.args == ("apk-source-read", args)
    assert runner.call_args.kwargs.get("stdin_text") is None
    assert runner.call_args.kwargs.get("timeout") is None


@pytest.mark.parametrize("args", [
    "", "2026.10.13_17.21.15.621_7814", "[", '"text"', '{"0":"value"}',
    "null", "true", '"[\\"value\\"]"', ["value", 1], [["value"]], 1, {},
])
def test_invalid_argument_shapes_never_execute(runner, args):
    text, error = server.run_tool({"command": "apk-source-read", "args": args})
    assert error is True and "args must be an array of strings" in text
    assert '"args": [' in text
    runner.assert_not_called()


@pytest.mark.parametrize("encoded", [False, True])
@pytest.mark.parametrize("flag", [
    "--server", "--ca-cert", "--insecure", "--profile", "--token", "--password-stdin",
])
@pytest.mark.parametrize("inline", [False, True])
def test_legacy_decoding_cannot_bypass_transport_or_credential_fences(runner, encoded, flag, inline):
    args = [flag + "=value"] if inline else [flag, "value"]
    text, error = server.run_tool({
        "command": "apk-source-read", "args": json.dumps(args) if encoded else args,
    })
    assert error is True and "cannot override" in text
    runner.assert_not_called()


@pytest.mark.parametrize("encoded", [False, True])
def test_legacy_decoding_does_not_allow_mutating_commands(runner, encoded):
    args = ["report-id"]
    text, error = server.run_tool({
        "command": "reports-delete", "args": json.dumps(args) if encoded else args,
    })
    assert error is True and "not agent-safe" in text
    runner.assert_not_called()


class SdkDispatchBoundaryTests(unittest.TestCase):
    def test_controller_failure_is_not_retried_via_cli(self):
        from gms_agent.client import GmsApiError

        for status, exit_code in ((401, 3), (403, 4), (409, 5), (503, 6), (0, 6)):
            with self.subTest(status=status), patch.object(server, "_sdk_client") as sdk, \
                    patch.object(server, "_fresh_token_file_env", return_value={}), \
                    patch.object(server.subprocess, "run") as cli:
                sdk.request.side_effect = GmsApiError("request rejected", exit_code, status)
                text, error = server.run_cli("devices-list")
                self.assertTrue(error)
                self.assertEqual(json.loads(text)["exit_code"], exit_code)
                sdk.request.assert_called_once()
                cli.assert_not_called()

    def test_unexpected_sdk_failure_is_not_retried(self):
        with patch.object(server, "_sdk_client") as sdk, \
                patch.object(server, "_fresh_token_file_env", return_value={}), \
                patch.object(server.subprocess, "run") as cli:
            sdk.request.side_effect = RuntimeError("transport failure")
            text, error = server.run_cli("jobs-status", ["job"])
            self.assertTrue(error)
            self.assertEqual(json.loads(text)["exit_code"], 7)
            cli.assert_not_called()

    def test_unmapped_arguments_use_authoritative_cli_parser(self):
        with patch.object(server, "_sdk_client") as sdk:
            for command, args in (
                ("devices-list", ["unexpected"]),
                ("jobs-status", ["job", "extra"]),
                ("jobs-events", ["job", "1", "2001"]),
                ("jobs-list", ["--limit", "1"]),
                ("cluster-devices", ["--query", "serial"]),
                ("cluster-devices", ["--unknown", "value"]),
            ):
                with self.subTest(command=command, args=args):
                    self.assertIsNone(server._sdk_fast_call(command, args))
            sdk.request.assert_not_called()

    def test_sdk_uses_only_mapped_query_and_positional_values(self):
        with patch.object(server, "_sdk_client") as sdk, \
                patch.object(server, "_fresh_token_file_env", return_value={}):
            sdk.request.return_value = {"ok": True, "data": []}
            self.assertFalse(server._sdk_fast_call(
                "jobs-events", ["--json", "job", "5", "--non-interactive", "10"]
            )[1])
            sdk.request.assert_called_once_with(
                "GET", "/cluster/jobs/job/events", params={"after": "5", "limit": "10"}
            )

    def test_explicit_execution_options_do_not_use_sdk(self):
        with patch.object(server, "_sdk_fast_call") as fast, \
                patch.object(server.subprocess, "run") as cli:
            cli.return_value = subprocess.CompletedProcess([], 0, '{"ok":true,"data":[]}', "")
            self.assertFalse(server.run_cli("devices-list", timeout=3)[1])
            fast.assert_not_called()
            self.assertEqual(cli.call_args.kwargs["timeout"], 3)


