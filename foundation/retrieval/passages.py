"""Revision-independent, offset-preserving passages for document retrieval."""

from __future__ import annotations

import re
from bisect import bisect_right
from dataclasses import dataclass


PASSAGE_LAYOUT = "sections-v1"
PASSAGE_SIZE = 1200
PASSAGE_OVERLAP = 200
_HEADING = re.compile(r"^[ \t]{0,3}(#{1,6})[ \t]+(.+?)\s*$")
_FENCE = re.compile(r"^[ \t]{0,3}(\x60{3,}|~{3,})")
_TABLE = re.compile(r"^\s*\|.*\|?\s*$")


@dataclass(frozen=True)
class DocumentPassage:
    start: int
    end: int
    heading: str


def _sections(text: str):
    headings: list[tuple[int, str]] = []
    section_start = 0
    position = 0
    breaks: list[int] = []
    fence = ""
    table = False
    for line in text.splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        marker = _FENCE.match(stripped)
        heading = _HEADING.match(stripped) if not fence and not marker else None
        if heading:
            if position > section_start:
                yield section_start, position, " / ".join(title for _, title in headings), breaks
            level = len(heading[1])
            while headings and headings[-1][0] >= level:
                headings.pop()
            headings.append((level, heading[2].strip()))
            section_start, breaks = position, []
        if marker:
            mark = marker[1]
            if not fence:
                breaks.append(position)
                fence = mark
            elif mark[0] == fence[0] and len(mark) >= len(fence) and not stripped[marker.end():].strip():
                fence = ""
                breaks.append(position + len(line))
        elif not fence:
            is_table = bool(_TABLE.match(stripped))
            if is_table != table:
                breaks.append(position)
            table = is_table
            if not table and not stripped.strip():
                breaks.append(position + len(line))
        position += len(line)
    if position > section_start:
        yield section_start, position, " / ".join(title for _, title in headings), breaks


def split_document(
    text: str, *, size: int = PASSAGE_SIZE, overlap: int = PASSAGE_OVERLAP,
) -> list[DocumentPassage]:
    """Keep headings and small fenced/table blocks intact where the size permits.

    Offsets always address the original supplied string. Long sections fall back
    to line/word boundaries or a hard cut; overlap never crosses a heading.
    """
    if size < 32 or not 0 <= overlap < size // 2:
        raise ValueError("Invalid passage size or overlap")
    passages = []
    for first, stop, heading, breaks in _sections(text):
        boundaries = sorted(set(point for point in breaks if first < point < stop))
        start = first
        while start < stop:
            ceiling = min(start + size, stop)
            end = ceiling
            structural = False
            if ceiling < stop:
                idx = bisect_right(boundaries, ceiling) - 1
                if idx >= 0 and boundaries[idx] >= start + size // 2:
                    end = boundaries[idx]
                    structural = True
                else:
                    tail = text[start + size // 2:ceiling]
                    candidates = list(re.finditer(r"\s+|[。！？；]", tail))
                    if candidates:
                        end = start + size // 2 + candidates[-1].end()
            if text[start:end].strip():
                passages.append(DocumentPassage(start, end, heading))
            if end == stop:
                break
            start = end if structural else max(start + 1, end - overlap)
    return passages


def passage_match(text: str, heading: str, query: str, terms: list[str]):
    """Reward precise phrases and distinct terms rather than repeated boilerplate."""
    body = text.casefold()
    path = heading.casefold()
    phrase = query.strip().casefold()

    def present(term, value):
        if term.isascii() and re.search(r"[a-z0-9]", term):
            return bool(re.search(r"(?<![a-z0-9_])" + re.escape(term) + r"(?![a-z0-9_])", value))
        return term in value

    distinct = list(dict.fromkeys(term.casefold() for term in terms if term.strip()))
    matched = [term for term in distinct if present(term, body)]
    heading_matches = [term for term in distinct if present(term, path)]
    exact = bool(phrase and present(phrase, body))
    score = sum(1 + min(len(term), 24) / 24 for term in matched)
    score += sum(.4 for term in heading_matches)
    score += 3 if exact else 0
    return score, matched, exact
