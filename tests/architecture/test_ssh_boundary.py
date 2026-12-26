"""Architecture boundary tests for ``foundation.ssh_runtime``."""
from __future__ import annotations

import ast
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
SSH_DIR = REPO_ROOT / "foundation" / "ssh_runtime"
FORBIDDEN_PREFIXES = ("features", "worker", "controller", "bootstrap")


def _iter_imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    imports: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            imports.append(node.module)
    return imports


def test_foundation_ssh_runtime_has_no_upward_imports() -> None:
    violations: list[str] = []
    for py_file in sorted(SSH_DIR.rglob("*.py")):
        for mod in _iter_imports(py_file):
            if mod == "features" or any(mod == p or mod.startswith(f"{p}.") for p in FORBIDDEN_PREFIXES):
                violations.append(f"{py_file.relative_to(REPO_ROOT)} imports {mod}")
    assert not violations, "Upward imports in foundation/ssh_runtime:\n" + "\n".join(violations)


def test_ssh_legacy_shims_are_retired() -> None:
    retired = (
        "foundation/ssh.py",
        "foundation/ssh_connection.py",
        "foundation/ssh_executor.py",
        "foundation/ssh_pool.py",
        "foundation/ssh_security.py",
    )
    remaining = [p for p in retired if (REPO_ROOT / p).exists()]
    assert not remaining, f"Retired ssh shims still present: {remaining}"
