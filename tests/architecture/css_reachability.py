"""Every declared CSS class must be reachable from first-party markup or code.

A class that nothing renders is dead weight: it survives review because it
looks intentional, and it silently drifts away from the token system. This gate
resolves each declared class against

* a literal token anywhere in first-party JS/HTML/Python, or
* a composed name: a shorter prefix of the class appears in source
  immediately followed by a quote, backtick or ``${`` — the markup builds
  ``log-${type}``, ``is-${tone}``, ``arch-scene-node--${tone}`` and friends.

Names a vendored library emits are exempt by documented prefix, never by file
or by selector.
"""

from __future__ import annotations

import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
CSS_DIR = ROOT / 'web/static/css'
SOURCE_ROOTS = ('web', 'features')
SOURCE_SUFFIXES = frozenset({'.js', '.html', '.py'})
SKIP_PARTS = frozenset({'node_modules', 'vendor', '__pycache__', 'dist', 'artifacts'})

# Classes a vendored library emits on DOM it builds itself. A theme may style
# them, but no first-party file names them, and a gate cannot invent a reference
# that only the library creates.
VENDOR_GENERATED_PREFIXES = (
    'hljs-',            # highlight.js markup
    'xterm-',           # xterm.js terminal viewport and rows
)


def _source_blob() -> str:
    chunks: list[str] = []
    for base in SOURCE_ROOTS:
        for path in (ROOT / base).rglob('*'):
            if not path.is_file() or path.suffix not in SOURCE_SUFFIXES:
                continue
            if SKIP_PARTS & set(path.relative_to(ROOT).parts):
                continue
            try:
                chunks.append(path.read_text(encoding='utf-8', errors='ignore'))
            except OSError:
                continue
    return '\n'.join(chunks)


def _declared_classes(css: str) -> set[str]:
    without_comments = re.sub(r'/\*.*?\*/', ' ', css, flags=re.S)
    without_urls = re.sub(r'url\([^)]*\)', ' ', without_comments)
    return {match.group(1) for match in re.finditer(r'\.(-?[A-Za-z_][\w-]*)', without_urls)}


def _dynamic_markers(blob: str) -> set[str]:
    """Prefixes the source concatenates a value onto."""
    return {
        match.group(1)
        for match in re.finditer(r'([A-Za-z][\w-]*?[-_]{1,2})(?=[\'"`$])', blob)
    }


def _is_reachable(name: str, tokens: set[str], markers: set[str]) -> bool:
    if name in tokens:
        return True
    if name.startswith(VENDOR_GENERATED_PREFIXES):
        return True
    parts = name.split('-')
    for cut in range(1, len(parts)):
        if '-'.join(parts[:cut]) + '-' in markers:
            return True
    head, separator, _tail = name.rpartition('__')
    if separator and f'{head}__' in markers:
        return True
    return False


def unreferenced_classes() -> dict[str, list[str]]:
    """Declared classes that neither markup nor composition can produce."""
    blob = _source_blob()
    tokens = set(re.findall(r'[A-Za-z_][\w-]*', blob))
    markers = _dynamic_markers(blob)
    report: dict[str, list[str]] = {}
    for path in sorted(CSS_DIR.rglob('*.css')):
        declared = _declared_classes(path.read_text(encoding='utf-8', errors='ignore'))
        dead = sorted(
            name for name in declared if not _is_reachable(name, tokens, markers)
        )
        if dead:
            report[path.relative_to(ROOT).as_posix()] = dead
    return report
