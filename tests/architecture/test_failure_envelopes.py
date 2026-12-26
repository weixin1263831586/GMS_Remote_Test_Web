"""Architecture rule: a pure failure envelope is built by error_response.

A ``JSONResponse`` whose body is only ``success=False`` plus the shared
envelope keys (``error``, ``detail``, ``data``, ``message``, ``next_actions``,
``code``) duplicates ``foundation.web.responses.error_response``. That helper
builds ``{success, error, code}`` from ``ApiError.envelope()`` and keeps the
caller's HTTP status. Operational payloads that carry extra keys, and success
bodies, stay ``JSONResponse``.
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SCAN_DIRS = ("features", "worker", "foundation", "bootstrap")
ENVELOPE_KEYS = {"success", "error", "detail", "data", "message", "next_actions", "code"}


def _json_response_names(tree: ast.AST) -> set[str]:
    names = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or node.module != "fastapi.responses":
            continue
        for alias in node.names:
            if alias.name == "JSONResponse":
                names.add(alias.asname or alias.name)
    return names


def _dict_keys(node: ast.Dict) -> set[str] | None:
    keys = set()
    for key in node.keys:
        if key is None or not isinstance(key, ast.Constant) or not isinstance(key.value, str):
            return None
        keys.add(key.value)
    return keys


def pure_failure_envelopes(source: str) -> list[int]:
    """Return line numbers of hand-built pure failure JSONResponse calls."""
    tree = ast.parse(source)
    names = _json_response_names(tree)
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        called = (isinstance(func, ast.Name) and func.id in names) or (
            isinstance(func, ast.Attribute) and func.attr == "JSONResponse"
        )
        if not called:
            continue
        content = node.args[0] if node.args else None
        for keyword in node.keywords:
            if keyword.arg == "content":
                content = keyword.value
        if not isinstance(content, ast.Dict):
            continue
        keys = _dict_keys(content)
        if keys is None or not keys <= ENVELOPE_KEYS or "error" not in keys:
            continue
        success = next(
            (value for key, value in zip(content.keys, content.values)
             if isinstance(key, ast.Constant) and key.value == "success"),
            None,
        )
        if isinstance(success, ast.Constant) and success.value is False:
            found.append(node.lineno)
    return found


class FailureEnvelopeTests(unittest.TestCase):
    def test_detector_ignores_operational_payloads(self):
        source = """
from fastapi.responses import JSONResponse as Response
def ok():
    return Response(content={"success": False, "error": "busy", "conflicts": []}, status_code=409)
def pure():
    return Response(content={"success": False, "error": "missing"}, status_code=404)
def attribute():
    return responses.JSONResponse({"success": False, "error": "x"}, status_code=400)
"""
        self.assertEqual(pure_failure_envelopes(source), [6, 8])

    def test_production_failure_envelopes_use_error_response(self):
        offenders = []
        for scan_dir in SCAN_DIRS:
            for path in sorted((ROOT / scan_dir).rglob("*.py")):
                parts = path.relative_to(ROOT).parts
                if "tests" in parts or path.name.startswith("test_") or "__pycache__" in parts:
                    continue
                for line in pure_failure_envelopes(path.read_text(encoding="utf-8")):
                    offenders.append(f"{path.relative_to(ROOT)}:{line}")
        self.assertEqual(
            offenders, [],
            "return error_response(...) so the payload comes from ApiError.envelope():\n"
            + "\n".join(offenders),
        )
