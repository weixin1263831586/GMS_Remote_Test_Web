"""Architecture rule: features and workers raise infrastructure failures as ApiError.

A literal ``HTTPException(500|502|503|504)`` has no error code until the global
handler guesses one, and a dict ``detail`` skips that guess. Callers that need
502, 503, or 504 construct ``ApiError`` so the code is chosen at the raise
site. Client errors stay ``HTTPException``. The handler fallback for a stray
string ``HTTPException(5xx)`` remains covered by ``foundation/test_error_model.py``.
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SCAN_DIRS = ("features", "worker")
INFRASTRUCTURE_STATUS = {500, 502, 503, 504}


def _imported_http_exception_names(tree: ast.AST) -> set[str]:
    names = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        if node.module not in {"fastapi", "starlette.exceptions"}:
            continue
        for alias in node.names:
            if alias.name == "HTTPException":
                names.add(alias.asname or alias.name)
    return names


def _literal_status(node: ast.AST | None) -> int | None:
    if isinstance(node, ast.Constant) and node.value in INFRASTRUCTURE_STATUS:
        return int(node.value)
    return None


def infrastructure_http_exceptions(source: str) -> list[tuple[int, int]]:
    """Return ``(line, status)`` for literal infrastructure HTTPException calls."""
    tree = ast.parse(source)
    names = _imported_http_exception_names(tree)
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        called = (
            isinstance(func, ast.Name) and func.id in names
        ) or (isinstance(func, ast.Attribute) and func.attr == "HTTPException")
        if not called:
            continue
        status = _literal_status(node.args[0]) if node.args else None
        for keyword in node.keywords:
            if keyword.arg == "status_code":
                status = _literal_status(keyword.value)
        if status is not None:
            found.append((node.lineno, status))
    return found


class InfrastructureErrorTests(unittest.TestCase):
    def test_features_and_workers_do_not_raise_literal_infrastructure_http_exceptions(self):
        offenders = []
        for scan_dir in SCAN_DIRS:
            for path in sorted((ROOT / scan_dir).rglob("*.py")):
                parts = path.relative_to(ROOT).parts
                if "tests" in parts or path.name.startswith("test_"):
                    continue
                for line, status in infrastructure_http_exceptions(path.read_text(encoding="utf-8")):
                    offenders.append(f"{path.relative_to(ROOT)}:{line}: HTTPException({status})")
        self.assertEqual(
            offenders, [],
            "raise ApiError.upstream_failure / dependency_unavailable / "
            "dependency_timeout / internal instead of HTTPException(5xx):\n"
            + "\n".join(offenders),
        )

    def test_rule_sees_aliases_keywords_and_ignores_client_errors(self):
        self.assertEqual(
            infrastructure_http_exceptions(
                "from fastapi import HTTPException\nraise HTTPException(503, 'offline')\n"
            ),
            [(2, 503)],
        )
        self.assertEqual(
            infrastructure_http_exceptions(
                "from fastapi import HTTPException as HttpErr\n"
                "raise HttpErr(status_code=504, detail='slow')\n"
            ),
            [(2, 504)],
        )
        self.assertEqual(
            infrastructure_http_exceptions(
                "import fastapi\nfastapi.HTTPException(502, 'upstream')\n"
            ),
            [(2, 502)],
        )
        self.assertEqual(
            infrastructure_http_exceptions(
                "from fastapi import HTTPException\nraise HTTPException(409, 'conflict')\n"
            ),
            [],
        )
