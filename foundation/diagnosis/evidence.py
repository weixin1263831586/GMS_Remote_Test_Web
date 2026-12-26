"""Bounded deterministic fault signals and the canonical evidence reference.

Two responsibilities share this module because both answer "what exactly was
observed":

- :func:`fault_signals` reports bounded, fixed event types with 1-based line
  locations; it never emits raw log text.
- The ``EvidenceReference`` helpers give every business the same shape for one
  piece of evidence: what source it came from, which immutable version and
  digest identify it, which ranges were actually covered, and who may read it.

An evidence reference is a *description*, never a permission. ``owner`` and
``access_scope`` record the authority under which the bytes were read; a later
reader must re-establish that authority through its own route. Nothing here
turns one reference into another: a duplicate marker is reporting metadata and
is never consulted when a claim binds to evidence.
"""

from __future__ import annotations

import hashlib
import json
import re

from foundation.security.redaction import redact_sensitive_text


_PATTERNS = (
    ("java_crash", re.compile(r"\bFATAL EXCEPTION\b", re.I)),
    ("native_crash", re.compile(r"\bFatal signal \d+|\bSIG(?:SEGV|ABRT|BUS)\b")),
    ("anr", re.compile(r"\bANR in\b|\bam_anr\b", re.I)),
    ("kernel_panic", re.compile(r"Kernel panic|Unable to handle kernel paging request", re.I)),
    ("selinux_denial", re.compile(r"avc:\s*denied", re.I)),
    ("assertion", re.compile(r"\bAssertionError\b")),
)

#: Source classes a diagnosis may cite. A citation outside this vocabulary is
#: recorded as ``unknown`` so an invented class cannot masquerade as a governed
#: source (a firmware manifest, a signed report, a pinned commit).
EVIDENCE_SOURCE_TYPES = frozenset({
    "sdk_source", "apk_source", "redmine_issue", "redmine_snapshot",
    "redmine_reference", "report", "report_artifact", "device_artifact",
    "device", "device_log", "build_log", "cluster_job", "knowledge_document",
    "assistant_session", "unknown",
})

#: How much of the source the reference actually covers. ``unknown`` is the
#: fail-closed default: an unstated range is not a complete one.
EVIDENCE_COMPLETENESS = ("complete", "partial", "unknown")

_MAX_LOCATOR = 1024
_MAX_VERSION = 128
_MAX_OWNER = 128
_MAX_ID = 64
_MAX_RANGE = 160
_MAX_RANGES = 64
_MAX_ARTIFACTS = 16
_MAX_REFS = 64
_SHA256 = re.compile(r"[0-9a-f]{64}")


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


def _full(value) -> str:
    """Redacted, trimmed scalar without the display cap; used for identity."""
    if value is None:
        return ""
    return redact_sensitive_text(str(value)).strip()


def _text(value, limit: int) -> str:
    """Display copy of :func:`_full`; evidence locators can carry tokens in URLs."""
    return _full(value)[:limit]


def _digest(value) -> str:
    text = str(value or "").strip().lower()
    return text if _SHA256.fullmatch(text) else ""


def _string_list(values, *, limit: int, item_limit: int) -> list[str]:
    if isinstance(values, str):
        values = (values,)
    if not isinstance(values, (list, tuple, set, frozenset)):
        return []
    cleaned: list[str] = []
    for value in values:
        text = _text(value, item_limit)
        if text and text not in cleaned:
            cleaned.append(text)
        if len(cleaned) >= limit:
            break
    return cleaned


def _source_type(value, default: str = "unknown") -> str:
    text = str(value or "").strip().lower()
    return text if text in EVIDENCE_SOURCE_TYPES else (
        default if default in EVIDENCE_SOURCE_TYPES else "unknown"
    )


def _completeness(value) -> str:
    text = str(value or "").strip().lower()
    return text if text in EVIDENCE_COMPLETENESS else "unknown"


def _encode(parts) -> str:
    """Unambiguous encoding: a locator containing separators cannot shift fields."""
    return json.dumps(list(parts), ensure_ascii=False, separators=(",", ":"))


def _identity_sha256(source_type: str, locator: str, owner: str, scope: str) -> str:
    return hashlib.sha256(
        _encode([source_type, locator, owner, scope]).encode("utf-8")
    ).hexdigest()


