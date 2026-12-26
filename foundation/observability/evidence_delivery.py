"""Deliver one authorized evidence file as the exact bytes that were digested.

A route resolves and authorizes a path itself and hands an opener to
:func:`pin_evidence_file`. The member is copied once into request-private
scratch storage while it is hashed, and only that copy is served: the ETag
belongs to the bytes on the wire, never to a path that could be rewritten after
it was verified. Range/If-Range resume, a 416 rejection, an unexpected error
and a client disconnect all release the copy when the response ends.

The interface stops at transport. Access control, owner/Worker checks, path
containment and the domain error envelope stay with the caller.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import shutil
from collections.abc import Callable, Mapping
from typing import BinaryIO, NamedTuple

from fastapi.responses import FileResponse

from foundation.config.paths import make_runtime_scratch_dir
from foundation.security.redaction import redact_sensitive_text
from foundation.storage import files as evidence_files
from foundation.storage.files import EvidenceDigestMismatchError, EvidenceFileChangedError
from foundation.web.error_model import ApiError


logger = logging.getLogger(__name__)

PINNED_EVIDENCE_CHUNK_BYTES = 1024 * 1024
PINNED_EVIDENCE_NAME = "evidence.bin"


class PinnedEvidence(NamedTuple):
    """A request-private copy and the SHA-256 of the bytes it holds."""

    directory: str
    path: str
    sha256: str


def discard_pinned_evidence(directory: str) -> None:
    """Remove a request's private evidence directory once it is no longer served."""
    try:
        shutil.rmtree(directory)
    except FileNotFoundError:
        return
    except OSError as exc:
        logger.warning(
            "[EVIDENCE] Pinned evidence not removed: %s", redact_sensitive_text(exc)
        )


