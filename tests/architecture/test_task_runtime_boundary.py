"""Architecture boundary tests for ``foundation.task_runtime``."""
from __future__ import annotations

import ast
import importlib
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
TASK_RUNTIME_DIR = REPO_ROOT / "foundation" / "task_runtime"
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


def test_foundation_task_runtime_has_no_upward_imports() -> None:
    violations: list[str] = []
    for py_file in sorted(TASK_RUNTIME_DIR.rglob("*.py")):
        for mod in _iter_imports(py_file):
            if mod == "features" or any(mod == p or mod.startswith(f"{p}.") for p in FORBIDDEN_PREFIXES):
                violations.append(f"{py_file.relative_to(REPO_ROOT)} imports {mod}")
    assert not violations, "Upward imports in foundation/task_runtime:\n" + "\n".join(violations)


def test_task_runtime_aliases_preserve_module_identity() -> None:
    pairs = [
        ("foundation.tasks", "foundation.task_runtime.tasks"),
        ("foundation.task_execution", "foundation.task_runtime.execution"),
        ("foundation.task_lifecycle", "foundation.task_runtime.lifecycle"),
        ("foundation.task_progress", "foundation.task_runtime.progress"),
        ("foundation.task_registry", "foundation.task_runtime.registry"),
    ]
    for legacy, canonical in pairs:
        assert importlib.import_module(legacy) is importlib.import_module(canonical)


def test_retired_task_runtime_shims_are_absent() -> None:
    retired = (
        "foundation/task_mirror.py",
        "foundation/job_env.py",
        "foundation/execution_spec.py",
    )
    remaining = [p for p in retired if (REPO_ROOT / p).exists()]
    assert not remaining, f"Retired task_runtime shims still present: {remaining}"
