"""Deterministic right-margin wrap repair for native PDF code blocks."""

from __future__ import annotations

import re


_DETERM_HASH_IDENT_END_RE = re.compile(r'[A-Za-z0-9_.$]+#[A-Za-z0-9_]{8,}$')
_DETERM_IDENT_CONT_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_\[\]]*$')
_DETERM_SUITE_RE = re.compile(r'^(?:[A-Z][a-z]+(?:Test|Cases|Host|Suite|Tests|Module)|(?:cts|gts|vts|sts|wvts)_[a-z0-9_]+)')
_DETERM_INTERVAL_END_RE = re.compile(r'[\[(][^\]\)\n]{1,80},\s*$')
_DETERM_INTERVAL_CLOSE_RE = re.compile(r'^(?:[\s+-]*\d+(?:\.\d+)?|[A-Za-z_][A-Za-z0-9_]*=[^\]\)\n]{1,24})\s*[\])]')
_DETERM_CJK_COMMENT_END_RE = re.compile(r'(?:\\\s+#{1,2}|\s{2,}##)\s*\S.*[\u4e00-\u9fff]$')
_DETERM_CLI_STARTERS = frozenset({
    'adb', 'awk', 'cat', 'cd', 'chmod', 'chown', 'cp', 'echo', 'export', 'fastboot',
    'find', 'git', 'grep', 'if', 'import', 'java', 'ls', 'make', 'mkdir', 'mv',
    'python', 'python3', 'return', 'rm', 'sed', 'set', 'sh', 'sudo', 'while',
})
_DETERM_NON_CONT_PREFIX_RE = re.compile(r'^(?:#|//|-|\+|\*|\$|报错|关键|解决|说明|测试|当前|若|将|注意|生成|结果|备注)')


def repair_deterministic_code_text(text: str) -> str:
    """Join unambiguous PDF right-margin wraps inside code blocks without altering content."""
    lines = text.splitlines()
    if len(lines) < 2:
        return text
    merged: list[str] = []
    idx = 0
    while idx < len(lines):
        curr = lines[idx]
        while idx + 1 < len(lines):
            curr_r = curr.rstrip()
            nxt = lines[idx + 1]
            nxt_s = nxt.strip()
            if not curr_r or not nxt_s or nxt.startswith((' ', '\t')):
                break
            first_tok = nxt_s.split()[0].rstrip(':;=({[.,').lower()
            if (
                len(curr_r) >= 45
                and _DETERM_HASH_IDENT_END_RE.search(curr_r)
                and _DETERM_IDENT_CONT_RE.match(nxt_s)
                and not _DETERM_SUITE_RE.match(nxt_s)
                and first_tok not in _DETERM_CLI_STARTERS
            ):
                curr = curr_r + nxt_s
                idx += 1
                continue
            if _DETERM_INTERVAL_END_RE.search(curr_r) and _DETERM_INTERVAL_CLOSE_RE.match(nxt_s):
                curr = curr_r + ' ' + nxt_s
                idx += 1
                continue
            if (
                _DETERM_CJK_COMMENT_END_RE.search(curr_r)
                and len(nxt_s) <= 32
                and len(nxt_s.split()) <= 2
                and '=' not in nxt_s
                and ':=' not in nxt_s
                and first_tok not in _DETERM_CLI_STARTERS
                and not _DETERM_NON_CONT_PREFIX_RE.match(nxt_s)
            ):
                sep = '' if '\u4e00' <= nxt_s[0] <= '\u9fff' else ' '
                curr = curr_r + sep + nxt_s
                idx += 1
                continue
            break
        merged.append(curr)
        idx += 1
    return '\n'.join(merged)


__all__ = ['repair_deterministic_code_text']
