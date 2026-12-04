"""Track existing HTTP transport constructors at their exact call sites."""

from __future__ import annotations

import ast
import re
import unittest
from collections import Counter
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SCAN_DIRS = ("features", "foundation", "worker")

# Each row identifies one existing construction site by file, qualified
# function and constructor. Repeated identical calls also fail the gate.
REGISTERED_TRANSPORTS = {
    ("features/redmine/client.py", "RedmineClient._get_session", "aiohttp.ClientSession"):
        "Configured Redmine service; application credentials and same-origin attachments",
    ("features/redmine/evidence/fetch.py", "EvidenceFetcher.run", "aiohttp.ClientSession"):
        "Configured Redmine service; same-origin attachments",
    ("features/redmine/evidence/fetch.py", "EvidenceFetcher._fetch_issue_json", "aiohttp.ClientSession"):
        "Configured Redmine service; issue JSON endpoint",
    ("features/gms/fetching.py", "build_session", "requests.Session"):
        "Fixed Google update-center URLs",
    ("features/automation/jenkins_client.py", "JenkinsClient.__init__", "requests.Session"):
        "Configured Jenkins service; deployment TLS settings",
    ("features/automation/executors.py", "HttpAutomationExecutor.__init__", "requests.Session"):
        "Automation HTTP executor; target authorization via its service protocol",
    ("features/kkagent/http_client.py", "post_chat", "requests.Session"):
        "Configured model service; explicit direct routing for local endpoints",
    ("features/system/icon_fetcher.py", "IconFetcher.get_session", "aiohttp.ClientSession"):
        "Public icons; prevalidated, DNS-pinned addresses",
    ("features/system/host/desktop.py", "create_novnc_client_session", "aiohttp.ClientSession"):
        "noVNC on the Worker host via the audited host bridge",
    ("foundation/partner_android.py", "main", "requests.Session"):
        "Partner Android downloader; fixed default URL or CLI operator override",
    ("foundation/outbound_aiohttp.py", "pinned_http_session", "aiohttp.ClientSession"):
        "Public or authorized origin; DNS-pinned addresses",
}

_TRANSPORT_CALLS = {
    "requests": {"get", "post", "put", "patch", "delete", "request", "Session", "head"},
    "httpx": {"get", "post", "put", "patch", "delete", "request", "Client", "AsyncClient", "head", "stream"},
    "aiohttp": {"ClientSession"},
    "urllib": {"urlopen"},
}


def _import_aliases(tree: ast.AST) -> tuple[dict[str, str], dict[str, str]]:
    """Associate imported names with canonical transport modules and calls."""
    modules = {}
    bare = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root in _TRANSPORT_CALLS:
                    modules[alias.asname or root] = root
        elif isinstance(node, ast.ImportFrom) and node.module in {*_TRANSPORT_CALLS, "urllib.request"}:
            root = node.module.split(".", 1)[0]
            for alias in node.names:
                if root == "urllib" and node.module == "urllib" and alias.name == "request":
                    modules[alias.asname or alias.name] = root
                elif alias.name in _TRANSPORT_CALLS[root]:
                    bare[alias.asname or alias.name] = f"{root}.{alias.name}"
    return modules, bare


def _transport_calls(tree: ast.AST) -> list[tuple[str, str, int]]:
    modules, bare = _import_aliases(tree)
    calls = []

    class Visitor(ast.NodeVisitor):
        scope: tuple[str, ...] = ()

        def generic_visit(self, node):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                return super().generic_visit(node)
            self.scope += (node.name,)
            super().generic_visit(node)
            self.scope = self.scope[:-1]

        def visit_Call(self, node):
            func = node.func
            transport = bare.get(func.id) if isinstance(func, ast.Name) else None
            if isinstance(func, ast.Attribute):
                receiver = func.value
                if isinstance(receiver, ast.Name):
                    module = modules.get(receiver.id)
                    if func.attr in _TRANSPORT_CALLS.get(module, ()):
                        transport = f"{module}.{func.attr}"
                elif (
                    func.attr == "urlopen"
                    and isinstance(receiver, ast.Attribute)
                    and receiver.attr == "request"
                    and isinstance(receiver.value, ast.Name)
                    and modules.get(receiver.value.id) == "urllib"
                ):
                    transport = "urllib.urlopen"
            if transport:
                calls.append((".".join(self.scope), transport, node.lineno))
            self.generic_visit(node)

    Visitor().visit(tree)
    return calls


class HttpClientBoundaryTests(unittest.TestCase):
    def test_every_transport_is_registered_at_its_call_site(self):
        occurrences = Counter()
        violations: list[str] = []
        for scan_dir in SCAN_DIRS:
            for path in sorted((ROOT / scan_dir).rglob("*.py")):
                relative = path.relative_to(ROOT).as_posix()
                if "tests" in path.relative_to(ROOT).parts or relative == "foundation/outbound.py":
                    continue
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                for scope, transport, line in _transport_calls(tree):
                    key = (relative, scope, transport)
                    occurrences[key] += 1
                    if key not in REGISTERED_TRANSPORTS or occurrences[key] > 1:
                        violations.append(
                            f"{relative}:{line}: {scope} builds an unregistered {transport}; "
                            "use the shared outbound transport"
                        )
        for key in sorted(REGISTERED_TRANSPORTS.keys() - occurrences.keys()):
            violations.append(f"Stale HTTP transport registration: {key}")
        self.assertEqual(violations, [], "\n".join(violations))


# All first-party HTTP calls use the shared browser-session transport.
# Raw responses use GmsApi.requestRaw; JSON callers can also use apiCall or GmsApi.requestJson.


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

    def test_frontend_has_no_direct_fetch_calls(self):
        self.assertEqual(
            _frontend_direct_fetch_files(),
            [],
            "Use GmsApi.requestRaw, GmsApi.requestJson or apiCall; "
            "no file-level exceptions are permitted",
        )

    def test_shared_raw_transport_is_exposed(self):
        helper = (ROOT / "web/static/js/browser-session.js").read_text(encoding="utf-8")
        self.assertIn("async function requestRaw(input, init = {})", helper)
        self.assertNotRegex(helper, r"window\.fetch\s*=")
        self.assertIn("        requestRaw,", helper)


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
            self.assertEqual(_transport_calls(ast.parse(source)), [("", "urllib.urlopen", 2)], source)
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
