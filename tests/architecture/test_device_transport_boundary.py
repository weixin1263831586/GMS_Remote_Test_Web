"""Architecture boundary tests for unified USB/IP & adb-proxy control plane.

Guards against regression into split locks, bypassed assignment storage,
or broken frontend shared modal script ordering.
"""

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
