"""Shared source-version checks; a matching label is not build provenance."""
from __future__ import annotations

import re
from enum import Enum


class SourceVersionMatch(str, Enum):
    UNKNOWN = "unknown"
    CONFLICT = "conflict"
    SUITE_LABEL = "suite_label"
    SOURCE_COMMIT = "source_commit"


def resolve_source_version(context, target_version, entry) -> SourceVersionMatch:
    """Compare authorized version metadata independently of build provenance."""
    def version(value):
        match = re.search(r"\d+_r\d+(?:\.\d+)?", str(value), flags=re.I)
        return match.group().lower() if match else str(value).strip().lower()

    source_version = str(context.get("suite_version") or "")
    if source_version and (not target_version or version(source_version) != version(target_version)):
        return SourceVersionMatch.CONFLICT if target_version else SourceVersionMatch.UNKNOWN
    reported_revision = str(entry.get("source_revision") or "").strip()
    source_commit = str(context.get("commit") or "").strip()
    # A matching suite label cannot override an explicitly conflicting commit.
    if not reported_revision and source_version:
        return SourceVersionMatch.SUITE_LABEL
    # A moving label such as HEAD/main or an OpenGrok requested_revision is
    # not proof that the code matches the exact build. Only immutable commit
    # IDs may confirm a causal/ownership claim against the target source.
    if not re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", reported_revision):
        return SourceVersionMatch.UNKNOWN
    if not re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", source_commit):
        return SourceVersionMatch.UNKNOWN
    if reported_revision.lower() != source_commit.lower():
        return SourceVersionMatch.CONFLICT
    return SourceVersionMatch.SOURCE_COMMIT


_DEVICE_VERSION_KEYS = {
    "ro.build.fingerprint": "build_fingerprint",
    "ro.build.id": "build_id",
    "ro.build.version.sdk": "api_level",
    "ro.build.version.release": "android_release",
    "ro.build.version.security_patch": "security_patch",
    "ro.vendor.build.fingerprint": "vendor_fingerprint",
}


def device_version_from_getprop(text: str) -> dict[str, str]:
    """Extract only version fields, excluding other private properties."""
    result = {}
    conflicts = set()
    for line in text.splitlines():
        match = re.fullmatch(r"\[([^\]]+)\]: \[([^\]]*)\]", line.strip())
        if not match or match.group(1) not in _DEVICE_VERSION_KEYS:
            continue
        key = _DEVICE_VERSION_KEYS[match.group(1)]
        value = match.group(2).strip()
        if not value or len(value) > 512:
            continue
        if key in result and result[key] != value:
            conflicts.add(key)
        result[key] = value
    return {key: value for key, value in result.items() if key not in conflicts}


def report_version_context(report, *, has_source_candidates: bool, linked_evidence=()) -> dict:
    """Use only authorized persisted report metadata, not UI claims."""
    report = report or {}
    fields = ("build_id", "build_artifact_id", "suite_version", "android_version",
              "cluster_job_id", "attempt_id", "report_artifact_id", "build_fingerprint")
    observed = {field: str(report[field]) for field in fields if report.get(field)}
    snapshots = []
    attempt_id = observed.get("attempt_id")
    for entry in linked_evidence:
        if not attempt_id or entry.get("integrity") != "verified" or entry.get("attempt_id") != attempt_id:
            continue
        if not re.fullmatch(r"[0-9a-fA-F]{64}", str(entry.get("sha256") or "")):
            continue
        if entry.get("device_version") and entry.get("reference"):
            snapshots.append({"reference": entry["reference"], "sha256": entry["sha256"],
                              "device_version": entry["device_version"]})
    fingerprints = {item["device_version"].get("build_fingerprint") for item in snapshots}
    fingerprints.discard(None)
    if observed.get("build_fingerprint"):
        fingerprints.add(observed["build_fingerprint"])
    return {
        "observed": observed,
        "verified_device_snapshots": snapshots,
        "device_fingerprint_conflict": len(fingerprints) > 1,
        "status": "candidate" if has_source_candidates else "unresolved",
        "missing": ["verified firmware/build manifest", "test-suite artifact digest and source mapping"],
    }