def pin_evidence_file(
    open_source: Callable[[], BinaryIO],
    *,
    expected_sha256: str | None = None,
    name: str = PINNED_EVIDENCE_NAME,
) -> PinnedEvidence:
    """Copy one authorized evidence file into private storage and digest it.

    ``open_source`` is the caller's authorized opener: it enforces containment
    and access itself and returns a readable regular file, which this function
    owns and closes. The copy, the hash and the final version/size confirmation
    all read that one descriptor, so a rewrite during the read is refused instead
    of being labelled with a stale digest. ``expected_sha256`` is a digest the
    caller has on record; a copy that digests differently is refused before any
    response exists. The caller releases ``directory`` together with the response.
    """
    expected = str(expected_sha256 or "").strip().lower() or None
    with open_source() as source:
        directory = str(make_runtime_scratch_dir("gms-evidence-"))
        pinned = os.path.join(
            directory, os.path.basename(str(name or "")) or PINNED_EVIDENCE_NAME
        )
        try:
            digest = hashlib.sha256()
            written = 0
            sink_descriptor = os.open(
                pinned,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            with os.fdopen(sink_descriptor, "wb") as sink:
                info = os.fstat(source.fileno())
                before = evidence_files.evidence_file_version(source)
                source.seek(0)
                for chunk in iter(
                    lambda: source.read(PINNED_EVIDENCE_CHUNK_BYTES), b""
                ):
                    digest.update(chunk)
                    sink.write(chunk)
                    written += len(chunk)
                if (
                    evidence_files.evidence_file_version(source) != before
                    or written != info.st_size
                ):
                    raise EvidenceFileChangedError(
                        "Evidence file changed while it was pinned for delivery"
                    )
            if expected is not None and digest.hexdigest() != expected:
                raise EvidenceDigestMismatchError(expected, digest.hexdigest())
        except BaseException:
            discard_pinned_evidence(directory)
            raise
    return PinnedEvidence(directory, pinned, digest.hexdigest())


async def _join_pinned_evidence(work: asyncio.Future[PinnedEvidence]) -> None:
    """Wait out a cancelled request's blocking copy and remove its directory.

    Being cancelled again while joining must not abandon the thread, so the join
    stays shielded and retries until the copy has finished. A copy that failed
    has already removed its own directory; the join then only ends.
    """
    while True:
        try:
            pinned = await asyncio.shield(work)
        except asyncio.CancelledError:
            if work.cancelled():
                # Loop shutdown cancelled the copy itself; nothing is left to join.
                return
            continue
        except Exception as exc:
            logger.warning(
                "[EVIDENCE] Member snapshot failed after cancellation: %s",
                redact_sensitive_text(exc),
            )
            return
        discard_pinned_evidence(pinned.directory)
        return


async def pinned_evidence_handoff(
    open_source: Callable[[], BinaryIO],
    *,
    expected_sha256: str | None = None,
    name: str = PINNED_EVIDENCE_NAME,
) -> PinnedEvidence:
    """Run the blocking copy so a cancelled request never leaks its private copy.

    A thread that is already copying cannot be stopped by cancellation; if this
    coroutine were simply cancelled at the ``to_thread`` await, the thread would
    finish afterwards and leave its private directory on disk, because the
    response that owns the cleanup never comes to exist. The copy therefore runs
    as a shielded task: on cancellation the coroutine joins it and discards the
    directory before the cancellation propagates.
    """
    work = asyncio.create_task(
        asyncio.to_thread(
            pin_evidence_file, open_source,
            expected_sha256=expected_sha256, name=name,
        )
    )
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        await _join_pinned_evidence(work)
        raise


class PinnedEvidenceResponse(FileResponse):
    """Serve a private evidence copy through the shared byte-range transport.

    The copy carries the strong ETag of the bytes it holds, so a 206 range slice
    or an If-Range resume reads exactly what was hashed. Its directory is removed
    in ``finally``: normal completion, a 416 rejection, an unexpected error and an
    ASGI disconnect that aborts the body all release it.
    """

    def __init__(
        self,
        pinned: PinnedEvidence,
        *,
        media_type: str | None = None,
        filename: str | None = None,
        content_disposition_type: str = "attachment",
        headers: Mapping[str, str] | None = None,
    ) -> None:
        # HTTP field names are case-insensitive. Domain headers must never
        # override or duplicate the transport-owned evidence identity/policy.
        protected = {"etag", "x-evidence-sha256", "cache-control"}
        merged = {
            key: value for key, value in (headers or {}).items()
            if key.lower() not in protected
        }
        merged.update(evidence_files.evidence_download_headers(pinned.sha256))
        super().__init__(
            pinned.path,
            media_type=media_type,
            filename=filename,
            content_disposition_type=content_disposition_type,
            headers=merged,
        )
        self.evidence_directory = pinned.directory
        self.digest_bound = bool(merged.get("ETag"))

    async def __call__(self, scope, receive, send) -> None:
        try:
            if not self.digest_bound:
                # Without a strong validator Starlette would answer with an
                # mtime+size metadata ETag, which cannot bind a resumed range to
                # these bytes.
                await ApiError.internal(
                    "Evidence cannot be bound to a checksum"
                ).to_response()(scope, receive, send)
                return
            await super().__call__(scope, receive, send)
        finally:
            discard_pinned_evidence(self.evidence_directory)


def pinned_evidence_response(
    pinned: PinnedEvidence,
    *,
    media_type: str | None = None,
    filename: str | None = None,
    content_disposition_type: str = "attachment",
    headers: Mapping[str, str] | None = None,
) -> FileResponse:
    """Answer with the private copy, refusing to serve unbound evidence bytes.

    ``media_type`` is passed through so a caller that keeps the transport's
    filename-based type inference can do so; ``headers`` carry the domain's
    Content-Disposition and browser isolation policy. The checksum, ETag and
    Cache-Control headers always describe ``pinned.sha256``. The caller must
    already have answered authorization and containment before pinning.
    """
    try:
        response = PinnedEvidenceResponse(
            pinned,
            media_type=media_type,
            filename=filename,
            content_disposition_type=content_disposition_type,
            headers=headers,
        )
    except BaseException:
        discard_pinned_evidence(pinned.directory)
        raise
    if not response.digest_bound:
        discard_pinned_evidence(pinned.directory)
        raise ApiError.internal("Evidence cannot be bound to a checksum")
    return response