def build_evidence_reference(
    *,
    source_type,
    source_locator,
    content_sha256="",
    source_version="",
    owner="",
    access_scope="",
    completeness="unknown",
    covered_ranges=(),
    original_artifact="",
    derived_artifacts=(),
    evidence_id="",
    refs=(),
    reproducible=None,
    source_operation="",
) -> dict:
    """Build one canonical evidence reference from business-observed facts.

    ``identity_sha256`` is derived from the untruncated source identity, so two
    locators that differ only beyond the display cap keep different identities
    instead of collapsing into one piece of evidence.
    """
    kind = _source_type(source_type)
    locator = _full(source_locator)
    owner_text = _full(owner)
    scope_text = _full(access_scope)
    return {
        "evidence_id": _text(evidence_id, _MAX_ID),
        "source_type": kind,
        "source_locator": locator[:_MAX_LOCATOR],
        "identity_sha256": _identity_sha256(kind, locator, owner_text, scope_text),
        "content_sha256": _digest(content_sha256),
        "source_version": _full(source_version)[:_MAX_VERSION],
        "owner": owner_text[:_MAX_OWNER],
        "access_scope": scope_text[:_MAX_OWNER],
        "completeness": _completeness(completeness),
        "covered_ranges": _string_list(
            covered_ranges, limit=_MAX_RANGES, item_limit=_MAX_RANGE
        ),
        "original_artifact": _text(original_artifact, _MAX_LOCATOR),
        "derived_artifacts": _string_list(
            derived_artifacts, limit=_MAX_ARTIFACTS, item_limit=_MAX_LOCATOR
        ),
        "refs": _string_list(refs, limit=_MAX_REFS, item_limit=_MAX_LOCATOR),
        "reproducible": reproducible if isinstance(reproducible, bool) else None,
        "source_operation": _text(source_operation, 32),
    }


def normalize_evidence_reference(value, *, default_source_type="unknown") -> dict | None:
    """Coerce a producer's evidence dict into the canonical shape, or ``None``.

    Producers emit partial dicts (a Redmine ledger row, a Worker artifact entry,
    a model projection). Unknown keys are dropped, scalars are bounded and
    redacted, and a reference without a locator is refused: evidence that cannot
    say where it came from cannot be re-verified.
    """
    if not isinstance(value, dict):
        return None
    reference = build_evidence_reference(
        source_type=value.get("source_type") or value.get("source") or default_source_type,
        source_locator=(
            value.get("source_locator") or value.get("reference")
            or value.get("path") or value.get("artifact_id") or ""
        ),
        content_sha256=value.get("content_sha256") or value.get("sha256") or "",
        source_version=(
            value.get("source_version") or value.get("commit") or value.get("revision")
            or value.get("state_version") or ""
        ),
        owner=value.get("owner") or value.get("owner_id") or "",
        access_scope=value.get("access_scope") or "",
        completeness=value.get("completeness") or "",
        covered_ranges=value.get("covered_ranges") or (),
        original_artifact=value.get("original_artifact") or "",
        derived_artifacts=value.get("derived_artifacts") or (),
        evidence_id=value.get("evidence_id") or "",
        refs=value.get("refs") or (),
        reproducible=value.get("reproducible"),
        source_operation=value.get("source_operation") or "",
    )
    if not reference["source_locator"]:
        return None
    return reference


def validate_evidence_reference(value) -> list[str]:
    """Shape problems for one reference; an empty list means canonical."""
    if not isinstance(value, dict):
        return ["reference must be a dict"]
    problems: list[str] = []
    if value.get("source_type") not in EVIDENCE_SOURCE_TYPES:
        problems.append("source_type outside the closed vocabulary")
    if not str(value.get("source_locator") or "").strip():
        problems.append("source_locator is required")
    if value.get("completeness") not in EVIDENCE_COMPLETENESS:
        problems.append("completeness outside the closed vocabulary")
    digest = value.get("content_sha256") or ""
    if digest and not _SHA256.fullmatch(str(digest)):
        problems.append("content_sha256 must be a lower-case SHA-256 or empty")
    identity = value.get("identity_sha256") or ""
    if identity and not _SHA256.fullmatch(str(identity)):
        problems.append("identity_sha256 must be a lower-case SHA-256 or empty")
    for key in ("covered_ranges", "derived_artifacts", "refs"):
        if not isinstance(value.get(key), list):
            problems.append(f"{key} must be a list")
    return problems


