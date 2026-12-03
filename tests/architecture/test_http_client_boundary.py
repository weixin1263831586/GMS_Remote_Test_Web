"""Architecture rule: outbound HTTP clients are registered and policy-checked.

Every first-party module that builds its own HTTP transport (requests,
httpx, aiohttp, urllib) is listed below with the policy that keeps it safe:
which URL validator authorises the target, whether redirects are disabled,
and the test that pins the behaviour. A new transport outside the registry
fails this test so connection pooling, proxy, TLS and SSRF policy cannot
drift per feature.

Transports whose target is a user-configurable URL must route it through
foundation.outbound (validate_outbound_url / resolve_outbound_target /
PinnedOutboundResolver) or document why that validator does not apply.
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SCAN_DIRS = ("features", "foundation", "worker")

# file -> (transport, target authorisation, regression test)
REGISTERED_TRANSPORTS: dict[str, tuple[str, str, str]] = {
    "features/redmine/client.py": (
        "aiohttp.ClientSession + python-redmine requests",
        "admin-configured Redmine base_url; attachment downloads are same-origin "
        "checked (see _same_origin in this file)",
        "features/redmine/tests",
    ),
    "features/redmine/evidence/fetch.py": (
        "requests", "admin-configured Redmine base_url, same-origin attachments", "features/redmine/tests",
    ),
    "features/redmine/analysis/ai.py": (
        "requests", "admin-configured AI provider base_url via features.kkagent", "features/redmine/tests",
    ),
    "features/gerrit/service.py": (
        "aiohttp.ClientSession",
        "admin-configured Gerrit base_url through validate_outbound_url; allow_redirects=False",
        "features/gerrit/tests",
    ),
    "features/gms/fetching.py": (
        "requests.Session", "fixed Google update-center URLs (SOURCE url constants)", "features/gms/tests",
    ),
    "features/automation/jenkins_client.py": (
        "requests.Session", "admin-configured Jenkins base_url; verify_ssl honoured", "features/automation/tests",
    ),
    "features/automation/executors.py": (
        "requests", "admin-configured Jenkins base_url via JenkinsClient", "features/automation/tests",
    ),
    "features/automation/artifacts.py": (
        "requests", "artifact URLs must share the configured Jenkins origin", "features/automation/tests",
    ),
    "features/kkagent/http_client.py": (
        "requests", "admin-configured model provider base_url; trust_env=False for local endpoints",
        "features/kkagent/tests",
    ),
    "features/ops/notify.py": (
        "httpx.post", "_validate_webhook_url: https only, http only for localhost, no private exemption",
        "features/ops/tests/test_notify.py",
    ),
    "features/reports/source_api.py": (
        "aiohttp.ClientSession",
        "validate_outbound_url + PinnedOutboundResolver, allow_redirects disabled", "features/reports/tests",
    ),
    "features/reports/weekly_report_api.py": (
        "aiohttp.ClientSession", "admin-configured AI provider base_url via features.kkagent", "features/reports/tests",
    ),
    "features/sdk/source_codesearch.py": (
        "aiohttp.ClientSession", "admin-configured CodeSearch service URL", "features/sdk/tests",
    ),
    "features/system/icon_fetcher.py": (
        "urllib / aiohttp", "validate_outbound_url + PinnedOutboundResolver", "features/system/tests",
    ),
    "features/system/assets.py": (
        "urllib.request", "bundled static asset files only; no network target", "features/system/tests",
    ),
    "features/system/gms_assistant_proxy.py": (
        "aiohttp.ClientSession", "loopback assistant service (foundation.gms_assistant_url)", "features/system/tests",
    ),
    "features/system/host/desktop.py": (
        "aiohttp.ClientSession", "noVNC on the Worker host via the audited host bridge", "features/system/tests/test_vnc.py",
    ),
    "foundation/partner_android.py": (
        "requests", "fixed docs.partner.android.com URL (DEFAULT_URL)", "foundation/tests",
    ),
    "worker/client.py": (
        "urllib.request.urlopen", "Controller URL from WorkerConfig with its own ssl_context", "worker/tests",
    ),
}

_TRANSPORT_CALLS = {
    "requests": {"get", "post", "put", "patch", "delete", "request", "Session", "head"},
    "httpx": {"get", "post", "put", "patch", "delete", "request", "Client", "AsyncClient", "head", "stream"},
    "aiohttp": {"ClientSession"},
    "urllib": {"urlopen"},
}


def _import_aliases(tree: ast.AST) -> tuple[dict[str, set[str]], set[str]]:
    """Return module aliases per transport and bare names bound to a transport call."""
    aliases: dict[str, set[str]] = {"requests": set(), "httpx": set(), "aiohttp": set(), "urllib": set()}
    bare: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root in aliases:
                    aliases[root].add(alias.asname or root)
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".", 1)[0]
            if (root == "urllib" and node.module.startswith("urllib.request")) or node.module == "urllib.request":
                for alias in node.names:
                    if alias.name == "urlopen":
                        bare.add(alias.asname or alias.name)
            elif root in aliases and "." not in node.module:
                for alias in node.names:
                    if alias.name in _TRANSPORT_CALLS[root]:
                        bare.add(alias.asname or alias.name)
    return aliases, bare


def _transport_calls(tree: ast.AST) -> list[int]:
    aliases, bare = _import_aliases(tree)
    lines: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            for module, names in aliases.items():
                if func.value.id in names and func.attr in _TRANSPORT_CALLS[module]:
                    lines.append(node.lineno)
        elif isinstance(func, ast.Name) and func.id in bare:
            lines.append(node.lineno)
    return sorted(set(lines))


class HttpClientBoundaryTests(unittest.TestCase):
    def test_registry_entries_exist(self):
        stale = sorted(path for path in REGISTERED_TRANSPORTS if not (ROOT / path).exists())
        self.assertEqual(stale, [], "stale HTTP transport registry entries; remove them")

    def test_every_transport_is_registered(self):
        violations: list[str] = []
        for scan_dir in SCAN_DIRS:
            for path in sorted((ROOT / scan_dir).rglob("*.py")):
                relative = path.relative_to(ROOT).as_posix()
                if "tests" in path.relative_to(ROOT).parts or relative == "foundation/outbound.py":
                    continue
                try:
                    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                except (OSError, SyntaxError) as exc:
                    violations.append(f"{relative}: unparseable ({exc})")
                    continue
                calls = _transport_calls(tree)
                if calls and relative not in REGISTERED_TRANSPORTS:
                    violations.append(
                        f"{relative}:{calls[0]} builds an HTTP transport but is not registered in "
                        "tests/architecture/test_http_client_boundary.py; route the target through "
                        "foundation.outbound and register the policy"
                    )
        self.assertEqual(violations, [], "\n".join(violations))


# Frontend: api.js (apiCall) owns credentials, CSRF, 401/403 handling, toast
# and cancellation. Pages that still call fetch() directly are listed so the
# count only goes down; each entry names why the shared layer did not fit at
# the time of registration (streaming, raw Response, deliberately silent,
# pre-auth flow). New direct fetch() calls outside these files fail the test.
FRONTEND_DIRECT_FETCH_FILES: dict[str, str] = {
    "web/static/js/api.js": "the shared layer itself and the pre-auth login flow",
    "web/static/js/browser-session.js": "session bootstrap before apiCall is usable",
    "web/static/js/pages/auth-elevation.js": "elevation prompt triggered by apiCall; must not recurse",
    "web/static/js/pages/device-review-login.js": "device review login runs before the Shell loads api.js",
    "web/static/js/shell/shell-client-identity.js": "client identity detection precedes authentication",
    "web/static/js/pages/conversational-agent.js": "streaming chat responses need the raw Response body",
    "web/static/js/pages/test-suite-browser-transfer.js": "download progress polls stay silent",
    "web/static/js/pages/test-reports.js": "blob download needs the raw Response",
    "web/static/js/shell/utility-tools.js": "suite download-url/status polls stay silent",
    "web/static/js/shell/server-sync.js": "sync is deliberately silent (console only)",
    "web/static/js/shell/weekly-report.js": "member list is optional; failures are silent by design",
    "web/static/js/shell/shell-user-management.js": "probes elevation before requesting; owns usersAccessDenied",
    "web/static/js/shell/shell-device-override.js": "config-explorer read-only probes stay silent",
    "web/static/js/shell/shell-personal-knowledge.js": "iframe workspace posts with its own error surface",
    "web/static/js/shell/shell-aoa.js": "AOA device bridge uses per-request auth headers",
    "web/static/js/shell/aoa-live-screen.js": "live screen stream; raw Response",
    "web/static/js/shell/vpn-proxy-panel.js": "proxy panel polls stay silent",
    "web/static/js/shell/sidebar-dnd.js": "sidebar order save is fire-and-forget",
    "web/static/js/shell/shell-page-switching.js": "sidebar order load precedes the workspace",
    "web/static/js/shell/shell-host-management.js": "host probes are background and silent",
    "web/static/js/shell/shell-device-management.js": "device probes use Promise.allSettled and stay silent",
    "web/static/js/shell/workspace-devices.js": "device/workspace probes stay silent",
    "web/static/js/shell/icon-auto.js": "favicon proxy fetch; result is an image URL",
    "web/static/js/workspace-context.js": "workspace context loads before the workspace is interactive",
    "web/static/js/navigation.js": "navigation config/current-user load before the Shell is interactive",
    "web/static/js/gms-scan-controller.js": "scan controller is shared by standalone workspaces without api.js",
    "web/static/js/update-radar-settings.js": "radar settings dialog has its own inline error display",
    "web/static/js/pages/security-audit.js": "page-view telemetry is fire-and-forget",
    "web/static/js/pages/device-debug-review.js": "standalone review page without the Shell",
    "web/static/js/pages/device-deployment-review.js": "standalone review page without the Shell",
    "web/static/js/pages/firmware-burn-share.js": "shared burn workspace with its own request helper",
    "web/static/js/pages/firmware-burn-usbip.js": "USB/IP host probe precedes the workspace",
    "web/static/js/pages/report-analysis.js": "analysis runs with its own progress surface",
    "web/static/js/pages/test-suite-browser-files.js": "log-dir analysis upload with its own progress surface",
    "web/static/js/pages/api-docs.js": "API docs page tests endpoints; must show raw errors",
    "web/static/js/pages/test-suite-browser.js": "standalone test-suite workspace without the Shell",
}


def _frontend_direct_fetch_files() -> list[str]:
    hits: list[str] = []
    for path in sorted((ROOT / "web/static/js").rglob("*.js")):
        relative = path.relative_to(ROOT).as_posix()
        if "/vendor/" in relative or "/lib/" in relative:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        # Strip line comments so a documented example does not count as a call.
        for line in text.splitlines():
            stripped = line.split("//", 1)[0]
            if "fetch(" in stripped and "apiCall(" not in stripped and ".fetch(" not in stripped:
                hits.append(relative)
                break
    return hits


class FrontendFetchBoundaryTests(unittest.TestCase):
    def test_frontend_direct_fetch_files_are_registered(self):
        direct = set(_frontend_direct_fetch_files())
        unregistered = sorted(direct - FRONTEND_DIRECT_FETCH_FILES.keys())
        self.assertEqual(
            unregistered, [],
            "new direct fetch() outside the registered files; use apiCall() from api.js "
            "(or register why the shared layer does not fit):\n" + "\n".join(unregistered),
        )

    def test_registered_frontend_files_still_exist(self):
        stale = sorted(path for path in FRONTEND_DIRECT_FETCH_FILES if not (ROOT / path).exists())
        self.assertEqual(stale, [], "stale frontend fetch registry entries; remove them")


if __name__ == "__main__":
    unittest.main()
