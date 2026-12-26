"""Architecture boundary tests for ``foundation.auth``."""
from __future__ import annotations

import ast
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
AUTH_DIR = REPO_ROOT / "foundation" / "auth"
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


def test_foundation_auth_has_no_upward_imports() -> None:
    violations: list[str] = []
    for py_file in sorted(AUTH_DIR.rglob("*.py")):
        for mod in _iter_imports(py_file):
            if mod == "features" or any(mod == p or mod.startswith(f"{p}.") for p in FORBIDDEN_PREFIXES):
                violations.append(f"{py_file.relative_to(REPO_ROOT)} imports {mod}")
    assert not violations, "Upward imports in foundation/auth:\n" + "\n".join(violations)


def test_auth_legacy_shims_are_retired() -> None:
    retired = (
        'features/auth/constants.py',
        'features/auth/timestamps.py',
        'features/auth/rate_limit.py',
        'features/auth/approval_tokens.py',
    )
    remaining = [p for p in retired if (REPO_ROOT / p).exists()]
    assert not remaining, f'Retired auth shims still present: {remaining}'
