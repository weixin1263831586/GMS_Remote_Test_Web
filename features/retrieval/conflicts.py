"""Conservative offline detection of opposing normative evidence.

Candidates are not semantic verdicts. Only current, authorized raw quotes are
compared; no cross-owner data or model-generated statement is used as evidence.
"""
from __future__ import annotations

import re
from collections import defaultdict
from decimal import Decimal
from itertools import islice, product


_MODAL = re.compile(r"\b(must|shall)(\s+not)?\b", re.IGNORECASE)
# Single explicit measurement only; do not guess unit conventions (GB vs GiB).
_QUANTITY = re.compile(
    r"(?<![\w.])([0-9]+(?:\.[0-9]+)?)\s*"
    r"(GiB|MiB|KiB|GB|MB|KB|bytes?|milliseconds?|seconds?|ms|Hz|kHz|MHz|GHz|%)"
    r"(?![\w])", re.IGNORECASE,
)
SCAN_LAYOUT = "normative-candidates-v2"
MAX_CANDIDATES = 100
MAX_PAIR_CHECKS = 10000


def scan_conflicts(rows, *, complete, limit=MAX_CANDIDATES):
    """Compare exact opposing normative phrases; differing scopes stay unverified."""
    groups = defaultdict(lambda: {False: {}, True: {}})
    quantities = defaultdict(dict)
    for hit, payload in rows:
        for fact in payload.get("facts", []):
            if not isinstance(fact, dict) or fact.get("kind") != "requirement":
                continue
            quote = fact.get("quote")
            start, end = fact.get("start"), fact.get("end")
            if (not isinstance(quote, str) or type(start) is not int or type(end) is not int
                    or not 0 <= start < end <= len(hit.text) or hit.text[start:end] != quote):
                continue
            matches = list(_MODAL.finditer(quote))
            if len(matches) != 1:
                continue
            match = matches[0]
            # Match the complete surrounding wording, not just an isolated value.
            key = " ".join((quote[:match.start()] + " MUST " + quote[match.end():]).casefold().split())
            if not key.strip(" .!?") or len(key) < 12:
                continue
            scope = {k: hit.metadata.get(k) for k in (
                "android_version", "condition", "scope", "applicable_versions", "heading_path",
            ) if hit.metadata.get(k)}
            identity = (hit.source, hit.reference, hit.revision, start, end)
            evidence = {
                "source": hit.source, "reference": hit.reference, "revision": hit.revision,
                "start": start, "end": end, "quote": quote, "scope": scope,
            }
            groups[key][bool(match[2])][identity] = evidence
            measures = list(_QUANTITY.finditer(quote))
            if len(measures) == 1:
                measure = measures[0]
                template = " ".join((quote[:measure.start()] + " <quantity> "
                                     + quote[measure.end():]).casefold().split())
                quantities[template][identity] = (
                    Decimal(measure[1]), measure[2].casefold(), evidence,
                )
    candidates = []
    checks = 0
    truncated = False
    limit = max(1, min(int(limit), MAX_CANDIDATES))
    for key in sorted(groups):
        sides = groups[key]
        for a, b in islice(product(sides[False].values(), sides[True].values()),
                            MAX_PAIR_CHECKS - checks + 1):
            checks += 1
            if checks > MAX_PAIR_CHECKS or len(candidates) >= limit:
                truncated = True
                break
            if (a["source"], a["reference"], a["revision"]) == (b["source"], b["reference"], b["revision"]):
                continue
            candidates.append({
                "kind": "scope_difference" if a["scope"] != b["scope"] else "possible_conflict",
                "citations": [a, b], "independently_verified": False,
            })
        if truncated:
            break
    if not truncated:
        for key in sorted(quantities):
            values = list(quantities[key].values())
            for index, (number, unit, a) in enumerate(values):
                for other_number, other_unit, b in values[index + 1:]:
                    checks += 1
                    if checks > MAX_PAIR_CHECKS or len(candidates) >= limit:
                        truncated = True
                        break
                    if (a["source"], a["reference"], a["revision"]) == (b["source"], b["reference"], b["revision"]):
                        continue
                    if number == other_number and unit == other_unit:
                        continue
                    candidates.append({
                        "kind": "scope_difference" if a["scope"] != b["scope"] else
                                "unit_difference" if unit != other_unit else "numeric_difference",
                        "citations": [a, b], "independently_verified": False,
                    })
                if truncated:
                    break
            if truncated:
                break
    return {"candidates": candidates, "candidate_count": len(candidates),
            "truncated": truncated, "input_complete": bool(complete),
            "coverage_complete": False, "method": SCAN_LAYOUT}
