"""Cross-snapshot reuse of derived text and its search index note.

Derivation (transcoding, OCR, archive unpacking) is a function of the original
bytes only. When another terminal snapshot of the same owner store already
derived text from exactly the same digest, this snapshot publishes its own copy
of that result instead of deriving again; the original bytes of every snapshot
stay independent.

Reuse is content-addressed: the caller passes the digest of the bytes it just
verified, so a changed attachment (new digest) can never reuse an older
rendering, and no snapshot ever reads another snapshot's file at request time.
The copy is written to a temporary file and published atomically inside the
current snapshot, so an interrupted copy publishes nothing and a retained
result deleted by the retention policy simply falls back to a full derivation.
A reused result keeps its recorded completeness: an incomplete index stays
``partial`` with its note, because "not indexed" must never read as "absent".
"""

from __future__ import annotations

import logging
import os
import shutil
import uuid
from pathlib import Path

from foundation.config.private import atomic_binary_output

from .store import EvidenceStore


logger = logging.getLogger(__name__)

# Kinds whose derived text (and, for archives, its member index sidecar) is a
# pure function of the original bytes and therefore reusable across snapshots.
DERIVED_KINDS = frozenset({"text", "log", "image", "archive"})

# Recorded derivation states that may be reused: complete text, and text whose
# index is explicitly incomplete. ``missing`` means the derivation failed and
# must be retried; ``empty`` carries no file and is handled separately.
_REUSABLE_STATUSES = frozenset({"ready", "partial"})

_COPY_CHUNK_BYTES = 1024 * 1024


def _copy_atomically(source: Path, target: Path) -> bool:
    """Publish a verified-length copy (or same-FS hardlink) of ``source`` at ``target``.

    Prefers an atomic same-filesystem hardlink to avoid duplicating derived
    text across snapshots, falling back to a durable byte copy when cross-FS
    or link limits prevent hardlinking.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_link = target.parent / f".{target.name}.{uuid.uuid4().hex}.link"
    try:
        os.link(source, tmp_link)
        os.replace(tmp_link, target)
        return True
    except OSError:
        try:
            tmp_link.unlink(missing_ok=True)
        except OSError:
            pass
    try:
        with source.open("rb") as reader, atomic_binary_output(target) as writer:
            shutil.copyfileobj(reader, writer, length=_COPY_CHUNK_BYTES)
    except OSError as exc:
        logger.info("Derived text could not be reused: %s", type(exc).__name__)
        return False
    return True


def _copy_member_index(source: Path, target: Path) -> None:
    """Carry the archive member index beside a reused derived text.

    The sidecar only maps artifact character offsets to archive members; losing
    it degrades reads to frame-less scanning (which still works), so a copy
    failure is not a reason to discard the reused text.
    """
    source_sidecar = source.with_name(f"{source.name}.idx.json")
    if not source_sidecar.is_file():
        return
    target_sidecar = target.with_name(f"{target.name}.idx.json")
    if not _copy_atomically(source_sidecar, target_sidecar):
        logger.debug("Archive member index sidecar was not reused: %s", target_sidecar)


def reuse_derivation(
    store: EvidenceStore,
    *,
    artifact_id: str,
    snapshot_rel: str,
    issue_id: int,
    attachment_id: str,
    sha256: str,
    exclude_snapshot_id: str = "",
) -> tuple[str, str, str, int] | None:
    """Publish another snapshot's derivation of these exact bytes, if any.

    Returns ``(derived_text_path, derived_status, note, derived_budget)``
    relative to the owner evidence root, or ``None`` when this snapshot must
    derive the text itself. ``note`` repeats the source warning for an
    incomplete index so the snapshot keeps reporting it, and
    ``derived_budget`` is the budget that produced the reused index: the
    published copy must not claim it was derived under a different one.
    """
    digest = str(sha256 or "").strip().lower()
    if not digest or not attachment_id:
        return None
    try:
        candidates = store.ready_artifacts_by_digest(
            issue_id=int(issue_id),
            attachment_id=str(attachment_id),
            sha256=digest,
            exclude_snapshot_id=str(exclude_snapshot_id or ""),
        )
    except Exception as exc:  # reuse bookkeeping must never block the download
        logger.warning(
            "Derived-text reuse lookup failed for attachment %s: %s",
            attachment_id, type(exc).__name__,
        )
        return None
    for candidate in candidates:
        if str(candidate.get("sha256") or "").strip().lower() != digest:
            continue
        status = str(candidate.get("derived_status") or "")
        source_rel = str(candidate.get("derived_text_path") or "")
        if not source_rel:
            if status == "empty":
                # The source derivation ran and found no text: re-running OCR
                # on the same bytes cannot produce a different answer.
                return "", "empty", "", 0
            continue
        if status not in _REUSABLE_STATUSES:
            continue
        try:
            source = store.resolve_internal(source_rel)
            target_rel = f"{snapshot_rel}/derived/{artifact_id}.txt"
            target = store.resolve_internal(target_rel)
        except ValueError:
            continue
        if not source.is_file():
            continue
        if not _copy_atomically(source, target):
            continue
        _copy_member_index(source, target)
        note = str(candidate.get("error") or "") if status == "partial" else ""
        budget = int(candidate.get("derived_budget") or 0)
        return target_rel, status, note, budget
    return None
