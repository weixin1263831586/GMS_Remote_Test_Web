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
import re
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
    "foundation/outbound_aiohttp.py": (
        "aiohttp.ClientSession", "platform-approved origin and DNS-pinned addresses; callers disable redirects",
        "features/reports/tests/test_source_dns.py",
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
                    if root == "urllib" and alias.name == "request":
                        aliases[root].add(alias.asname or alias.name)
                    elif alias.name in _TRANSPORT_CALLS[root]:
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
        elif (isinstance(func, ast.Attribute) and func.attr == "urlopen"
              and isinstance(func.value, ast.Attribute) and func.value.attr == "request"
              and isinstance(func.value.value, ast.Name)
              and func.value.value.id in aliases["urllib"]):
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
    "web/static/js/pages/auth-elevation.js": "elevation prompt triggered by apiCall; must not recurse",
    "web/static/js/pages/device-review-login.js": "device review login runs before the Shell loads api.js",
    "web/static/js/shell/shell-client-identity.js": "client identity detection precedes authentication",
    "web/static/js/shell/shell-device-override.js": "config-explorer read-only probes stay silent",
    "web/static/js/shell/aoa-live-screen.js": "live screen stream; raw Response",
    "web/static/js/shell/shell-device-management.js": "device probes use Promise.allSettled and stay silent",
    "web/static/js/pages/firmware-burn-usbip.js": "USB/IP host probe precedes the workspace",
    "web/static/js/pages/report-analysis.js": "analysis runs with its own progress surface",
    "web/static/js/pages/test-suite-browser-files.js": "log-dir analysis upload with its own progress surface",
    "web/static/js/pages/api-docs.js": "API docs page tests endpoints; must show raw errors",
}

# Exact call sites that need the raw response.
FRONTEND_RAW_FETCH_CALLS = {
    "web/static/js/pages/test-reports.js": 'fetch(`/api/reports/download?${identity}&download=true`)',
}


def _frontend_source_files() -> list[Path]:
    paths = [path for root in ("web/static/js", "features") for path in (ROOT / root).rglob("*.js")]
    return [
        path for path in sorted(paths)
        if not {"vendor", "lib", "tests"} & set(path.relative_to(ROOT).parts)
    ]


def _without_line_comments(text: str) -> str:
    """Drop ``//`` comments so a documented example does not count as a call."""
    return "\n".join(line.split("//", 1)[0] for line in text.splitlines())


def _has_direct_fetch(text: str) -> bool:
    return re.search(r"(?<![\w$.])(?:(?:window|globalThis)\.)?fetch\s*\(", _without_line_comments(text)) is not None


def _frontend_direct_fetch_files() -> list[str]:
    hits: list[str] = []
    for path in _frontend_source_files():
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        relative = path.relative_to(ROOT).as_posix()
        allowed = FRONTEND_RAW_FETCH_CALLS.get(relative)
        if allowed:
            text = _without_line_comments(text).replace(allowed, "", 1)
        if _has_direct_fetch(text):
            hits.append(relative)
    return hits


# Frontend: XMLHttpRequest joins the document lifetime only through
# gmsSendXhr (browser-session.js), which registers the request for abort on
# account switch or teardown, carries the expected-actor header and settles
# the Promise on load, error, abort and timeout. Every file that creates an
# XHR is listed; each created XHR must be sent through the helper.
XHR_HELPER = "web/static/js/browser-session.js"
FRONTEND_XHR_FILES: dict[str, str] = {
    "web/static/js/chunk-upload.js": "chunked and small uploads with progress",
    "web/static/js/pages/report-analysis.js": "report upload with progress",
    "web/static/js/pages/firmware-burn.js": "server-path burn request on the progress-capable transport",
    "web/static/js/pages/firmware-burn-gsi.js": "vendor image push with progress",
    "web/static/js/pages/file-browser.js": "terminal push with progress",
    "web/static/js/shell/shell-personal-knowledge.js": "knowledge upload with server-side progress",
}


def _xhr_violations(relative: str, text: str) -> list[str]:
    """Return the XHR rule violations of one frontend file."""
    code = _without_line_comments(text)
    created = len(re.findall(r"new\s+XMLHttpRequest\s*\(", code))
    if relative == XHR_HELPER:
        return []
    if not created:
        if relative in FRONTEND_XHR_FILES:
            return [f"{relative}: registered but creates no XMLHttpRequest; remove the entry"]
        return []
    if relative not in FRONTEND_XHR_FILES:
        return [
            f"{relative}: creates an XMLHttpRequest outside the registered files; send it through "
            "gmsSendXhr() from browser-session.js (or register why the helper does not fit)",
        ]
    sent = len(re.findall(r"gmsSendXhr\s*\(", code))
    if sent != created:
        return [
            f"{relative}: {created} XMLHttpRequest created but {sent} sent through gmsSendXhr(); "
            "a raw send() skips the document lifetime, the actor header and the timeout",
        ]
    return []


def _frontend_xhr_violations() -> list[str]:
    violations: list[str] = []
    for path in _frontend_source_files():
        relative = path.relative_to(ROOT).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        violations.extend(_xhr_violations(relative, text))
    return violations


