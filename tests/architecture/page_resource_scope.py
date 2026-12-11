"""One resource registry for every page, tab, dialog and dynamic DOM owner.

The static rules here are call-relationship checks, not string matches: a
resource created inside a function must be registered from that same function
body, whichever line it happens to sit on. Line windows were the previous
approximation and accepted a registration that belonged to a neighbouring
handler. Runtime accounting lives in ``tests/runtime_ui/test_resource_lifecycle``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
REGISTRY = ROOT / 'web/static/js/embedded-ui/resource-registry.js'
# Files that implement the registry itself or own their socket lifecycle before
# a page scope exists.
REGISTRY_EXEMPT = {
    'web/static/js/browser-session.js',
    'web/static/js/embedded-ui/resource-registry.js',
}


def _first_party_js_files() -> list[Path]:
    return sorted(
        [
            *(path for path in (ROOT / 'web/static/js').rglob('*.js')
              if '/vendor/' not in path.relative_to(ROOT).as_posix()),
            *(ROOT / 'features').glob('*/ui/*.js'),
            *(ROOT / 'features').glob('*/*/ui/*.js'),
        ]
    )


@dataclass(frozen=True)
class _Scope:
    """One brace-delimited block and the offsets it covers."""

    start: int
    end: int


def _code_without_literals(text: str) -> str:
    """Blank out comments and string/template literals, keeping offsets stable."""
    out = list(text)
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == '/' and index + 1 < length and text[index + 1] == '/':
            while index < length and text[index] != '\n':
                out[index] = ' '
                index += 1
            continue
        if char == '/' and index + 1 < length and text[index + 1] == '*':
            out[index] = out[index + 1] = ' '
            index += 2
            while index < length and not (text[index] == '*' and index + 1 < length and text[index + 1] == '/'):
                out[index] = ' '
                index += 1
            if index < length:
                out[index] = out[index + 1] = ' '
                index += 2
            continue
        if char in '"\'`':
            quote = char
            out[index] = ' '
            index += 1
            while index < length:
                if text[index] == '\\':
                    out[index] = ' '
                    if index + 1 < length:
                        out[index + 1] = ' '
                    index += 2
                    continue
                if text[index] == quote:
                    out[index] = ' '
                    index += 1
                    break
                if text[index] != '\n':
                    out[index] = ' '
                index += 1
            continue
        index += 1
    return ''.join(out)


def blocks_of(text: str) -> list[_Scope]:
    """Every brace block in the file, innermost lookup done by size."""
    code = _code_without_literals(text)
    stack: list[int] = []
    blocks: list[_Scope] = []
    for index, char in enumerate(code):
        if char == '{':
            stack.append(index)
        elif char == '}' and stack:
            blocks.append(_Scope(stack.pop(), index))
    return blocks


def _enclosing_scope(blocks: list[_Scope], offset: int) -> _Scope | None:
    """The innermost block that contains ``offset``."""
    best: _Scope | None = None
    for block in blocks:
        if block.start < offset < block.end and (best is None or block.start > best.start):
            best = block
    return best


def scope_text(text: str, offset: int, blocks: list[_Scope]) -> str:
    scope = _enclosing_scope(blocks, offset)
    return text if scope is None else text[scope.start:scope.end]


def creation_sites(pattern: str, text: str) -> list[re.Match[str]]:
    return [match for match in re.finditer(pattern, text) if not _in_comment(text, match.start())]


def _in_comment(text: str, offset: int) -> bool:
    line_start = text.rfind('\n', 0, offset) + 1
    line = text[line_start:offset]
    stripped = line.lstrip()
    return stripped.startswith('//') or stripped.startswith('*') or stripped.startswith('/*')


def line_of(text: str, offset: int) -> int:
    """1-based line number of ``offset`` for a readable offender label."""
    return text.count('\n', 0, offset) + 1


def assignment_before(text: str, offset: int, construction: str) -> re.Match[str] | None:
    """The ``name = ...`` binding whose construction starts at ``offset``.

    The variable is declared before the constructor call, so the search has to
    look back from the call site instead of forward from it.
    """
    window = text[max(0, offset - 200):offset + len(construction) + 40]
    pattern = rf'([A-Za-z_$][\w$.]*)\s*=\s*(?:Object\.assign\(\s*)?(?:window\.)?{construction}\s*\('
    return re.search(pattern, window)
