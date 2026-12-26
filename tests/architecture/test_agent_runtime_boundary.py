"""Architecture boundary tests for ``foundation.agent_runtime``."""
from __future__ import annotations

import ast
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
RUNTIME_DIR = REPO_ROOT / "foundation" / "agent_runtime"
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


def test_foundation_agent_runtime_has_no_upward_imports() -> None:
    violations: list[str] = []
    for py_file in sorted(RUNTIME_DIR.rglob("*.py")):
        for mod in _iter_imports(py_file):
            if mod == "features" or any(mod == p or mod.startswith(f"{p}.") for p in FORBIDDEN_PREFIXES):
                violations.append(f"{py_file.relative_to(REPO_ROOT)} imports {mod}")
    assert not violations, "Upward imports in foundation/agent_runtime:\n" + "\n".join(violations)


def test_agent_runtime_legacy_shims_are_retired() -> None:
    retired = (
        'features/kkagent/errors.py',
        'features/kkagent/process.py',
        'features/kkagent/trace.py',
    )
    remaining = [p for p in retired if (REPO_ROOT / p).exists()]
    assert not remaining, f'Retired agent_runtime shims still present: {remaining}'
