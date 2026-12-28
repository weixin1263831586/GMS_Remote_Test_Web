"""Guard production transport and unified USB/IP + adb-proxy construction boundaries."""
from __future__ import annotations

import ast
from pathlib import Path

from features.devices.adb.proxy_service import adb_proxy_service
from features.devices.transport.state import TransportReconciler
from features.devices.transport.store import (
    ADB_PROXY_ASSIGNMENTS_KEY,
    USBIP_ASSIGNMENTS_KEY,
    transport_assignment_lock,
)
from features.devices.usbip.persistence import usbip_assignment_lock
from features.devices.usbip.service import usbip_service
from features.devices.usbip.status_reconcile import usbip_reconciler


REPO_ROOT = Path(__file__).resolve().parents[2]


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


def test_usbip_and_adb_proxy_share_single_cross_transport_lock() -> None:
    assert usbip_assignment_lock is transport_assignment_lock
    assert usbip_service._lock is transport_assignment_lock
    assert adb_proxy_service._lock is transport_assignment_lock


def test_adapters_delegate_assignment_storage_to_transport_store() -> None:
    forbidden_keys = {USBIP_ASSIGNMENTS_KEY, ADB_PROXY_ASSIGNMENTS_KEY}
    violations: list[str] = []

    for subpkg in ("features/devices/adb", "features/devices/usbip"):
        for py_file in sorted((REPO_ROOT / subpkg).glob("*.py")):
            source = py_file.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(py_file))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                func_name = (
                    func.attr
                    if isinstance(func, ast.Attribute)
                    else func.id
                    if isinstance(func, ast.Name)
                    else ""
                )
                if func_name != "update_runtime_config":
                    continue
                for arg in (*node.args, *(kw.value for kw in node.keywords)):
                    for inner in ast.walk(arg):
                        if (
                            isinstance(inner, ast.Constant)
                            and isinstance(inner.value, str)
                            and inner.value in forbidden_keys
                        ):
                            violations.append(
                                f"{py_file.relative_to(REPO_ROOT)}:{node.lineno} writes {inner.value!r} directly"
                            )

    assert not violations, (
        "Transport assignment writes must go through features.devices.transport.store:\n"
        + "\n".join(violations)
    )


def test_reconcilers_implement_transport_reconciler_protocol() -> None:
    assert isinstance(adb_proxy_service, TransportReconciler)
    assert isinstance(usbip_reconciler, TransportReconciler)


def test_frontend_loads_shared_remote_device_access_modal_first() -> None:
    head_html = (REPO_ROOT / "web/shell/components/head.html").read_text(
        encoding="utf-8"
    )
    shared_idx = head_html.find("/static/js/pages/remote-device-access-modal.js")
    adb_idx = head_html.find("/static/js/pages/firmware-burn-adb-proxy.js")
    usbip_idx = head_html.find("/static/js/pages/firmware-burn-usbip.js")

    assert shared_idx != -1, "remote-device-access-modal.js must be loaded in head.html"
    assert adb_idx != -1 and usbip_idx != -1
    assert shared_idx < adb_idx
    assert shared_idx < usbip_idx

    for js_rel in (
        "web/static/js/pages/firmware-burn-adb-proxy.js",
        "web/static/js/pages/firmware-burn-usbip.js",
    ):
        js_text = (REPO_ROOT / js_rel).read_text(encoding="utf-8")
        assert "window.RemoteDeviceAccessModal ?" not in js_text, (
            f"{js_rel} must not keep dead fallback branches for RemoteDeviceAccessModal"
        )
