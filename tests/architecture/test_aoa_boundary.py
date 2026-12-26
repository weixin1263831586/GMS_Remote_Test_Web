"""AOA infrastructure boundary gate.

Enforces that:
1. Canonical AOA protocol/calibration/semantics/recovery modules live in
   ``foundation/aoa/`` and never import ``features/`` or ``worker/``.
2. ``features/`` never reaches into ``worker/aoa*`` directly.
3. Legacy flat ``foundation/aoa_*.py`` compatibility shims remain thin module
   aliases pointing to their canonical ``foundation.aoa.*`` modules.
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

from tests.architecture._import_refs import module_names


ROOT = Path(__file__).resolve().parents[2]
LEGACY_AOA_MODULES = (
    ("foundation.aoa_calibration", "foundation.aoa.calibration"),
    ("foundation.aoa_certification", "foundation.aoa.certification"),
    ("foundation.aoa_display", "foundation.aoa.display"),
    ("foundation.aoa_hid_mode", "foundation.aoa.hid_mode"),
    ("foundation.aoa_profile", "foundation.aoa.profile"),
    ("foundation.aoa_recovery_policy", "foundation.aoa.recovery_policy"),
    ("foundation.aoa_semantics", "foundation.aoa.semantics"),
)


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    package = ".".join(path.relative_to(ROOT).parent.parts)
    return module_names(tree, package)


class AoaBoundaryTests(unittest.TestCase):
    def test_foundation_aoa_never_imports_features_or_worker(self) -> None:
        offenders: list[str] = []
        for path in sorted((ROOT / "foundation" / "aoa").rglob("*.py")):
            relative = path.relative_to(ROOT).as_posix()
            if "/tests/" in relative or "__pycache__" in relative:
                continue
            bad = sorted(
                mod
                for mod in _imported_modules(path)
                if mod.split(".")[0] in {"features", "worker"}
            )
            if bad:
                offenders.append(f"{relative}: {bad}")
        self.assertEqual(offenders, [], "foundation/aoa/ must not import features/ or worker/")

    def test_features_never_import_worker_aoa(self) -> None:
        offenders: list[str] = []
        for path in sorted((ROOT / "features").rglob("*.py")):
            relative = path.relative_to(ROOT).as_posix()
            if "/tests/" in relative or "__pycache__" in relative:
                continue
            bad = sorted(
                mod
                for mod in _imported_modules(path)
                if mod.startswith("worker.aoa")
            )
            if bad:
                offenders.append(f"{relative}: {bad}")
        self.assertEqual(offenders, [], "features/ must not import worker.aoa*")

    def test_legacy_flat_aoa_shims_are_retired(self) -> None:
        remaining = [
            legacy_name
            for legacy_name, _ in LEGACY_AOA_MODULES
            if (ROOT / (legacy_name.replace('.', '/') + '.py')).exists()
        ]
        self.assertEqual(remaining, [], f'Retired AOA shims still present: {remaining}')

if __name__ == "__main__":  # pragma: no cover
    unittest.main()
