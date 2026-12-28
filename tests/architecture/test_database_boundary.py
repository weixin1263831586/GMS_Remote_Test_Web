"""Architecture rule: SQLite connections come only from foundation.storage.database.

Every first-party process (Web, Worker, CLI, maintenance script) must open
SQLite through the shared factory so WAL/busy-timeout/read-only/transaction
semantics, schema initialisation and lock error handling stay in one place.

A direct ``sqlite3.connect()`` elsewhere fails this test. Legitimate
exceptions are registered per file below with the reason and the constraint
that keeps them safe; directory-wide exemptions are not allowed.
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SCAN_DIRS = ("features", "foundation", "worker", "scripts", "bootstrap", "tools/scripts", "agent/gms-remote-test/runtime")

# file -> (reason, safety constraint, regression test)
ALLOWED_DIRECT_CONNECT: dict[str, tuple[str, str, str]] = {
    "foundation/storage/database.py": (
        "the shared connection factory itself",
        "only place that may call sqlite3.connect; covered by tests/unit/test_foundation_boundaries.py",
        "tests/unit/test_foundation_boundaries.py",
    ),
    "scripts/backup/gms_backup.py": (
        "online backup of arbitrary user database files via Connection.backup()",
        "opens source read-only through a mode=ro URI and a fresh target; never touches schema",
        "tests/reliability/test_backup_tool.py",
    ),
    "foundation/security/partner_android.py": (
        "reads the user's *browser* cookie store, not a platform database",
        "only mode=ro / immutable=1 URIs with a 2s timeout; the browser owns the file and "
        "holds it exclusively, so platform pragmas (WAL/foreign_keys) must not be applied",
        "foundation/tests/test_partner_android.py",
    ),
}


def _sqlite_aliases(tree: ast.AST) -> tuple[set[str], set[str]]:
    """Return ``(sqlite3 module aliases, names bound to sqlite3.connect)``."""
    aliases = {"sqlite3"}
    connect_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "sqlite3":
                    aliases.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module == "sqlite3":
            for alias in node.names:
                if alias.name == "connect":
                    connect_names.add(alias.asname or alias.name)
    return aliases, connect_names


def _direct_connect_calls(tree: ast.AST) -> list[int]:
    aliases, connect_names = _sqlite_aliases(tree)
    lines: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "connect":
            if isinstance(func.value, ast.Name) and func.value.id in aliases:
                lines.append(node.lineno)
        elif isinstance(func, ast.Name) and func.id in connect_names:
            lines.append(node.lineno)
    return sorted(lines)


def _unclosed_sqlite_store_connect_lines(tree: ast.AST) -> list[tuple[int, str]]:
    """Find bare ``with self.connect()`` / ``with self._connect()`` inside SqliteStore subclasses.

    ``sqlite3.Connection.__exit__`` only commits or rolls back; it does NOT close
    the connection handle. Subclasses of ``SqliteStore`` must use
    ``self._transaction()`` or ``self._write_transaction()`` instead.
    """
    violations: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        inherits_sqlite_store = any(
            (isinstance(base, ast.Name) and base.id == "SqliteStore")
            or (isinstance(base, ast.Attribute) and base.attr == "SqliteStore")
            for base in node.bases
        )
        if not inherits_sqlite_store:
            continue
        for inner in ast.walk(node):
            if not isinstance(inner, ast.With):
                continue
            for item in inner.items:
                expr = item.context_expr
                if (
                    isinstance(expr, ast.Call)
                    and isinstance(expr.func, ast.Attribute)
                    and isinstance(expr.func.value, ast.Name)
                    and expr.func.value.id == "self"
                    and expr.func.attr in {"connect", "_connect"}
                ):
                    violations.append((inner.lineno, expr.func.attr))
    return sorted(violations)


class DatabaseBoundaryTests(unittest.TestCase):
    def test_whitelist_entries_exist(self):
        stale = sorted(path for path in ALLOWED_DIRECT_CONNECT if not (ROOT / path).exists())
        self.assertEqual(stale, [], "stale sqlite3.connect whitelist entries; remove them")

    def test_sqlite_connect_only_through_foundation_factory(self):
        violations: list[str] = []
        parse_errors: list[str] = []
        for scan_dir in SCAN_DIRS:
            for path in sorted((ROOT / scan_dir).rglob("*.py")):
                relative = path.relative_to(ROOT).as_posix()
                if "tests" in path.relative_to(ROOT).parts or relative in ALLOWED_DIRECT_CONNECT:
                    continue
                try:
                    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                except (OSError, SyntaxError) as exc:
                    parse_errors.append(f"{relative}: {exc}")
                    continue
                for lineno in _direct_connect_calls(tree):
                    violations.append(
                        f"{relative}:{lineno} sqlite3.connect(); use foundation.storage.database "
                        "(open_sqlite / connect_sqlite / connect_readonly / open_initialized_sqlite)"
                    )
        self.assertEqual(parse_errors, [], "unparseable files in database-boundary scan dirs")
        self.assertEqual(
            violations,
            [],
            "direct sqlite3.connect() outside foundation.storage.database:\n" + "\n".join(violations),
        )

    def test_no_unclosed_sqlite_store_connect_context_manager(self):
        violations: list[str] = []
        for scan_dir in SCAN_DIRS:
            for path in sorted((ROOT / scan_dir).rglob("*.py")):
                relative = path.relative_to(ROOT).as_posix()
                if "tests" in path.relative_to(ROOT).parts:
                    continue
                try:
                    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                except (OSError, SyntaxError):
                    continue
                for lineno, attr in _unclosed_sqlite_store_connect_lines(tree):
                    violations.append(
                        f"{relative}:{lineno} bare `with self.{attr}()` on SqliteStore leaks the "
                        "sqlite3.Connection handle; use self._transaction() or self._write_transaction()"
                    )
        self.assertEqual(
            violations,
            [],
            "unclosed sqlite3.Connection context managers in SqliteStore subclasses:\n"
            + "\n".join(violations),
        )


if __name__ == "__main__":
    unittest.main()
