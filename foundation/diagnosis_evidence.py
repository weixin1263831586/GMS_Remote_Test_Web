"""Bounded deterministic fault signals, not causal conclusions."""
from __future__ import annotations

import re


_PATTERNS = (
    ("java_crash", re.compile(r"\bFATAL EXCEPTION\b", re.I)),
    ("native_crash", re.compile(r"\bFatal signal \d+|\bSIG(?:SEGV|ABRT|BUS)\b")),
    ("anr", re.compile(r"\bANR in\b|\bam_anr\b", re.I)),
    ("kernel_panic", re.compile(r"Kernel panic|Unable to handle kernel paging request", re.I)),
    ("selinux_denial", re.compile(r"avc:\s*denied", re.I)),
    ("assertion", re.compile(r"\bAssertionError\b")),
)


def fault_signals(text: str, *, limit: int = 24) -> list[dict]:
    """Return only fixed event types and 1-based line locations; no raw log egress."""
    signals = []
    for line_number, line in enumerate(text.splitlines(), 1):
        for kind, pattern in _PATTERNS:
            if pattern.search(line):
                signals.append({"kind": kind, "line": line_number})
                if len(signals) >= limit:
                    return signals
    return signals
