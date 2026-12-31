"""Architecture gate: freeze overlapping legacy HTTP surfaces and direct Controller flash.

Keeps deprecated single-host/overlap endpoints and direct Controller SSH flash
modules under a shrink-only ratchet so new capabilities land on the canonical
``/api/transfers`` and ``/api/cluster/*`` Worker Job paths.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from fastapi.routing import APIRoute

from app import app


REPO_ROOT = Path(__file__).resolve().parents[2]

FROZEN_LEGACY_PREFIXES = (
    "/api/burn/firmware",
    "/api/burn/gsi",
    "/api/burn/upload-progress",
    "/api/cluster/jobs/{job_id}/artifacts/uploads",
    "/api/cluster/transfers",
    "/api/test/start",
    "/api/test/stop",
    "/api/test/clean",
    "/api/vpn/",
)

# Ratchet ceiling: existing legacy routes under frozen prefixes (may only shrink).
ALLOWED_FROZEN_ROUTES = frozenset({
    ("GET", "/api/burn/firmware/{operation_id}"),
    ("GET", "/api/burn/upload-progress"),
    ("GET", "/api/cluster/jobs/{job_id}/artifacts/uploads/{upload_id}"),
    ("GET", "/api/cluster/transfers/{transfer_id}"),
    ("GET", "/api/cluster/transfers/{transfer_id}/download"),
    ("GET", "/api/vpn/connections"),
    ("GET", "/api/vpn/status"),
    ("POST", "/api/burn/firmware"),
    ("POST", "/api/burn/firmware/async"),
    ("POST", "/api/burn/gsi"),
    ("POST", "/api/cluster/jobs/{job_id}/artifacts/uploads"),
    ("POST", "/api/cluster/jobs/{job_id}/artifacts/uploads/{upload_id}/complete"),
    ("POST", "/api/cluster/transfers/{transfer_id}/apk-analysis"),
    ("POST", "/api/cluster/transfers/{transfer_id}/complete"),
    ("POST", "/api/cluster/transfers/{transfer_id}/report-analysis"),
    ("POST", "/api/test/clean"),
    ("POST", "/api/test/start"),
    ("POST", "/api/test/stop"),
    ("POST", "/api/vpn/connect"),
    ("POST", "/api/vpn/disconnect"),
    ("PUT", "/api/cluster/jobs/{job_id}/artifacts/uploads/{upload_id}/chunks/{index}"),
})

# Ratchet ceiling: direct Controller SSH flash modules (canonical flashing is Worker-side).
ALLOWED_CONTROLLER_FLASH_MODULES = frozenset({
    "features/firmware/burn_helpers.py",
    "features/firmware/burn_pipeline.py",
    "features/firmware/firmware_api.py",
    "features/firmware/firmware_validation.py",
    "features/firmware/gsi_burn.py",
    "features/firmware/local_flash.py",
    "features/firmware/usbip_transport.py",
})


def _iter_frozen_routes(routes: Iterable[object]) -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for route in routes:
        if not isinstance(route, APIRoute):
            continue
        if not any(route.path.startswith(prefix) for prefix in FROZEN_LEGACY_PREFIXES):
            continue
        for method in route.methods or ():
            if method in {"HEAD", "OPTIONS"}:
                continue
            found.add((method, route.path))
    return found


def test_frozen_legacy_routes_do_not_grow() -> None:
    """Reject any newly added endpoint under frozen legacy API prefixes."""
    actual = _iter_frozen_routes(app.routes)
    unexpected = sorted(actual - ALLOWED_FROZEN_ROUTES)
    assert not unexpected, (
        "Legacy/overlap API surfaces are frozen; register new capabilities on "
        "/api/transfers or /api/cluster/* instead of adding: "
        + ", ".join(f"{method} {path}" for method, path in unexpected)
    )


def test_controller_direct_flash_modules_do_not_grow() -> None:
    """Reject any new Controller-side direct flash module in features/firmware/."""
    firmware_dir = REPO_ROOT / "features/firmware"
    direct_flash_tokens = ("upgrade_tool", "rkdeveloptool", "flash_partition")
    found: set[str] = set()
    for path in firmware_dir.rglob("*.py"):
        rel = path.relative_to(REPO_ROOT).as_posix()
        if "/tests/" in f"/{rel}" or Path(rel).name.startswith("test_"):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if any(token in text for token in direct_flash_tokens):
            found.add(rel)
    unexpected = sorted(found - ALLOWED_CONTROLLER_FLASH_MODULES)
    assert not unexpected, (
        "Direct Controller firmware flashing is frozen; route new flash flows "
        "through Worker Job stage/dispatch instead of adding: " + ", ".join(unexpected)
    )
