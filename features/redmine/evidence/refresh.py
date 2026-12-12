"""Conditional-refresh bookkeeping for Redmine attachment originals.

Every evidence snapshot owns a complete, independent copy of each attachment;
no snapshot ever serves reads from another snapshot's files. The only record
that may travel between snapshots is a small sidecar holding

* a fingerprint (SHA-256) of the canonical validated *effective request URI*
  — scheme, host, effective port, path and query — and
* the strong entity-tag the server issued together with those exact bytes.

The fingerprint deliberately covers the query string because different query
values can select different representations; only its digest is persisted, so
no raw query, fragment, credential or userinfo reaches stored metadata. The
sidecar lives in a fixed ``validators/`` directory beside a snapshot's
``attachments/`` tree, never inside an artifact's own file namespace, so it
cannot collide with a stored original name.

A refresh revalidates that record against the current snapshot's manifest and
asks the upstream with ``If-None-Match`` on exactly the URL the record is bound
to. Skipping the body requires an explicit 304 that echoes the same strong
entity-tag; sizes, attachment ids and weak validators only narrow which
retained copy may be offered for revalidation, they never authorize reuse by
themselves. A server that emits no strong validator simply keeps the full
download.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from foundation.private_config import write_atomic_bytes


logger = logging.getLogger(__name__)

# Snapshot-level directory for revalidation sidecars. It sits beside the
# ``attachments/`` member namespace, so no stored original filename can shadow
# or overwrite it; artifact files are read through DB-recorded paths, never by
# enumerating the tree, so nothing here is exposed through the artifact API.
VALIDATOR_DIRNAME = "validators"

# RFC 7232 entity-tag: DQUOTE *etagc DQUOTE, where etagc is %x21 / %x23-7E /
# obs-text. A weak tag (``W/"..."``) fails this match and is never stored.
_STRONG_ENTITY_TAG = re.compile(r'"[!#-~\x80-\xff]*"')

_COPY_CHUNK_BYTES = 1024 * 1024


def is_strong_entity_tag(value: Any) -> bool:
    """True only for a syntactically valid strong entity-tag."""
    return bool(_STRONG_ENTITY_TAG.fullmatch(str(value or "").strip()))


def url_fingerprint(url: str) -> str:
    """Digest of the canonical effective request URI of a validated URL.

    Callers pass a URL that already passed the same-origin, scheme and
    attachment-path checks. Userinfo, default-port spellings and the fragment
    cannot influence the digest; the query is part of the canonical form (the
    server selects a representation by it) but is never stored in the clear.
    """
    parsed = urlparse(str(url or ""))
    scheme = parsed.scheme.lower()
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port is None:
        port = 443 if scheme == "https" else 80
    material = "\x00".join((
        scheme,
        (parsed.hostname or "").lower(),
        str(port),
        parsed.path or "/",
        parsed.query,
    ))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def validator_path(snapshot_dir: Path, artifact_id: str) -> Path:
    """Fixed metadata location for one artifact's revalidation record."""
    return Path(snapshot_dir) / VALIDATOR_DIRNAME / f"{artifact_id}.json"


def read_validator(path: Path) -> dict[str, Any]:
    """Return the stored revalidation record, or ``{}`` when unusable.

    Absent, unreadable or malformed content is treated as "no record": the next
    refresh then performs an unconditional full download instead of trusting
    bytes it cannot account for.
    """
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return {}
    try:
        record = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        logger.info("Ignoring unreadable attachment revalidation record: %s", path)
        return {}
    return record if isinstance(record, dict) else {}


