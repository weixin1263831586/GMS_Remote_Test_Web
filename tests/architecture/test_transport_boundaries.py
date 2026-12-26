"""Guard production transport construction boundaries."""
import ast
from pathlib import Path


def test_sftp_channels_use_shared_boundary():
    root = Path(__file__).resolve().parents[2]
    violations = []
    for directory in ("features", "foundation", "bootstrap"):
        for path in (root / directory).rglob("*.py"):
            if "tests" in path.parts or path.name.startswith("test_"):
                continue
            if path == root / "foundation/ssh_runtime/connection.py":
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if node.func.attr == "open_sftp":
                        violations.append(f"{path.relative_to(root)}:{node.lineno}")
    assert not violations, violations


def test_no_direct_scp_client_in_production():
    """All SSH bulk uploads must go through foundation.transfer.upload_via_ssh."""
    root = Path(__file__).resolve().parents[2]
    violations = []
    for directory in ("features", "foundation", "bootstrap", "worker"):
        for path in (root / directory).rglob("*.py"):
            if "tests" in path.parts or path.name.startswith("test_"):
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if node.func.attr == "SCPClient":
                        violations.append(f"{path.relative_to(root)}:{node.lineno}")
    assert not violations, "Direct SCPClient usage outside unified transfer core: " + ", ".join(
        violations
    )


def test_no_legacy_binary_transfer_imports_in_production():
    """Production code must import staging primitives from `foundation.transfer`."""
    root = Path(__file__).resolve().parents[2]
    violations = []
    for directory in ("features", "bootstrap", "worker"):
        for path in (root / directory).rglob("*.py"):
            if "tests" in path.parts or path.name.startswith("test_"):
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.ImportFrom) and node.module == "foundation.binary_transfer":
                    violations.append(f"{path.relative_to(root)}:{node.lineno}")
    assert not violations, "Import from foundation.transfer instead: " + ", ".join(violations)


def test_no_retired_chunk_upload_modules_in_production():
    """Firmware and cluster transfers must use `/api/transfers` + TransferStore, never legacy chunk merge."""
    root = Path(__file__).resolve().parents[2]
    assert not (root / "features/firmware/chunk_uploads.py").exists(), (
        "Retired features/firmware/chunk_uploads.py shim should remain absent"
    )
    violations = []
    for directory in ("features", "bootstrap", "worker"):
        for path in (root / directory).rglob("*.py"):
            if "tests" in path.parts or path.name.startswith("test_"):
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.ImportFrom):
                    if node.module and "chunk_uploads" in node.module:
                        violations.append(f"{path.relative_to(root)}:{node.lineno}")
                    for alias in node.names:
                        if alias.name in {"chunk_uploads", "merge_files_to_path"}:
                            violations.append(f"{path.relative_to(root)}:{node.lineno}")
    assert not violations, "Retired chunk upload/merge imported in production: " + ", ".join(
        violations
    )
