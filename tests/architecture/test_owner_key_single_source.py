"""Architecture gate: account-private directory keys must come from foundation.config.paths."""

from __future__ import annotations

import ast
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
FEATURES_ROOT = REPO_ROOT / "features"


def _iter_feature_python_files() -> list[Path]:
    files: list[Path] = []
    for path in sorted(FEATURES_ROOT.rglob("*.py")):
        if "tests" in path.parts or "__pycache__" in path.parts:
            continue
        files.append(path)
    return files


def test_no_adhoc_owner_key_sha256_in_features() -> None:
    """Forbid private ``sha256(owner_id)`` directory-key helpers in ``features/``."""
    violations: list[str] = []
    for path in _iter_feature_python_files():
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if node.name not in {"_owner_key", "owner_key", "_owner_dir_key", "owner_dir_key"}:
                continue
            segment = ast.get_source_segment(source, node) or ""
            if "sha256" in segment:
                rel = path.relative_to(REPO_ROOT).as_posix()
                violations.append(f"{rel}:{node.lineno} ({node.name})")
    assert not violations, (
        "Account-private directory keys must delegate to foundation.config.paths.require_owner_id "
        "instead of hashing owner_id directly:\n" + "\n".join(violations)
    )


def test_firmware_browser_uploads_uses_foundation_owner_paths() -> None:
    """Verify features/firmware/browser_uploads.py delegates to foundation.config.paths."""
    target = REPO_ROOT / "features/firmware/browser_uploads.py"
    source = target.read_text(encoding="utf-8")
    assert "from foundation.config.paths import" in source
    assert "require_owner_id" in source
    assert "ensure_owner_dir" in source
    assert "hashlib.sha256(owner_id" not in source
