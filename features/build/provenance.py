"""Build lifecycle evidence and comparison of reported device versions."""

from __future__ import annotations

import posixpath
import re
from typing import Any

from foundation.diagnosis_version import device_version_from_getprop


# build.prop key -> device-version field name (shared with device snapshots).
BUILD_PROP_VERSION_KEYS: dict[str, str] = {
    "ro.build.fingerprint": "build_fingerprint",
    "ro.build.id": "build_id",
    "ro.build.version.sdk": "api_level",
    "ro.build.version.release": "android_release",
    "ro.build.version.security_patch": "security_patch",
    "ro.vendor.build.fingerprint": "vendor_fingerprint",
}

# Artifact basenames that carry the build's own version metadata.
FINGERPRINT_ARTIFACTS = frozenset({"build.prop", "build_fingerprint.txt"})

MAX_BUILD_PROP_BYTES = 1024 * 1024
_MAX_VALUE_LENGTH = 512
_SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")


class BuildEvidenceError(RuntimeError):
    """Evidence is missing or contradicts itself; a verdict is withheld.

    ``missing`` lists what must still be produced (seal a digest, pin a
    manifest, read a fingerprint) and ``conflict`` is set when two present
    identifiers disagree. Callers map the first to a request-side error and the
    second to a state conflict instead of returning a partial "verified" claim.
    """

    def __init__(self, message: str, *, missing: tuple[str, ...] = (), conflict: bool = False):
        super().__init__(message)
        self.missing = missing
        self.conflict = conflict


def parse_build_prop_version(text: str) -> dict[str, str]:
    """Read only the version fields of a ``build.prop`` document.

    Conflicting duplicates and values that are too long are dropped rather than
    guessed: a fingerprint that appears twice with different text cannot bind a
    device.
    """
    result: dict[str, str] = {}
    conflicts: set[str] = set()
    for line in str(text or "")[:MAX_BUILD_PROP_BYTES].splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, sep, value = stripped.partition("=")
        field = BUILD_PROP_VERSION_KEYS.get(key.strip())
        if not sep or not field:
            continue
        value = value.strip()
        if not value or len(value) > _MAX_VALUE_LENGTH:
            continue
        if field in result and result[field] != value:
            conflicts.add(field)
        result[field] = value
    return {key: value for key, value in result.items() if key not in conflicts}


def version_from_snapshot_getprop(text: str) -> dict[str, str]:
    """Reuse the device parser so both sides produce the same field names."""
    return device_version_from_getprop(text)


_DEVICE_VERSION_FIELDS = frozenset(BUILD_PROP_VERSION_KEYS.values())


def device_version_from_snapshot(snapshot: dict[str, Any]) -> dict[str, str]:
    """Keep only the version fields of a caller-supplied device snapshot.

    The route accepts a device version mapping, so everything outside the known
    version fields (serial numbers, accounts, other private properties) is
    dropped instead of being echoed back or compared.
    """
    if not isinstance(snapshot, dict):
        raise BuildEvidenceError("device_version 必须是版本字段映射")
    cleaned: dict[str, str] = {}
    for key, value in snapshot.items():
        field = str(key or "").strip()
        if field not in _DEVICE_VERSION_FIELDS:
            continue
        text = str(value or "").strip()
        if not text or len(text) > _MAX_VALUE_LENGTH:
            continue
        cleaned[field] = text
    if not cleaned:
        raise BuildEvidenceError(
            "device_version 未包含任何可比较的版本字段", missing=("device version fields",)
        )
    return cleaned


def is_fingerprint_artifact(path: str) -> bool:
    return posixpath.basename(str(path or "")) in FINGERPRINT_ARTIFACTS


def fingerprint_artifact(artifacts: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The artifact record that carries version metadata, if the job has one.

    Only records the job itself stored can be selected; a path the caller names
    never becomes the fingerprint source.
    """
    candidates = [
        item for item in artifacts or []
        if isinstance(item, dict) and is_fingerprint_artifact(item.get("path", ""))
    ]
    if not candidates:
        return None
    return sorted(candidates, key=lambda item: str(item.get("path") or ""))[0]


def sealed_digest(record: dict[str, Any]) -> str:
    """The artifact's recorded SHA-256, or empty when it was never sealed."""
    value = str(record.get("sha256") or "").strip().lower()
    return value if _SHA256_RE.fullmatch(value) else ""


def compile_events(job: dict[str, Any], *, log_seal: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Ordered lifecycle events of the attempt this job row describes."""
    events: list[dict[str, Any]] = []
    generation = int(job.get("attempt_generation") or 0)
    for name, field in (
        ("queued", "created_at"),
        ("started", "started_at"),
        ("finished", "finished_at"),
    ):
        at = str(job.get(field) or "")
        if not at:
            continue
        event = {"event": name, "at": at, "attempt_generation": generation}
        if name == "finished":
            event["status"] = str(job.get("status") or "")
            if job.get("error"):
                event["error"] = str(job["error"])[:500]
        events.append(event)
    if log_seal:
        events.append({
            "event": "log_sealed",
            "at": str(log_seal.get("sealed_at") or job.get("finished_at") or ""),
            "attempt_generation": generation,
            "sha256": str(log_seal.get("sha256") or ""),
            "size": int(log_seal.get("size") or 0),
        })
    return events


def artifact_evidence(
    artifacts: list[dict[str, Any]], *, require_all: bool = True,
) -> tuple[list[dict[str, Any]], tuple[str, ...]]:
    """Sealed artifact records plus the paths that still have no digest."""
    sealed: list[dict[str, Any]] = []
    missing: list[str] = []
    for item in artifacts or []:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "")
        digest = sealed_digest(item)
        if not digest:
            if path:
                missing.append(path)
            continue
        sealed.append({
            "path": path,
            "sha256": digest,
            "size": int(item.get("size") or 0),
            "artifact_id": str(item.get("artifact_id") or ""),
        })
    if not require_all:
        missing = []
    return sealed, tuple(missing)


def device_binding_matches(device_version: dict[str, str], fingerprint: str) -> bool:
    """Whether a device snapshot's fingerprint is the sealed build's fingerprint."""
    expected = str(fingerprint or "").strip()
    observed = str((device_version or {}).get("build_fingerprint") or "").strip()
    return bool(expected) and bool(observed) and expected == observed
