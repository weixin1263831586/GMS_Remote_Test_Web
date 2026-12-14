"""Tool registration must work on build servers still running Python 3.8."""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / ("runtime" if (ROOT / "runtime").is_dir() else "scripts")
spec = importlib.util.spec_from_file_location("mcp_python38_test_server", RUNTIME / "mcp_server.py")
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)


class Python38String(str):
    def removeprefix(self, *_args):
        raise AttributeError("str.removeprefix is unavailable on Python 3.8")


class TestPython38ToolRegistration(unittest.TestCase):
    def test_tool_safety_lookup_does_not_require_python39_string_methods(self):
        name = Python38String("gms_rt_apk_deploy")
        catalog = {"gms-rt-apk-deploy": {"name": "gms-rt-apk-deploy", "mcp_tools": [name], "mode": "mutating"}}
        descriptor = server._mcp_command_descriptors(catalog)[name]
        tool = server._decorate_tool({"name": name, "description": ""}, descriptor)
        self.assertIn("gms-rt-apk-deploy", tool["description"])
        self.assertFalse(tool["annotations"]["readOnlyHint"])
