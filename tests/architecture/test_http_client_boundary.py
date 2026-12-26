"""Track existing HTTP transport constructors at their exact call sites."""

from __future__ import annotations

import ast
import re
import unittest
from collections import Counter
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
# Production roots plus the maintained maintenance/deployment scripts: a script
# that talks to a Controller or the Partner site is a production entry point for
# transport policy, retries and error classification, not an exception.
SCAN_DIRS = ("features", "foundation", "worker", "bootstrap", "scripts", "tools/scripts")

# Each row identifies one existing construction site by file, qualified
# function and constructor. Repeated identical calls also fail the gate.
REGISTERED_TRANSPORTS = {
    ("foundation/net/outbound_aiohttp.py", "create_async_http_session", "aiohttp.ClientSession"):
        "Authoritative async HTTP client factory",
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
                if "tests" in path.relative_to(ROOT).parts or relative == "foundation/net/outbound.py":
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


# Only the shared browser transport may construct native XHRs. Business
# modules may attach progress listeners, but must submit the same handle
# through gmsSendXhr. No file-level exception registry is needed.
XHR_HELPER = "web/static/js/browser-session.js"
CLIPBOARD_HELPER = "web/static/js/utils.js"
_DIRECT_CLIPBOARD_WRITE = re.compile(r"\bnavigator\s*\.\s*clipboard(?:\?\.|\.)\s*writeText\s*\(")


def _xhr_violations(relative: str, text: str) -> list[str]:
    code = _without_line_comments(text)
    if relative == XHR_HELPER:
        return []
    if re.search(r"\bnew\s+(?:window\.)?XMLHttpRequest\s*\(", code):
        return [f"{relative}: native XHR construction outside browser-session.js"]
    created = re.findall(r"\b(?:const|let|var)\s+(\w+)\s*=\s*(?:window\.)?gmsCreateXhr\s*\(", code)
    all_created = re.findall(r"\bgmsCreateXhr\s*\(", code)
    sent = re.findall(r"\bgmsSendXhr\s*\(\s*(\w+)\s*,", code)
    if len(all_created) != len(created) or sorted(created) != sorted(sent):
        return [f"{relative}: each gmsCreateXhr handle must use gmsSendXhr"]
    for handle in set(created):
        if re.search(rf"\b{re.escape(handle)}\s*\.\s*(?:open|send)\s*\(", code):
            return [f"{relative}: raw XHR open/send bypasses shared transport"]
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


def _clipboard_write_violations(relative: str, text: str) -> list[str]:
    if relative == CLIPBOARD_HELPER:
        return []
    violations: list[str] = []
    for lineno, line in enumerate(_without_line_comments(text).splitlines(), start=1):
        if _DIRECT_CLIPBOARD_WRITE.search(line):
            violations.append(
                f"{relative}:{lineno}: direct navigator.clipboard.writeText bypasses copyTextToClipboard"
            )
    return violations


def _frontend_clipboard_write_violations() -> list[str]:
    violations: list[str] = []
    for path in _frontend_source_files():
        relative = path.relative_to(ROOT).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        violations.extend(_clipboard_write_violations(relative, text))
    return violations


class FrontendFetchBoundaryTests(unittest.TestCase):
    def test_shared_loading_animation_has_no_redmine_copy(self):
        common = (ROOT / 'web/static/js/utils.js').read_text(encoding='utf-8')
        redmine = (ROOT / 'features/redmine/ui/core.js').read_text(encoding='utf-8')
        cluster_lib = (ROOT / 'features/cluster/ui/library.js').read_text(encoding='utf-8')
        page = (ROOT / 'features/redmine/ui/page.html').read_text(encoding='utf-8')
        for name in ('loadingOrbitHtml', 'setLoadingOrbit', 'formatBytes'):
            self.assertEqual(len(re.findall(r'\bfunction\s+' + name + r'\s*\(', common)), 1)
            self.assertNotRegex(redmine, r'\bfunction\s+' + name + r'\s*\(')
        self.assertNotRegex(cluster_lib, r'\bfunction\s+formatBytes\s*\(')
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
            "native XHR outside the shared factory, or a handle sent without gmsSendXhr(); "
            "a raw send() is not aborted on account switch and never times out",
        )

    def test_xhr_helper_is_loaded_with_every_page_that_creates_an_xhr(self):
        """The helper lives in browser-session.js; a page creating an XHR without it fails at runtime."""
        helper = (ROOT / XHR_HELPER).read_text(encoding="utf-8")
        self.assertIn("window.gmsSendXhr = function", helper)
        self.assertIn("window.gmsCreateXhr = function", helper)
        self.assertEqual(len(re.findall(r"new\s+XMLHttpRequest\s*\(", helper)), 1)


