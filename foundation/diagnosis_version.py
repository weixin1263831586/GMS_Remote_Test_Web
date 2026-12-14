"""Shared source-version checks; a matching label is not build provenance."""
from __future__ import annotations

import re
from collections.abc import Iterable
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


def _immutable_commit(value) -> str:
    text = str(value or "").strip()
    if re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", text):
        return text.lower()
    return ""


def _sha256(value) -> str:
    text = str(value or "").strip()
    if re.fullmatch(r"[0-9a-fA-F]{64}", text):
        return text.lower()
    return ""


def resolve_trusted_build(manifest, artifact, source) -> SourceVersionMatch:
    """Confirm a build only when manifest, artifact digest and source commit agree.

    A suite label or a fingerprint alone is not a trusted mapping. Any present
    immutable identifier that disagrees is a conflict. A missing digest, commit
    or fingerprint stays unknown.
    """
    manifest = manifest or {}
    artifact = artifact or {}
    source = source or {}
    manifest_commit = _immutable_commit(manifest.get("source_commit"))
    source_identifiers = [
        _immutable_commit(source[key])
        for key in ("commit", "source_commit") if source.get(key)
    ]
    manifest_digest = _sha256(manifest.get("artifact_sha256"))
    artifact_identifiers = [
        _sha256(artifact[key])
        for key in ("sha256", "artifact_sha256") if artifact.get(key)
    ]
    # Aliases describe the same identity. A valid primary field cannot hide
    # an explicitly conflicting or malformed secondary field.
    commits = {value for value in source_identifiers if value}
    digests = {value for value in artifact_identifiers if value}
    if (
        len(commits) > 1 or len(digests) > 1
        or (manifest_commit and commits - {manifest_commit})
        or (manifest_digest and digests - {manifest_digest})
    ):
        return SourceVersionMatch.CONFLICT
    source_commit = source_identifiers[0] if source_identifiers and all(source_identifiers) else ""
    artifact_digest = artifact_identifiers[0] if artifact_identifiers and all(artifact_identifiers) else ""
    manifest_fingerprint = str(manifest.get("build_fingerprint") or "").strip()
    artifact_fingerprint = str(artifact.get("build_fingerprint") or "").strip()
    present = [manifest_commit, source_commit, manifest_digest, artifact_digest, manifest_fingerprint]
    if not all(present) or not artifact_fingerprint:
        mismatched = (
            (manifest_commit and source_commit and manifest_commit != source_commit)
            or (manifest_digest and artifact_digest and manifest_digest != artifact_digest)
            or (
                manifest_fingerprint and artifact_fingerprint
                and manifest_fingerprint != artifact_fingerprint
            )
        )
        return SourceVersionMatch.CONFLICT if mismatched else SourceVersionMatch.UNKNOWN
    if (
        manifest_commit != source_commit
        or manifest_digest != artifact_digest
        or manifest_fingerprint != artifact_fingerprint
    ):
        return SourceVersionMatch.CONFLICT
    return SourceVersionMatch.SOURCE_COMMIT


DEVICE_VERSION_KEYS = {
    "ro.build.fingerprint": "build_fingerprint",
    "ro.build.id": "build_id",
    "ro.build.version.sdk": "api_level",
    "ro.build.version.release": "android_release",
    "ro.build.version.security_patch": "security_patch",
    "ro.vendor.build.fingerprint": "vendor_fingerprint",
}


DEVICE_VERSION_VALUE_MAX_LENGTH = 512


def device_version_from_properties(properties: Iterable[tuple[str, str]]) -> dict[str, str]:
    """Normalize version properties without resolving conflicts by row order."""
    result: dict[str, str] = {}
    conflicts: set[str] = set()
    for name, raw_value in properties:
        key = DEVICE_VERSION_KEYS.get(name.strip())
        if key is None:
            continue
        value = raw_value.strip()
        if not value or len(value) > DEVICE_VERSION_VALUE_MAX_LENGTH:
            continue
        if key in result and result[key] != value:
            conflicts.add(key)
        result[key] = value
    return {key: value for key, value in result.items() if key not in conflicts}


def device_version_from_getprop(text: str) -> dict[str, str]:
    """Extract only version fields, excluding other private properties."""
    pairs = (
        (match.group(1), match.group(2))
        for line in text.splitlines()
        if (match := re.fullmatch(r"\[([^\]]+)\]: \[([^\]]*)\]", line.strip()))
    )
    return device_version_from_properties(pairs)


def report_version_context(
    report, *, has_source_candidates: bool, linked_evidence=(), trusted_build=None,
) -> dict:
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
    context = {
        "observed": observed,
        "verified_device_snapshots": snapshots,
        "device_fingerprint_conflict": len(fingerprints) > 1,
        "status": "candidate" if has_source_candidates else "unresolved",
        "missing": ["verified firmware/build manifest", "test-suite artifact digest and source mapping"],
    }
    if not trusted_build:
        return context
    if trusted_build.get("verified") is False or str(trusted_build.get("source_provenance") or "") == "unverified":
        context["trusted_build"] = SourceVersionMatch.UNKNOWN.value
        return context
    manifest = trusted_build.get("manifest") or {}
    artifact = trusted_build.get("artifact") or {}
    match = resolve_trusted_build(manifest, artifact, trusted_build.get("source"))
    # Internally consistent build metadata is not enough: it must come from
    # verified build records whose IDs and fingerprints match persisted report
    # metadata and verified device snapshots for this execution attempt.
    manifest_fingerprint = str(manifest.get("build_fingerprint") or "").strip()
    # Require a real association to this report or its verified attempt.
    # An internally consistent but unrelated build triad is not provenance.
    identity_pairs = (
        (observed.get("build_id"), (manifest.get("build_id"), artifact.get("build_id"))),
        (observed.get("build_artifact_id"), (artifact.get("artifact_id"), artifact.get("build_artifact_id"))),
        (observed.get("report_artifact_id"), (artifact.get("report_artifact_id"),)),
    )
    build_id_mismatch = False
    identity_match = False
    for report_val, trust_vals in identity_pairs:
        values = {str(value).strip() for value in trust_vals if value and str(value).strip()}
        if len(values) > 1 or (report_val and values and str(report_val).strip() not in values):
            build_id_mismatch = True
        if report_val and values == {str(report_val).strip()}:
            identity_match = True
    # A matching fingerprint is useful corroboration, not a unique artifact
    # identity. Require a persisted build/artifact ID or a verified snapshot
    # of the actual report attempt with the same fingerprint.
    attempt_match = bool(
        manifest_fingerprint and any(
            item["device_version"].get("build_fingerprint") == manifest_fingerprint
            for item in snapshots
        )
    )
    if (
        build_id_mismatch
        or context["device_fingerprint_conflict"]
        or (manifest_fingerprint and any(value != manifest_fingerprint for value in fingerprints))
    ):
        match = SourceVersionMatch.CONFLICT
    if match is SourceVersionMatch.SOURCE_COMMIT and not (identity_match or attempt_match):
        match = SourceVersionMatch.UNKNOWN
        context["missing"].append("verified build identity bound to this report or device attempt")
    context["trusted_build"] = match.value
    if match is SourceVersionMatch.SOURCE_COMMIT:
        context["status"] = "confirmed"
        context["missing"] = []
    elif match is SourceVersionMatch.CONFLICT:
        context["status"] = "conflict"
    return context
