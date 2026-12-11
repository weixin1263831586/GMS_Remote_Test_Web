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

from tests.architecture.test_http_client_boundary import _frontend_source_files


ROOT = Path(__file__).resolve().parents[2]
SESSION_MODULE = 'web/static/js/browser-session.js'
_RAW_TRANSPORT = re.compile(r'\b(?:fetch\s*\(|new\s+(?:(?:window|globalThis)\.)?(?:XMLHttpRequest|WebSocket)\s*\()')


def _js_files() -> list[Path]:
    return [path for path in _frontend_source_files() if path.relative_to(ROOT).as_posix() != SESSION_MODULE]


def _code_without_comments_or_strings(text: str) -> str:
    """Keep line breaks and drop comments plus quoted text.

    Page-scope ``{page}`` coverage is a separate rule: identity and elevation
    reads stay document-scoped and are not required to pass a page token.
    """
    out: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        character = text[index]
        nxt = text[index + 1] if index + 1 < length else ''
        if character == '/' and nxt == '/':
            while index < length and text[index] != '\n':
                out.append(' ')
                index += 1
            continue
        if character == '/' and nxt == '*':
            out.append('  ')
            index += 2
            while index < length and not (text[index] == '*' and index + 1 < length and text[index + 1] == '/'):
                out.append('\n' if text[index] == '\n' else ' ')
                index += 1
            if index < length:
                out.append('  ')
                index += 2
            continue
        if character in {"'", '"', '`'}:
            quote = character
            out.append(' ')
            index += 1
            while index < length:
                if text[index] == '\\':
                    out.append(' ')
                    index += 1
                    if index < length:
                        out.append('\n' if text[index] == '\n' else ' ')
                        index += 1
                    continue
                if text[index] == quote:
                    out.append(' ')
                    index += 1
                    break
                out.append('\n' if text[index] == '\n' else ' ')
                index += 1
            continue
        out.append(character)
        index += 1
    return ''.join(out)


class FrontendRequestScopeTests(unittest.TestCase):
    def test_no_raw_transport_outside_the_session_module(self):
        offenders = []
        for path in _js_files():
            source = path.read_text(encoding='utf-8')
            code = _code_without_comments_or_strings(source)
            for match in _RAW_TRANSPORT.finditer(code):
                number = source.count('\n', 0, match.start()) + 1
                line = source.splitlines()[number - 1]
                offenders.append(f'{path.relative_to(ROOT)}:{number}: {line.strip()[:90]}')
        self.assertEqual(
            offenders,
            [],
            'raw fetch/XMLHttpRequest/WebSocket outside browser-session.js; use '
            'GmsApi.requestJson / gmsCreateXhr / the shared socket helper:\n' + '\n'.join(offenders),
        )

    def test_response_json_is_never_unwrapped_outside_request_json(self):
        offenders = []
        pattern = re.compile(r'requestRaw\([\s\S]{0,400}?\)\s*\.then\(\s*\w+\s*=>\s*\w+\.json\(\)')
        for path in _js_files():
            text = _code_without_comments_or_strings(path.read_text(encoding='utf-8'))
            for match in pattern.finditer(text):
                line = text.count('\n', 0, match.start()) + 1
                offenders.append(f'{path.relative_to(ROOT)}:{line}')
        self.assertEqual(
            offenders,
            [],
            'requestRaw(...).then(r => r.json()) skips the identity re-check; '
            'use GmsApi.requestJson (add {page} for a page-scoped read):\n' + '\n'.join(offenders),
        )


if __name__ == '__main__':
    unittest.main()
