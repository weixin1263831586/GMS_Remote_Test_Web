"""Shared source-version checks; a matching label is not build provenance."""
from __future__ import annotations

import re


def source_version_matches(context, target_version, entry):
    """Comparison versions cannot confirm a root cause in the reported build."""
    def version(value):
        match = re.search(r"\d+_r\d+(?:\.\d+)?", str(value), flags=re.I)
        return match.group().lower() if match else str(value).strip().lower()

    source_version = str(context.get("suite_version") or "")
    if source_version:
        return bool(target_version) and version(source_version) == version(target_version)
    reported_revision = str(entry.get("source_revision") or "").strip()
    source_commit = str(context.get("commit") or "").strip()
    # A moving label such as HEAD/main or an OpenGrok requested_revision is
    # not proof that the code matches the exact build. Only immutable commit
    # IDs may confirm a causal/ownership claim against the target source.
    if not re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", reported_revision):
        return False
    return reported_revision.lower() == source_commit.lower()


def report_version_context(report, *, has_source_candidates: bool) -> dict:
    """Use only authorized persisted report metadata, not UI claims."""
    report = report or {}
    fields = ("build_id", "build_artifact_id", "suite_version", "android_version",
              "cluster_job_id", "attempt_id", "report_artifact_id", "build_fingerprint")
    observed = {field: str(report[field]) for field in fields if report.get(field)}
    return {
        "observed": observed,
        "status": "candidate" if has_source_candidates else "unresolved",
        "missing": ["verified firmware/build manifest", "test-suite artifact digest and source mapping"],
    }