def evidence_source_key(reference) -> str:
    """Stable identity of the *source*, independent of what was read from it.

    Derived from ``identity_sha256`` (untruncated source identity) so a display
    cap cannot make two sources collide. A reference built elsewhere without
    that field falls back to re-deriving it from its own recorded fields.
    """
    reference = reference or {}
    recorded = _digest(reference.get("identity_sha256"))
    if recorded:
        return recorded
    return _identity_sha256(
        str(reference.get("source_type") or ""),
        _full(reference.get("source_locator")),
        _full(reference.get("owner")),
        _full(reference.get("access_scope")),
    )


def evidence_reference_key(reference) -> str:
    """Stable identity of one observed *state* of a source.

    Two reads of the same file at different versions or digests are different
    evidence, not duplicates; a digest or version that disagree therefore never
    collapses into one entry.
    """
    reference = reference or {}
    return hashlib.sha256(
        _encode([
            evidence_source_key(reference),
            _full(reference.get("source_version")),
            _digest(reference.get("content_sha256")),
        ]).encode("utf-8")
    ).hexdigest()


def _deduplicable(reference: dict) -> bool:
    """Whether two references may be reported as the same original evidence.

    Deduplication is claimed only with a reliable identity: a verified-length
    digest, an explicit immutable version, both recorded read authorities, and
    no display field sitting at its cap (which could hide a difference beyond
    the cap). Missing any of these leaves the references separate.
    """
    return bool(
        _digest(reference.get("content_sha256"))
        and str(reference.get("source_version") or "").strip()
        and str(reference.get("owner") or "").strip()
        and str(reference.get("access_scope") or "").strip()
        and len(str(reference.get("source_locator") or "")) < _MAX_LOCATOR
        and len(str(reference.get("source_version") or "")) < _MAX_VERSION
        and len(str(reference.get("owner") or "")) < _MAX_OWNER
        and len(str(reference.get("access_scope") or "")) < _MAX_OWNER
    )


def merge_evidence_references(entries) -> tuple[list[dict], list[dict]]:
    """Report repeated reads of one original without merging any authority.

    Every normalized reference is kept, in order, with exactly the facts its
    producer observed: reproducibility, completeness and covered ranges are
    never upgraded by another entry. The second return value lists duplicates
    for reporting only — ``[{"canonical_id", "duplicate_ids"}]`` — and is never
    consulted when a claim binds to evidence, so a duplicate marker cannot move
    a citation onto another record.
    """
    references: list[dict] = []
    positions: dict[str, int] = {}
    groups: list[dict] = []
    for value in entries if isinstance(entries, (list, tuple)) else ():
        reference = normalize_evidence_reference(value)
        if reference is None:
            continue
        key = evidence_reference_key(reference)
        position = positions.get(key) if _deduplicable(reference) else None
        if position is None:
            if _deduplicable(reference):
                positions[key] = len(references)
            references.append(reference)
            continue
        canonical = references[position]
        group = next(
            (item for item in groups if item["canonical_index"] == position), None
        )
        if group is None:
            group = {
                "canonical_index": position,
                "canonical_id": canonical.get("evidence_id") or "",
                "duplicate_ids": [],
            }
            groups.append(group)
        duplicate_id = reference.get("evidence_id") or ""
        if duplicate_id and duplicate_id != group["canonical_id"]:
            group["duplicate_ids"].append(duplicate_id)
    return references, groups


def evidence_coverage(references) -> dict:
    """Honest coverage summary: how many cited references were fully read.

    No references is no coverage: an empty evidence set is not a complete one.
    """
    counts = {"complete": 0, "partial": 0, "unknown": 0}
    sources: dict[str, int] = {}
    for value in references if isinstance(references, (list, tuple)) else ():
        reference = value if isinstance(value, dict) else None
        if reference is None:
            continue
        counts[_completeness(reference.get("completeness"))] += 1
        kind = _source_type(reference.get("source_type"))
        sources[kind] = sources.get(kind, 0) + 1
    total = sum(counts.values())
    return {
        "reference_count": total,
        "completeness": counts,
        "sources": dict(sorted(sources.items())),
        "coverage_complete": total > 0 and counts["unknown"] == 0 and counts["partial"] == 0,
    }