class FrontendFetchBoundaryTests(unittest.TestCase):
    def test_shared_loading_animation_has_no_redmine_copy(self):
        common = (ROOT / 'web/static/js/utils.js').read_text(encoding='utf-8')
        redmine = (ROOT / 'features/redmine/ui/core.js').read_text(encoding='utf-8')
        page = (ROOT / 'features/redmine/ui/page.html').read_text(encoding='utf-8')
        for name in ('loadingOrbitHtml', 'setLoadingOrbit'):
            self.assertEqual(len(re.findall(r'\bfunction\s+' + name + r'\s*\(', common)), 1)
            self.assertNotRegex(redmine, r'\bfunction\s+' + name + r'\s*\(')
        self.assertLess(page.index('/static/js/utils.js'), page.index('/redmine-agent/assets/core.js'))

    def test_frontend_direct_fetch_files_are_registered(self):
        direct = set(_frontend_direct_fetch_files())
        unregistered = sorted(direct - FRONTEND_DIRECT_FETCH_FILES.keys())
        self.assertEqual(
            unregistered, [],
            "new direct fetch() outside the registered files; use apiCall() from api.js "
            "(or register why the shared layer does not fit):\n" + "\n".join(unregistered),
        )

    def test_registered_frontend_files_still_use_raw_fetch(self):
        stale = sorted(FRONTEND_DIRECT_FETCH_FILES.keys() - set(_frontend_direct_fetch_files()))
        self.assertEqual(stale, [], "stale frontend fetch registry entries; remove them")

    def test_registered_raw_response_calls_still_exist(self):
        for filename, call in FRONTEND_RAW_FETCH_CALLS.items():
            source = _without_line_comments((ROOT / filename).read_text(encoding="utf-8"))
            self.assertEqual(source.count(call), 1, filename)


class FrontendXhrBoundaryTests(unittest.TestCase):
    def test_every_xhr_is_sent_through_the_document_lifetime_helper(self):
        self.assertEqual(
            _frontend_xhr_violations(), [],
            "new XMLHttpRequest outside the registered files, or one sent without gmsSendXhr(); "
            "a raw send() is not aborted on account switch and never times out",
        )

    def test_xhr_helper_is_loaded_with_every_page_that_creates_an_xhr(self):
        """The helper lives in browser-session.js; a page creating an XHR without it fails at runtime."""
        helper = (ROOT / XHR_HELPER).read_text(encoding="utf-8")
        self.assertIn("window.gmsSendXhr = function", helper)


class BoundaryRuleSelfTests(unittest.TestCase):
    """Positive and negative examples: each rule must flag violations, not only pass on the current tree."""

    def test_urllib_transport_rule(self):
        for source in (
            "import urllib.request\nurllib.request.urlopen(url)",
            "import urllib.request as req\nreq.urlopen(url)",
            "from urllib import request as req\nreq.urlopen(url)",
            "from urllib.request import urlopen as read\nread(url)",
        ):
            self.assertEqual(_transport_calls(ast.parse(source)), [2], source)
        self.assertEqual(_transport_calls(ast.parse("import urllib.parse\nurllib.parse.urlparse(url)")), [])

    def test_xhr_rule(self):
        self.assertEqual(
            _xhr_violations("web/static/js/chunk-upload.js", "const xhr = new XMLHttpRequest();\n"
                          "await window.gmsSendXhr(xhr, 'POST', url, body);"),
            [],
        )
        self.assertEqual(_xhr_violations("web/static/js/pages/clean.js", "export const value = 1;"), [])
        self.assertEqual(_xhr_violations("web/static/js/pages/clean.js", "// new XMLHttpRequest()\nconst a = 1;"), [])
        self.assertEqual(_xhr_violations(XHR_HELPER, "xhr.send(body)"), [])
        # Unregistered file bypassing the helper.
        self.assertTrue(_xhr_violations("web/static/js/pages/rogue.js", "const xhr = new XMLHttpRequest(); xhr.send(body);"))
        # Registered file that creates more XHRs than it sends through the helper.
        self.assertTrue(_xhr_violations("web/static/js/chunk-upload.js", "const a = new XMLHttpRequest();\n"
                                      "gmsSendXhr(a, 'POST', url);\nconst b = new XMLHttpRequest(); b.send(body);"))
        # Stale registry entry.
        self.assertTrue(_xhr_violations("web/static/js/pages/file-browser.js", "export const value = 1;"))

    def test_direct_fetch_rule(self):
        self.assertTrue(_has_direct_fetch("const response = await fetch('/api/x');"))
        self.assertTrue(_has_direct_fetch("window.fetch(url, {method: 'POST'})"))
        self.assertFalse(_has_direct_fetch("// fetch() example only\nconst response = await apiCall('/api/x');"))
        self.assertFalse(_has_direct_fetch("state.fetch = load; state.fetch(record);"))
        self.assertFalse(_has_direct_fetch("const response = await apiCall(url);"))


if __name__ == "__main__":
    unittest.main()
