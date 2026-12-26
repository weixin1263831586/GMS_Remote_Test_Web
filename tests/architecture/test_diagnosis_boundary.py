"""Architecture boundary tests for the consolidated foundation.diagnosis package."""

from __future__ import annotations

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
DIAGNOSIS_PKG = ROOT / "foundation" / "diagnosis"

LEGACY_SHIM_MAP = {
    "foundation.diagnosis_evidence": "foundation.diagnosis.evidence",
    "foundation.diagnosis_gate": "foundation.diagnosis.gate",
    "foundation.diagnosis_read_model": "foundation.diagnosis.read_model",
    "foundation.diagnosis_version": "foundation.diagnosis.version",
    "features.diagnosis.repository": "foundation.diagnosis.repository",
    "features.diagnosis.service": "foundation.diagnosis.service",
}


def _imported_roots(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".")[0])
    return roots


def test_foundation_diagnosis_never_imports_features_or_worker():
    py_files = sorted(DIAGNOSIS_PKG.rglob("*.py"))
    assert len(py_files) >= 7
    offenders: dict[str, list[str]] = {}
    for path in py_files:
        forbidden = sorted(_imported_roots(path) & {"features", "worker", "bootstrap"})
        if forbidden:
            offenders[str(path.relative_to(ROOT))] = forbidden
    assert not offenders, f"foundation/diagnosis must not import upper layers: {offenders}"


def test_legacy_diagnosis_shims_are_retired():
    remaining = [
        legacy_mod
        for legacy_mod in LEGACY_SHIM_MAP
        if (ROOT / Path(*legacy_mod.split('.')).with_suffix('.py')).exists()
    ]
    assert not remaining, f'Retired diagnosis shims still present: {remaining}'