def write_validator(
    path: Path,
    *,
    url: str,
    etag: str,
    sha256: str,
    size_bytes: int,
) -> bool:
    """Record how these verified bytes can be revalidated later.

    Only a strong entity-tag is worth storing: a weak or absent validator must
    never let a later refresh skip a body. A write failure costs future reuse
    only, so the verified original is kept regardless.
    """
    tag = str(etag or "").strip()
    digest = str(sha256 or "")
    if not digest or not is_strong_entity_tag(tag):
        return False
    record = {
        "url_fingerprint": url_fingerprint(url),
        "etag": tag,
        "sha256": digest,
        "size_bytes": int(size_bytes or 0),
    }
    target = Path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        write_atomic_bytes(
            target,
            json.dumps(record, ensure_ascii=False, sort_keys=True).encode("utf-8"),
        )
    except OSError:
        logger.warning("Failed to store attachment revalidation record: %s", target)
        return False
    return True


def clear_validator(path: Path) -> None:
    """Drop a record that no longer describes the stored original."""
    try:
        Path(path).unlink()
    except FileNotFoundError:
        return
    except OSError:
        logger.warning("Failed to remove attachment revalidation record: %s", path)


def identity_matches(retained: dict[str, Any], attachment: dict[str, Any]) -> bool:
    """The retained original must describe this exact upstream attachment."""
    attachment_id = str(attachment.get("id") or "")
    if not attachment_id or str(retained.get("attachment_id") or "") != attachment_id:
        return False
    name = str(attachment.get("original_filename") or "")
    if not name or str(retained.get("original_filename") or "") != name:
        return False
    declared = int(attachment.get("filesize") or 0)
    stored = int(retained.get("size_bytes") or 0)
    if declared and stored != declared:
        return False
    return True


def validator_allows_reuse(
    record: dict[str, Any],
    *,
    url: str,
    sha256: str,
    size_bytes: int,
) -> bool:
    """The record must answer for this URL and these exact retained bytes."""
    if not is_strong_entity_tag(record.get("etag")):
        return False
    if str(record.get("url_fingerprint") or "") != url_fingerprint(url):
        return False
    if str(record.get("sha256") or "") != str(sha256 or ""):
        return False
    return int(record.get("size_bytes") or 0) == int(size_bytes or 0)


def confirms_not_modified(record_etag: Any, response_etag: Any) -> bool:
    """A 304 authorizes reuse only when it echoes the same strong tag.

    ``If-None-Match`` is evaluated with weak comparison, so a 304 on its own
    does not prove which representation the server matched. Requiring the
    response to restate the exact strong validator we sent is what makes the
    skip attributable; an absent, weak or different tag means "unknown" and the
    caller must re-request the body unconditionally.
    """
    sent = str(record_etag or "").strip()
    received = str(response_etag or "").strip()
    if not sent or not received:
        return False
    return is_strong_entity_tag(received) and received == sent


def copy_verified(
    source: Path,
    temporary: Path,
    *,
    expected_size: int,
    expected_sha256: str,
    max_bytes: int,
) -> tuple[int, bytes, str]:
    """Copy a retained original while verifying its recorded identity.

    Returns ``(字节数, 头部 8 字节, SHA-256)``. Raises ``ValueError`` when the
    retained bytes no longer match their recorded size or digest, so the caller
    re-requests the body instead of publishing bytes it cannot vouch for.
    """
    if expected_size <= 0 or expected_size > int(max_bytes):
        raise ValueError("retained original size is outside the attachment budget")
    digest = hashlib.sha256()
    size = 0
    header = b""
    with open(source, "rb") as reader, open(temporary, "wb") as writer:
        while chunk := reader.read(_COPY_CHUNK_BYTES):
            size += len(chunk)
            if size > int(max_bytes):
                raise ValueError("retained original exceeds the attachment budget")
            if len(header) < 8:
                header = (header + chunk)[:8]
            digest.update(chunk)
            writer.write(chunk)
        writer.flush()
        os.fsync(writer.fileno())
    if size != expected_size:
        raise ValueError("retained original size changed")
    if digest.hexdigest() != str(expected_sha256 or ""):
        raise ValueError("retained original digest changed")
    return size, header, digest.hexdigest()
