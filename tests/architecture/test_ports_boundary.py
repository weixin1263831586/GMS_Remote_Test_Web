"""Architecture boundary tests for ``foundation.ports``."""
from __future__ import annotations

import ast
import importlib
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
PORTS_DIR = REPO_ROOT / "foundation" / "ports"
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


def test_foundation_ports_has_no_upward_imports() -> None:
    violations: list[str] = []
    for py_file in sorted(PORTS_DIR.rglob("*.py")):
        for mod in _iter_imports(py_file):
            if mod == "features" or any(mod == p or mod.startswith(f"{p}.") for p in FORBIDDEN_PREFIXES):
                violations.append(f"{py_file.relative_to(REPO_ROOT)} imports {mod}")
    assert not violations, "Upward imports in foundation/ports:\n" + "\n".join(violations)


def test_ports_legacy_shims_preserve_module_identity() -> None:
    pairs = [
        ("foundation.automation_port", "foundation.ports.automation"),
        ("foundation.devices_port", "foundation.ports.devices"),
        ("foundation.ops_port", "foundation.ports.ops"),
        ("foundation.system_event_port", "foundation.ports.system_event"),
    ]
    for legacy, canonical in pairs:
        assert importlib.import_module(legacy) is importlib.import_module(canonical)


def test_retired_ports_legacy_shims_are_absent() -> None:
    retired = (
        "foundation/cluster_port.py",
        "foundation/cluster_contracts.py",
    )
    remaining = [p for p in retired if (REPO_ROOT / p).exists()]
    assert not remaining, f"Retired ports shims still present: {remaining}"
