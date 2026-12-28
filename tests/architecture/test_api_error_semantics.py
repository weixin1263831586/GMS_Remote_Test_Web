"""API error semantics gate: exception text must not leak into responses.

Unknown-exception ``str(e)`` can embed filesystem paths, SSH commands,
remote hostnames or credential fragments, so it must never reach an HTTP
response (or a persistent task error payload).  Curated domain errors raised
by narrow handlers (``ValueError``, feature ``*Error`` types) are fine —
this gate only flags ``except Exception`` (and bare ``except``) handlers
that pass the caught exception — or its string form — into a response
constructor:

    except Exception as e:                    # broad handler
        return error_response(str(e), 500)    # leak: flagged

The sanctioned replacement is ``foundation.web.error_model.record_internal_error``
plus a generic request_id-backed message (see ADR-anchored guidance in
``foundation/web/error_model.py``).  ``logger.exception`` / ``logger.error`` with
exception text remains allowed: full detail belongs in server logs only.
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]

SCAN_ROOTS = ("features", "foundation", "bootstrap")
ENVELOPE_SCAN_DIRS = ("features", "worker", "foundation", "bootstrap")
ENVELOPE_KEYS = {"success", "error", "detail", "data", "message", "next_actions", "code"}
INFRASTRUCTURE_SCAN_DIRS = ("features", "worker")
INFRASTRUCTURE_STATUS = {500, 502, 503, 504}

# Response-constructor call names whose arguments are client-visible.
RESPONSE_CALL_NAMES = frozenset({"error_response", "JSONResponse", "HTTPException"})

# ApiError constructors (ApiError.malformed / .internal / .upstream_failure /
# ...) produce client-visible envelopes too.
API_ERROR_CLASS = "ApiError"


def _is_broad_handler(handler: ast.ExceptHandler) -> bool:
    if handler.type is None:
        return True
    return isinstance(handler.type, ast.Name) and handler.type.id == "Exception"


def _is_response_call(call: ast.Call) -> bool:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id in RESPONSE_CALL_NAMES or func.id == API_ERROR_CLASS
    if isinstance(func, ast.Attribute):
        return (
            isinstance(func.value, ast.Name) and func.value.id == API_ERROR_CLASS
        )
    return False


def _references_exception(node: ast.AST, alias: str) -> bool:
    """True when ``node`` contains ``alias`` directly or as ``str(alias)``."""
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and sub.id == alias:
            return True
        if (
            isinstance(sub, ast.Call)
            and isinstance(sub.func, ast.Name)
            and sub.func.id == "str"
            and len(sub.args) == 1
            and isinstance(sub.args[0], ast.Name)
            and sub.args[0].id == alias
        ):
            return True
    return False


class ApiErrorSemanticsTests(unittest.TestCase):
    def test_broad_exception_text_never_reaches_api_responses(self):
        offenders = []
        for scan_root in SCAN_ROOTS:
            for path in (ROOT / scan_root).rglob("*.py"):
                relative = path.relative_to(ROOT).as_posix()
                if "/tests/" in relative or "__pycache__" in relative:
                    continue
                try:
                    tree = ast.parse(path.read_text(encoding="utf-8"))
                except SyntaxError as exc:
                    offenders.append(f"{relative}: {exc}")
                    continue
                for node in ast.walk(tree):
                    if not isinstance(node, ast.ExceptHandler):
                        continue
                    if not _is_broad_handler(node):
                        continue
                    alias = node.name
                    if not alias:
                        continue
                    for sub in ast.walk(node):
                        if not isinstance(sub, ast.Call):
                            continue
                        if not _is_response_call(sub):
                            continue
                        args = [*sub.args, *sub.keywords]
                        for arg in args:
                            if arg is None:
                                continue
                            if _references_exception(arg, alias):
                                offenders.append(
                                    f"{relative}:{getattr(sub, 'lineno', 0)}"
                                )
                                break
        self.assertEqual(
            offenders,
            [],
            "broad 'except Exception' handlers must not pass the caught "
            "exception (or str(e)) into client-visible responses; use "
            "foundation.web.error_model.record_internal_error + a generic "
            "message instead (exception detail stays in server logs).",
        )


class RecordInternalErrorContractTests(unittest.TestCase):
    """record_internal_error 只接受 (logger, action, log_context) 位置参数。

    旧 API 的 ``*context_args`` 曾鼓励 "log_context 里写 %s + 位置参数"
    的 logging 占位符用法：占位符数量错配会触发 logging 的
    "not all arguments converted"，未 format 时字面 ``%s`` 残留进日志。
    现在附加定位信息一律走 keyword-only ``context={...}``（预渲染为
    ``key=value`` 追加），此门禁防止旧用法回潮。
    """

    def test_call_sites_use_keyword_context_and_no_placeholders(self):
        offenders = []
        for scan_root in SCAN_ROOTS:
            for path in (ROOT / scan_root).rglob("*.py"):
                relative = path.relative_to(ROOT).as_posix()
                if "__pycache__" in relative:
                    continue
                try:
                    tree = ast.parse(path.read_text(encoding="utf-8"))
                except SyntaxError as exc:
                    offenders.append(f"{relative}: {exc}")
                    continue
                for node in ast.walk(tree):
                    if not isinstance(node, ast.Call):
                        continue
                    func = node.func
                    name = getattr(func, "id", getattr(func, "attr", ""))
                    if name != "record_internal_error":
                        continue
                    star_args = [a for a in node.args if isinstance(a, ast.Starred)]
                    if len(node.args) > 3 or star_args:
                        offenders.append(
                            f"{relative}:{node.lineno} positional args beyond "
                            "log_context; use context={...}"
                        )
                    if len(node.args) >= 3 and isinstance(node.args[2], ast.Constant):
                        text = node.args[2].value
                        if isinstance(text, str) and "%" in text:
                            offenders.append(
                                f"{relative}:{node.lineno} log_context contains "
                                "'%'; placeholders are no longer formatted, "
                                "move the value into context={...}"
                            )
        self.assertEqual(
            offenders,
            [],
            "record_internal_error call sites must be "
            "(logger, action, log_context[, context={...}]) with literal "
            "log_context free of '%' placeholders.",
        )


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
        for scan_dir in ENVELOPE_SCAN_DIRS:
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
        for scan_dir in INFRASTRUCTURE_SCAN_DIRS:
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


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
