"""Architecture rule: browser reads go through the shared request scope.

``browser-session.js`` already owns cancellation, identity re-checks and the
actor header. Two escapes defeat it and both used to appear in page scripts:

* ``requestRaw(...).then(r => r.json())`` bypasses ``GmsApi.requestJson``, so a
  response that arrives after an account switch is never re-checked against the
  active identity;
* a raw ``fetch``/``XMLHttpRequest``/``WebSocket`` outside the session module
  gets no document cancellation at all.

``GmsApi.requestJson(url, {page})`` resolves the page lifecycle signal, so a
read dies on the next page switch instead of landing in a page the user left.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
STATIC_JS = ROOT / "web/static/js"
SESSION_MODULE = "browser-session.js"
# Vendored bundles are third-party code.
SKIP_DIRS = {"vendor"}
_RAW_TRANSPORT = re.compile(r"\b(?:fetch\s*\(|new\s+XMLHttpRequest\s*\(|new\s+WebSocket\s*\()")


# The session module patches window.WebSocket to register every same-origin
# socket for document cancellation, so a page may construct one. It may not
# reach around the patch with an explicit nativeTransport or a comment.
_ALLOWED_SOCKET_FILES = {
    "shell/aoa-live-screen.js",
    "shell/shell-terminal-workspace.js",
    "shell/shell-terminal.js",
    "shell/websocket-manager.js",
}


def _js_files() -> list[Path]:
    return [
        path for path in sorted(STATIC_JS.rglob("*.js"))
        if not SKIP_DIRS & set(path.relative_to(STATIC_JS).parts)
        and path.name != SESSION_MODULE
    ]


class FrontendRequestScopeTests(unittest.TestCase):
    def test_no_raw_transport_outside_the_session_module(self):
        offenders = []
        for path in _js_files():
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                # A comment may mention fetch(); code may not call it.
                code = line.split("//", 1)[0]
                match = _RAW_TRANSPORT.search(code)
                if not match:
                    continue
                relative = path.relative_to(STATIC_JS).as_posix()
                if match.group(0).startswith("new") and "WebSocket" in match.group(0) \
                        and relative in _ALLOWED_SOCKET_FILES:
                    continue  # registered by the patched constructor
                offenders.append(f"{path.relative_to(ROOT)}:{number}: {line.strip()[:90]}")
        self.assertEqual(
            offenders, [],
            "raw fetch/XMLHttpRequest/WebSocket outside browser-session.js; use "
            "GmsApi.requestJson / gmsCreateXhr / the shared socket helper:\n"
            + "\n".join(offenders),
        )

    def test_response_json_is_never_unwrapped_outside_request_json(self):
        offenders = []
        pattern = re.compile(r"requestRaw\([\s\S]{0,400}?\)\s*\.then\(\s*\w+\s*=>\s*\w+\.json\(\)")
        for path in _js_files():
            text = path.read_text(encoding="utf-8")
            for match in pattern.finditer(text):
                line = text.count("\n", 0, match.start()) + 1
                offenders.append(f"{path.relative_to(ROOT)}:{line}")
        self.assertEqual(
            offenders, [],
            "requestRaw(...).then(r => r.json()) skips the identity re-check; "
            "use GmsApi.requestJson (add {page} for a page-scoped read):\n"
            + "\n".join(offenders),
        )


if __name__ == "__main__":
    unittest.main()