class FrontendClipboardBoundaryTests(unittest.TestCase):
    def test_clipboard_writes_use_shared_helper(self):
        self.assertEqual(
            _frontend_clipboard_write_violations(),
            [],
            "Use copyTextToClipboard() from web/static/js/utils.js so HTTP deployments "
            "keep execCommand fallback and uniform error handling",
        )

    def test_shared_clipboard_helper_exposes_single_write_boundary(self):
        helper = (ROOT / CLIPBOARD_HELPER).read_text(encoding="utf-8")
        self.assertIn("function copyTextToClipboard(text)", helper)
        self.assertEqual(len(_DIRECT_CLIPBOARD_WRITE.findall(_without_line_comments(helper))), 1)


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
        page = "web/static/js/pages/example.js"
        self.assertEqual(_xhr_violations(page, "const xhr = window.gmsCreateXhr();\n"
                                        "await window.gmsSendXhr(xhr, 'POST', url, body);"), [])
        self.assertEqual(_xhr_violations(page, "export const value = 1;"), [])
        self.assertEqual(_xhr_violations(page, "// new XMLHttpRequest()\nconst a = 1;"), [])
        self.assertEqual(_xhr_violations(XHR_HELPER, "xhr.send(body)"), [])
        self.assertTrue(_xhr_violations(page, "const xhr = new XMLHttpRequest();"))
        self.assertTrue(_xhr_violations(page, "const a = window.gmsCreateXhr();\n"
                                       "gmsSendXhr(b, 'POST', url);"))
        self.assertTrue(_xhr_violations(page, "const a = window.gmsCreateXhr();\n"
                                       "gmsSendXhr(a, 'POST', url); a.send(body);"))
        self.assertTrue(_xhr_violations(page, "const a = window.gmsCreateXhr();"))

    def test_direct_fetch_rule(self):
        self.assertTrue(_has_direct_fetch("const response = await fetch('/api/x');"))
        self.assertTrue(_has_direct_fetch("window.fetch(url, {method: 'POST'})"))
        self.assertFalse(_has_direct_fetch("// fetch() example only\nconst response = await apiCall('/api/x');"))
        self.assertFalse(_has_direct_fetch("state.fetch = load; state.fetch(record);"))
        self.assertFalse(_has_direct_fetch("const response = await apiCall(url);"))

    def test_clipboard_write_rule(self):
        page = "web/static/js/pages/example.js"
        self.assertEqual(_clipboard_write_violations(page, "await copyTextToClipboard(value);"), [])
        self.assertEqual(_clipboard_write_violations(page, "// navigator.clipboard.writeText(value);"), [])
        self.assertEqual(_clipboard_write_violations(CLIPBOARD_HELPER, "navigator.clipboard.writeText(value);"), [])
        self.assertTrue(_clipboard_write_violations(page, "await navigator.clipboard.writeText(value);"))
        self.assertTrue(_clipboard_write_violations(page, "navigator.clipboard?.writeText(value);"))


if __name__ == "__main__":
    unittest.main()
