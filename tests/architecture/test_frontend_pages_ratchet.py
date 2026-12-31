"""Architecture ratchet: freeze legacy web/static/js/pages/ scripts.

New page scripts belong in ``features/<domain>/ui/``. The legacy collection
under ``web/static/js/pages/`` may shrink as pages migrate, but must not grow.
"""

from __future__ import annotations

from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
LEGACY_PAGES_DIR = REPO_ROOT / "web/static/js/pages"

# Ratchet ceiling: only shrink this set as legacy page scripts move to feature UIs.
ALLOWED_LEGACY_PAGE_SCRIPTS = frozenset({
    "agent-access.js",
    "agent-policy-evidence.js",
    "analysis-form.js",
    "api-docs.js",
    "apk-analysis.js",
    "architecture-scene-data.js",
    "architecture-scenes.js",
    "architecture-view.js",
    "audit-disk.js",
    "auth-elevation.js",
    "conversational-agent.js",
    "device-aoa.js",
    "device-debug-review.js",
    "device-deployment-review.js",
    "device-review-login.js",
    "file-browser.js",
    "firmware-aoa-preflight.js",
    "firmware-burn-adb-proxy.js",
    "firmware-burn-gsi.js",
    "firmware-burn.js",
    "firmware-burn-share.js",
    "firmware-burn-usbip.js",
    "firmware-burn-vnc.js",
    "gms-assistant-boot.js",
    "remote-device-access-modal.js",
    "report-analysis-activity.js",
    "report-analysis.js",
    "report-failure-workbench.js",
    "sdk-config.js",
    "security-audit.js",
    "test-control.js",
    "test-reports.js",
    "test-suite-browser-devices.js",
    "test-suite-browser-files.js",
    "test-suite-browser.js",
    "test-suite-browser-reports.js",
    "test-suite-browser-transfer.js",
    "vpn-control.js",
})


def test_legacy_static_page_scripts_ratchet_frozen() -> None:
    """Reject any new JS module added to web/static/js/pages/."""
    actual = {p.name for p in LEGACY_PAGES_DIR.glob("*.js")}
    unexpected = sorted(actual - ALLOWED_LEGACY_PAGE_SCRIPTS)
    assert not unexpected, (
        "web/static/js/pages/ is ratchet-frozen; add new domain UI modules under "
        "features/<domain>/ui/ instead: " + ", ".join(unexpected)
    )
