"""Architecture gate: USB classification and local ADB probe state live only in foundation.devices."""

from __future__ import annotations

import ast
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
SCAN_ROOTS = (REPO_ROOT / "features", REPO_ROOT / "worker")

FORBIDDEN_USB_SYMBOLS = frozenset({
    "_USB_UART_BRIDGE_VENDORS",
    "_ROCKUSB_LOADER_PIDS",
    "_ROCKUSB_HEALTHY_PIDS",
    "_is_rockusb_loader_usb",
})

FORBIDDEN_ADB_PROBE_SYMBOLS = frozenset({
    "_LAST_LOCAL_ADB_SERIALS",
    "_LAST_ADB_PROBES",
    "_blocked_adb_cache",
})


def _iter_python_files() -> list[Path]:
    files: list[Path] = []
    for root in SCAN_ROOTS:
        for path in sorted(root.rglob("*.py")):
            if "tests" in path.parts or "__pycache__" in path.parts:
                continue
            files.append(path)
    return files


def test_usb_classification_single_owner() -> None:
    """Forbid duplicated RockUSB/UART-bridge classification definitions outside foundation.devices."""
    violations: list[str] = []
    for path in _iter_python_files():
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in FORBIDDEN_USB_SYMBOLS:
                violations.append(f"{path.relative_to(REPO_ROOT).as_posix()}:{node.lineno} def {node.name}")
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id in FORBIDDEN_USB_SYMBOLS:
                        violations.append(f"{path.relative_to(REPO_ROOT).as_posix()}:{node.lineno} {target.id}")
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                if node.target.id in FORBIDDEN_USB_SYMBOLS:
                    violations.append(f"{path.relative_to(REPO_ROOT).as_posix()}:{node.lineno} {node.target.id}")
    assert not violations, (
        "USB VID:PID and RockUSB classification must live in foundation/devices/usb_classification.py:\n"
        + "\n".join(violations)
    )


def test_adb_probe_snapshot_single_owner() -> None:
    """Forbid duplicated local ADB suppression snapshot state outside foundation/devices/adb_probe.py."""
    violations: list[str] = []
    for path in _iter_python_files():
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id in FORBIDDEN_ADB_PROBE_SYMBOLS:
                        violations.append(f"{path.relative_to(REPO_ROOT).as_posix()}:{node.lineno} {target.id}")
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                if node.target.id in FORBIDDEN_ADB_PROBE_SYMBOLS:
                    violations.append(f"{path.relative_to(REPO_ROOT).as_posix()}:{node.lineno} {node.target.id}")
    assert not violations, (
        "Local ADB suppression snapshot and hung-ADB cache must live in foundation/devices/adb_probe.py:\n"
        + "\n".join(violations)
    )
