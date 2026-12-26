"""Architecture boundary tests for the consolidated foundation.retrieval package."""

from __future__ import annotations

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
RETRIEVAL_PKG = ROOT / "foundation" / "retrieval"

LEGACY_SHIM_MAP = {
    "features.retrieval.claim_values": "foundation.retrieval.claim_values",
    "features.retrieval.conflicts": "foundation.retrieval.conflicts",
    "features.retrieval.evidence": "foundation.retrieval.evidence",
    "features.retrieval.grounded_answer": "foundation.retrieval.grounded_answer",
    "features.retrieval.intelligence": "foundation.retrieval.intelligence",
    "features.retrieval.passages": "foundation.retrieval.passages",
    "features.retrieval.semantic": "foundation.retrieval.semantic",
    "features.retrieval.service": "foundation.retrieval.service",
    "features.retrieval.structure": "foundation.retrieval.structure",
    "features.retrieval.understanding": "foundation.retrieval.understanding",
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


def test_foundation_retrieval_never_imports_upper_layers():
    py_files = sorted(RETRIEVAL_PKG.rglob("*.py"))
    assert len(py_files) >= 11
    offenders: dict[str, list[str]] = {}
    for path in py_files:
        forbidden = sorted(_imported_roots(path) & {"features", "worker", "bootstrap"})
        if forbidden:
            offenders[str(path.relative_to(ROOT))] = forbidden
    assert not offenders, f"foundation/retrieval must not import upper layers: {offenders}"


def test_legacy_retrieval_shims_are_retired():
    remaining = [
        legacy_mod
        for legacy_mod in LEGACY_SHIM_MAP
        if (ROOT / Path(*legacy_mod.split('.')).with_suffix('.py')).exists()
    ]
    assert not remaining, f'Retired retrieval shims still present: {remaining}'
