"""Shared structural document index: offsets, hierarchy and atomic blocks."""
from __future__ import annotations

import re
from dataclasses import dataclass

from .passages import _sections


STRUCTURE_LAYOUT = "structure-v2"
_FENCE = re.compile(r"^[ \t]{0,3}(\x60{3,}|~{3,})(.*)$")
_DIVIDER = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$")
_COMMAND = re.compile(r"^\s*(?:\$\s+)?(?:adb|fastboot|getprop|setprop|shell|lunch|make|export|cd|python3?|bash|sh)\b")
_STEP = re.compile(r"^\s*(?:\d+[.)、]|[-*+])\s+")


@dataclass(frozen=True)
class StructuralSpan:
    start: int
    end: int
    heading: str
    kind: str


def document_structure(text: str) -> list[StructuralSpan]:
    """Index headings and complete blocks without copying document contents."""
    result = []
    for first, stop, heading, _ in _sections(text):
        result.append(StructuralSpan(first, stop, heading, "section"))
        lines = text[first:stop].splitlines(keepends=True)
        offsets = [first]
        for line in lines:
            offsets.append(offsets[-1] + len(line))
        i = 0
        while i < len(lines):
            opening = _FENCE.match(lines[i].rstrip("\r\n"))
            if opening:
                marker = opening[1]
                j = i + 1
                while j < len(lines):
                    closing = _FENCE.match(lines[j].rstrip("\r\n"))
                    if closing and closing[1][0] == marker[0] and len(closing[1]) >= len(marker) and not closing[2].strip():
                        j += 1
                        break
                    j += 1
                language = opening[2].strip().casefold()
                kind = "command" if language in {"bash", "sh", "shell", "zsh", "cmd", "powershell"} else "code"
            elif (i + 1 < len(lines) and "|" in lines[i]
                  and _DIVIDER.fullmatch(lines[i + 1].rstrip("\r\n"))):
                j = i + 2
                while j < len(lines) and "|" in lines[j] and lines[j].strip():
                    j += 1
                kind = "table"
            elif _COMMAND.match(lines[i]):
                j = i + 1
                while j < len(lines) and _COMMAND.match(lines[j]):
                    j += 1
                kind = "command"
            elif _STEP.match(lines[i]):
                j = i + 1
                while j < len(lines) and _STEP.match(lines[j]):
                    j += 1
                kind = "steps"
            else:
                i += 1
                continue
            result.append(StructuralSpan(offsets[i], offsets[j], heading, kind))
            i = j
    return result


# A short prose label is a logical boundary even inside a shell fence.
# Restrict recognition to lines with a trailing colon and no shell syntax.
_NOTE_LABEL = re.compile(r"^[ \t]*(?:[-*+][ \t]+)?(?P<label>[\w\u3400-\u9fff][\w\u3400-\u9fff \t()/（）+.-]{0,119})[：:][ \t]*$", re.UNICODE)
_NOTE_COMMAND = re.compile(r"^[ \t]*(?:\$\s+)?(?:adb|fastboot|getprop|setprop|settings|wm|am|pm|cmd|input|dumpsys|svc|logcat|git|make)\s+\S", re.I)


def labelled_command_spans(text: str, label: str, *, maximum: int = 1600) -> list[StructuralSpan]:
    """Locate literal command-note blocks, without changing document text or offsets.

    A following label, heading or closing/opening fence ends the note. Never
    return an incomplete oversized block or a note without an actual command.
    """
    wanted = label.strip().rstrip("？?。").casefold()
    if not wanted:
        return []
    lines = text.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    result = []
    for index, line in enumerate(lines):
        match = _NOTE_LABEL.fullmatch(line.rstrip("\r\n"))
        if not match or match["label"].strip().casefold() != wanted:
            continue
        end = index + 1
        while end < len(lines):
            candidate = lines[end].rstrip("\r\n")
            if _NOTE_LABEL.fullmatch(candidate) or _FENCE.match(candidate) or re.match(r"^[ \t]{0,3}#{1,6}[ \t]+", candidate):
                break
            end += 1
        while end > index + 1 and not lines[end - 1].strip():
            end -= 1
        start, stop = offsets[index], offsets[end]
        if stop - start <= maximum and any(_NOTE_COMMAND.match(row) for row in lines[index + 1:end]):
            result.append(StructuralSpan(start, stop, "", "labelled_command"))
    return result
