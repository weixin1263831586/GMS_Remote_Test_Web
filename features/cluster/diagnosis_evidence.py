"""Read retained Worker artifacts only for an authorized exact job attempt."""
from __future__ import annotations

import hashlib

from foundation.diagnosis.evidence import fault_signals
from foundation.diagnosis.version import device_version_from_getprop
from foundation.ports.cluster import get_cluster_service as service

from .artifacts_api import _artifact_root
from .jobs.api import _require_job_access


_MAX_BYTES = 32 * 1024 * 1024
_MAX_FILES = 24


def collect_report_artifacts(request, report: dict, keywords: list[str]) -> dict:
    """Use server-owned provenance, never caller supplied paths or job IDs."""
    job_id = str(report.get("cluster_job_id") or "")
    attempt_id = str(report.get("attempt_id") or "")
    if not job_id or not attempt_id:
        return {"entries": [], "coverage_complete": False}
    repository = service().repository
    job = repository.get_job(job_id)
    if not job or job.get("owner_id") != report.get("owner_id"):
        return {"entries": [], "coverage_complete": False}
    _require_job_access(request, job)
    root = _artifact_root().resolve()
    artifacts = [
        item for item in repository.list_artifacts(job_id)
        if item.get("attempt_id") == attempt_id
        and item.get("artifact_type") == "failure-evidence"
    ]
    entries = []
    remaining = _MAX_BYTES
    for item in artifacts[:_MAX_FILES]:
        reference = "cluster:" + str(item["id"])
        entry = {
            "source": "device_artifact", "reference": reference,
            "artifact_id": str(item["id"]), "sha256": str(item.get("sha256") or ""),
            "job_id": job_id, "attempt_id": attempt_id,
            "integrity": "unverified", "signals": [],
        }
        try:
            path = (root / item["relative_path"]).resolve()
            if not path.is_relative_to(root) or not path.is_file():
                raise ValueError("Artifact unavailable")
            size = int(item.get("size_bytes") or 0)
            if size <= 0 or size > remaining or path.stat().st_size != size:
                raise ValueError("Artifact outside diagnostic read budget")
            with path.open("rb") as handle:
                raw = handle.read(size + 1)
            remaining -= min(size, len(raw))
            if len(raw) != size or hashlib.sha256(raw).hexdigest() != entry["sha256"]:
                raise ValueError("Artifact revision mismatch")
            entry["integrity"] = "verified"
            decoded = raw.decode("utf-8", errors="replace")
            entry["signals"] = fault_signals(decoded)
            if str(item.get("filename") or "").endswith("snapshot_getprop.txt"):
                entry["device_version"] = device_version_from_getprop(decoded)
        except (OSError, ValueError, KeyError, TypeError):
            entry["integrity"] = "unavailable_or_changed"
        entries.append(entry)
    # Job-level log signals do not prove attribution to the particular testcase.
    return {"entries": entries, "coverage_complete": False}
