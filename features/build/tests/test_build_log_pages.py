"""Incremental byte-page reads of the authenticated build log endpoint.

A build log is append-only evidence: a follower must resume at an exact byte
offset while the job runs, detect a generation/offset/handle conflict instead
of stitching two attempts together, and must never mistake a log that is still
being written (or one that never appeared) for a complete one.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from features.auth import CurrentUser
from features.build import api as build_api
from features.build.executor import (
    SFTP_IO_TIMEOUT_SECONDS,
    BuildExecutionError,
    BuildFileMissingError,
    BuildFileVersion,
    BuildLogHandle,
    build_log_markers,
    local_build_file_version,
)
from features.build.repository import BuildStore
from features.build.service import (
    BUILD_LOG_PAGE_MAX_BYTES,
    LOG_STATE_FINAL,
    LOG_STATE_MISSING,
    LOG_STATE_PENDING,
    LOG_STATE_WRITING,
    BuildLogPageConflictError,
    BuildNotFoundError,
    BuildService,
)


# Raw bytes, including CRLF, a NUL and invalid UTF-8: base64 pages must
# preserve the stored bytes instead of decoding or re-encoding them.
LOG_BYTES = b"\x00line one\r\nline two\n\xff\xfe tail\n"


def _service(tmp_path: Path) -> BuildService:
    config_path = tmp_path / "build_servers.json"
    config_path.write_text(
        json.dumps(
            {
                "servers": [
                    {"id": "local", "backend": "local", "workspace_root": str(tmp_path)}
                ],
                "templates": [],
            }
        ),
        encoding="utf-8",
    )
    return BuildService(
        store=BuildStore(tmp_path / "build.sqlite3"), config_path=config_path
    )


def _job(
    service: BuildService,
    *,
    job_id: str = "build_log",
    status: str = "running",
    log_path: str = "",
    owner: str = "id-alice",
) -> dict:
    return service.store.create_job(
        {
            "id": job_id,
            "server_id": "local",
            "template_id": "demo",
            "status": status,
            "remote_log_path": log_path,
            "owner": owner,
            "actor_id": owner,
        }
    )


def _decode(page: dict) -> bytes:
    assert page["encoding"] == "base64"
    return base64.b64decode(page["content"])


class _ScriptedLogBackend:
    """Backend whose log handle reports scripted identities and markers.

    Truncation and replacement are not reliably inducible on a real file, so
    these cases drive ``revalidate`` from a list instead.
    """

    def __init__(
        self,
        payload: bytes,
        *,
        after: list[BuildFileVersion] | None = None,
        read_error: OSError | None = None,
        closed: bool = False,
    ) -> None:
        self.payload = payload
        self.after = list(after or [])
        self.read_error = read_error
        self.closed = closed
        self.opened = 0

    @contextmanager
    def open_log(self, *, server: dict, path: str, done_path: str = ""):
        del server, path, done_path
        self.opened += 1
        size = len(self.payload)
        yield BuildLogHandle(
            stream=_GuardedStream(self.payload, self.read_error),
            version=BuildFileVersion(
                size=size, path_size=size, inode=7, mtime_ns=100, ctime_ns=100
            ),
            revalidate=self._next_version,
            is_closed=lambda: self.closed,
        )

    def _next_version(self) -> BuildFileVersion:
        if self.after:
            return self.after.pop(0)
        size = len(self.payload)
        return BuildFileVersion(
            size=size, path_size=size, inode=7, mtime_ns=100, ctime_ns=100
        )


class _RewritingStream:
    """Real local log stream that rewrites its file in place on first read."""

    def __init__(self, stream, path: str, payload: bytes) -> None:
        self._stream = stream
        self._path = path
        self._payload = payload
        self._rewritten = False

    def read(self, size: int = -1) -> bytes:
        data = self._stream.read(size)
        if data and not self._rewritten:
            self._rewritten = True
            # Same length, different bytes, same inode.
            Path(self._path).write_bytes(self._payload)
        return data

    def __getattr__(self, name: str):
        return getattr(self._stream, name)


class _GuardedStream(io.BytesIO):
    """Seekable payload that can fail a read like a dropped transport."""

    def __init__(self, payload: bytes, read_error: OSError | None) -> None:
        super().__init__(payload)
        self.read_error = read_error

    def read(self, size: int = -1) -> bytes:
        if self.read_error is not None:
            raise self.read_error
        return super().read(size)


def _scripted(
    service: BuildService,
    payload: bytes,
    *,
    after: list[BuildFileVersion] | None = None,
    read_error: OSError | None = None,
    closed: bool = False,
) -> _ScriptedLogBackend:
    backend = _ScriptedLogBackend(
        payload, after=after, read_error=read_error, closed=closed
    )
    service.backends["local"] = backend
    return backend


def test_running_log_pages_are_lossless_and_resume_through_growth(tmp_path: Path):
    service = _service(tmp_path)
    log_path = tmp_path / "build.log"
    log_path.write_bytes(LOG_BYTES[:7])
    job = _job(service, log_path=str(log_path))

    first = service.read_log_page(job["id"], byte_offset=0, byte_limit=5)
    assert _decode(first) == LOG_BYTES[:5]
    assert first["coverage"] == {
        "unit": "bytes",
        "start": 0,
        "end": 5,
        "total": 7,
        "source_complete": False,
        "response_complete": False,
        "next_offset": 5,
    }
    # A running log never claims completeness and never pays for a digest.
    assert first["sha256"] is None
    assert first["status"] == "running"
    assert first["attempt_generation"] == 0
    assert first["log_state"] == LOG_STATE_WRITING
    assert first["digest_requested"] is False

    # The build appends while the follower is mid-stream.
    log_path.write_bytes(LOG_BYTES)

    seen = bytearray(_decode(first))
    cursor = first["coverage"]["next_offset"]
    while True:
        page = service.read_log_page(job["id"], byte_offset=cursor, byte_limit=4)
        chunk = _decode(page)
        seen.extend(chunk)
        assert page["coverage"]["start"] == cursor
        assert page["coverage"]["end"] == cursor + len(chunk)
        assert page["coverage"]["total"] == len(LOG_BYTES)
        assert page["coverage"]["source_complete"] is False
        assert page["sha256"] is None
        cursor = page["coverage"]["next_offset"]
        if not chunk:
            break
        assert cursor == page["coverage"]["end"]

    # Lossless: the stitched pages reproduce the appended bytes exactly, and the
    # final empty page reports the exact EOF offset instead of a null cursor.
    assert bytes(seen) == LOG_BYTES
    assert cursor == len(LOG_BYTES)


def test_page_window_is_capped_and_rejects_invalid_limits(tmp_path: Path):
    service = _service(tmp_path)
    log_path = tmp_path / "build.log"
    log_path.write_bytes(b"x" * (BUILD_LOG_PAGE_MAX_BYTES + 10))
    job = _job(service, log_path=str(log_path))

    page = service.read_log_page(
        job["id"], byte_offset=0, byte_limit=BUILD_LOG_PAGE_MAX_BYTES
    )
    assert page["coverage"]["end"] == BUILD_LOG_PAGE_MAX_BYTES
    assert len(_decode(page)) == BUILD_LOG_PAGE_MAX_BYTES
    assert page["coverage"]["next_offset"] == BUILD_LOG_PAGE_MAX_BYTES

    with pytest.raises(ValueError, match="invalid build log byte page window"):
        service.read_log_page(job["id"], byte_limit=BUILD_LOG_PAGE_MAX_BYTES + 1)
    with pytest.raises(ValueError, match="invalid build log byte page window"):
        service.read_log_page(job["id"], byte_limit=0)
    with pytest.raises(ValueError, match="invalid build log byte page window"):
        service.read_log_page(job["id"], byte_offset=-1)


def test_empty_running_log_and_never_launched_job_are_resumable(tmp_path: Path):
    service = _service(tmp_path)
    log_path = tmp_path / "build.log"
    log_path.write_bytes(b"")
    job = _job(service, log_path=str(log_path))

    page = service.read_log_page(job["id"], byte_offset=0, byte_limit=1024)
    assert _decode(page) == b""
    assert page["coverage"] == {
        "unit": "bytes",
        "start": 0,
        "end": 0,
        "total": 0,
        "source_complete": False,
        "response_complete": False,
        "next_offset": 0,
    }
    assert page["sha256"] is None
    assert page["log_state"] == LOG_STATE_WRITING

    # A running job whose launch has not materialized yet tells the follower
    # the log is pending instead of pretending it is empty.
    pending = _job(service, job_id="build_pending", log_path="")
    wait = service.read_log_page(pending["id"], byte_offset=0, byte_limit=16)
    assert wait["coverage"]["total"] == 0
    assert wait["coverage"]["next_offset"] == 0
    assert wait["coverage"]["source_complete"] is False
    assert wait["log_state"] == LOG_STATE_PENDING
    assert wait["log_reason"] == "launch_not_materialized"

    queued = _job(service, job_id="build_queued", status="queued", log_path="")
    queued_page = service.read_log_page(queued["id"], byte_offset=0, byte_limit=16)
    assert queued_page["log_state"] == LOG_STATE_PENDING
    assert queued_page["log_reason"] == "job_not_started"

    # A cursor beyond an absent log is a conflict, not a silent empty page.
    with pytest.raises(BuildLogPageConflictError, match="超出当前大小"):
        service.read_log_page(pending["id"], byte_offset=1, byte_limit=16)


def test_terminal_log_digest_is_opt_in_and_marked_complete(tmp_path: Path):
    service = _service(tmp_path)
    log_path = tmp_path / "build.log"
    log_path.write_bytes(LOG_BYTES)
    job = _job(service, status="completed", log_path=str(log_path))
    Path(build_log_markers(job["id"], str(log_path))[1]).write_text(
        "", encoding="utf-8"
    )

    plain = service.read_log_page(
        job["id"], byte_offset=0, byte_limit=BUILD_LOG_PAGE_MAX_BYTES
    )
    assert _decode(plain) == LOG_BYTES
    assert plain["sha256"] is None
    assert plain["coverage"]["source_complete"] is True
    assert plain["coverage"]["next_offset"] is None
    assert plain["coverage"]["response_complete"] is True
    assert plain["log_state"] == LOG_STATE_FINAL

    # A partial window of a finished log is resumable, never "complete".
    partial = service.read_log_page(job["id"], byte_offset=0, byte_limit=8)
    assert partial["coverage"]["source_complete"] is True
    assert partial["coverage"]["response_complete"] is False
    assert partial["coverage"]["next_offset"] == 8

    digest = service.read_log_page(
        job["id"], byte_offset=0, byte_limit=8, include_digest=True
    )
    assert digest["sha256"] == hashlib.sha256(LOG_BYTES).hexdigest()
    assert digest["digest_requested"] is True
    assert _decode(digest) == LOG_BYTES[:8]

    # Opt-in digest stays null while the job runs, even with stable content.
    running_path = tmp_path / "running.log"
    running_path.write_bytes(LOG_BYTES)
    running = _job(service, job_id="build_running", log_path=str(running_path))
    Path(build_log_markers("build_running", str(running_path))[1]).write_text(
        "", encoding="utf-8"
    )
    running_page = service.read_log_page(
        running["id"], byte_offset=0, byte_limit=8, include_digest=True
    )
    assert running_page["sha256"] is None
    assert running_page["coverage"]["source_complete"] is False


def test_final_log_continuation_requires_the_same_content_digest(tmp_path: Path):
    service = _service(tmp_path)
    log_path = tmp_path / "build.log"
    log_path.write_bytes(LOG_BYTES)
    job = _job(service, status="completed", log_path=str(log_path))
    Path(build_log_markers(job["id"], str(log_path))[1]).write_text("", encoding="utf-8")
    first = service.read_log_page(job["id"], byte_offset=0, byte_limit=8, include_digest=True)
    page = service.read_log_page(
        job["id"], byte_offset=8, byte_limit=8, expected_sha256=first["sha256"]
    )
    assert _decode(page) == LOG_BYTES[8:16]
    assert page["sha256"] == first["sha256"]
    log_path.write_bytes(b"x" * len(LOG_BYTES))
    with pytest.raises(BuildLogPageConflictError):
        service.read_log_page(
            job["id"], byte_offset=8, byte_limit=8, expected_sha256=first["sha256"]
        )


def test_final_local_log_reuses_shared_digest_for_unchanged_file(tmp_path: Path, monkeypatch):
    from foundation.storage import files as evidence_files

    service = _service(tmp_path)
    log_path = tmp_path / "cached.log"
    log_path.write_bytes(LOG_BYTES)
    job = _job(service, status="completed", log_path=str(log_path))
    Path(build_log_markers(job["id"], str(log_path))[1]).write_text("", encoding="utf-8")
    calls = []
    original = evidence_files.sha256_stream

    def count_digest(stream):
        calls.append(True)
        return original(stream)

    monkeypatch.setattr(evidence_files, "sha256_stream", count_digest)
    first = service.read_log_page(job["id"], byte_limit=8, include_digest=True)
    second = service.read_log_page(
        job["id"], byte_offset=8, byte_limit=8, expected_sha256=first["sha256"],
    )
    assert _decode(first) + _decode(second) == LOG_BYTES[:16]
    assert len(calls) == 1
    log_path.write_bytes(b"Z" * len(LOG_BYTES))
    with pytest.raises(BuildLogPageConflictError):
        service.read_log_page(
            job["id"], byte_offset=8, byte_limit=8, expected_sha256=first["sha256"],
        )
    assert len(calls) == 2


def test_local_version_detects_path_replaced_before_first_probe(tmp_path: Path):
    log_path = tmp_path / "build.log"
    replacement = tmp_path / "new.log"
    log_path.write_bytes(LOG_BYTES)
    replacement.write_bytes(b"x" * len(LOG_BYTES))
    with log_path.open("rb") as stream:
        assert local_build_file_version(str(log_path), stream).path_matches_handle is True
        replacement.replace(log_path)
        assert local_build_file_version(str(log_path), stream).path_matches_handle is False


def test_offset_and_generation_conflicts_are_decided_before_file_access(
    tmp_path: Path,
):
    service = _service(tmp_path)
    log_path = tmp_path / "build.log"
    log_path.write_bytes(b"abc")
    job = _job(service, log_path=str(log_path))

    with pytest.raises(BuildLogPageConflictError, match="超出当前大小"):
        service.read_log_page(job["id"], byte_offset=4, byte_limit=16)

    # The stored path does not exist yet, so any file access could only report
    # a transport fault. A generation mismatch must still win: the resume
    # contract is decided from the job row before the log is opened.
    log_path.unlink()
    claimed_source = _job(
        service, job_id="build_claimed", status="queued", log_path=str(log_path)
    )
    claimed = service.store.claim_queued_job(
        claimed_source["id"], server_id="local", max_concurrent=0
    )
    assert claimed["attempt_generation"] == 1

    with pytest.raises(BuildLogPageConflictError, match="执行代次已变化"):
        service.read_log_page(
            claimed["id"], byte_offset=0, byte_limit=16, expected_generation=0
        )

    log_path.write_bytes(b"abc")
    matched = service.read_log_page(
        claimed["id"], byte_offset=0, byte_limit=16, expected_generation=1
    )
    assert _decode(matched) == b"abc"
    assert matched["attempt_generation"] == 1


def test_attempt_change_after_the_read_rejects_the_page(tmp_path: Path, monkeypatch):
    service = _service(tmp_path)
    log_path = tmp_path / "build.log"
    log_path.write_bytes(LOG_BYTES)
    job = _job(service, log_path=str(log_path))

    real_get_job = service.store.get_job
    calls = {"count": 0}

    def moving_generation(job_id: str):
        calls["count"] += 1
        row = real_get_job(job_id)
        if calls["count"] > 1 and row is not None:
            # The same attempt was superseded while the page was read.
            row = {**row, "attempt_generation": int(row["attempt_generation"]) + 1}
        return row

    monkeypatch.setattr(service.store, "get_job", moving_generation)
    with pytest.raises(BuildLogPageConflictError, match="切换了执行代次"):
        service.read_log_page(job["id"], byte_offset=0, byte_limit=4)

    # A log handle that moved to another file is the same kind of conflict.
    calls["count"] = 0

    def moving_path(job_id: str):
        calls["count"] += 1
        row = real_get_job(job_id)
        if calls["count"] > 1 and row is not None:
            row = {**row, "remote_log_path": str(tmp_path / "other.log")}
        return row

    monkeypatch.setattr(service.store, "get_job", moving_path)
    with pytest.raises(BuildLogPageConflictError, match="切换了执行代次"):
        service.read_log_page(job["id"], byte_offset=0, byte_limit=4)


def test_a_job_deleted_during_the_read_is_not_found(tmp_path: Path, monkeypatch):
    service = _service(tmp_path)
    log_path = tmp_path / "build.log"
    log_path.write_bytes(LOG_BYTES)
    job = _job(service, log_path=str(log_path))

    real_get_job = service.store.get_job
    calls = {"count": 0}

    def vanishing(job_id: str):
        calls["count"] += 1
        if calls["count"] > 1:
            return None
        return real_get_job(job_id)

    monkeypatch.setattr(service.store, "get_job", vanishing)
    with pytest.raises(BuildNotFoundError):
        service.read_log_page(job["id"], byte_offset=0, byte_limit=4)


def test_truncated_or_replaced_log_during_read_is_a_conflict(tmp_path: Path):
    service = _service(tmp_path)
    job = _job(service, job_id="build_script", log_path="/srv/build.log")

    # Truncation below the served window: the stitched pages would be corrupt.
    _scripted(
        service, LOG_BYTES, after=[BuildFileVersion(size=3, path_size=3, inode=7)]
    )
    with pytest.raises(BuildLogPageConflictError, match="被截断"):
        service.read_log_page(job["id"], byte_offset=0, byte_limit=16)

    # The launcher truncates a reused log path: same size, different file.
    _scripted(
        service,
        LOG_BYTES,
        after=[
            BuildFileVersion(
                size=len(LOG_BYTES), path_size=len(LOG_BYTES), inode=9
            )
        ],
    )
    with pytest.raises(BuildLogPageConflictError, match="被替换"):
        service.read_log_page(job["id"], byte_offset=0, byte_limit=16)

    # The path disappeared (or was replaced by a longer file) after opening.
    _scripted(service, LOG_BYTES, after=[BuildFileVersion()])
    with pytest.raises(BuildLogPageConflictError, match="已消失"):
        service.read_log_page(job["id"], byte_offset=0, byte_limit=16)

    _scripted(
        service,
        LOG_BYTES,
        after=[
            BuildFileVersion(
                size=len(LOG_BYTES), path_size=999, inode=7
            )
        ],
    )
    with pytest.raises(BuildLogPageConflictError, match="被替换"):
        service.read_log_page(job["id"], byte_offset=0, byte_limit=16)

    # A read failure whose source is intact stays a transport error (503).
    _scripted(service, LOG_BYTES, read_error=OSError("channel closed"))
    with pytest.raises(BuildExecutionError) as failure:
        service.read_log_page(job["id"], byte_offset=0, byte_limit=16)
    assert not isinstance(failure.value, BuildLogPageConflictError)
    assert "读取构建日志失败" in str(failure.value)

    # The same read failure after truncation is a resume conflict (409).
    _scripted(
        service,
        LOG_BYTES,
        read_error=OSError("channel closed"),
        after=[BuildFileVersion(size=2, path_size=2, inode=7)],
    )
    with pytest.raises(BuildLogPageConflictError, match="被截断"):
        service.read_log_page(job["id"], byte_offset=0, byte_limit=16)


def test_shrink_above_the_page_end_still_blocks_reuse_of_the_cursor(
    tmp_path: Path,
):
    service = _service(tmp_path)
    job = _job(service, job_id="build_shrink", log_path="/srv/build.log")

    # The served window is 0..4 of a 20-byte log, so the old cursor (4) still
    # fits the shrunken 8-byte file: only the size regression reveals that the
    # bytes at that offset are no longer the ones a follower already stitched.
    _scripted(
        service,
        b"x" * 20,
        after=[BuildFileVersion(size=8, path_size=8, inode=7)],
    )
    with pytest.raises(BuildLogPageConflictError, match="收缩"):
        service.read_log_page(job["id"], byte_offset=0, byte_limit=4)

    # Appending to an open log is exactly what a running build does.
    _scripted(
        service,
        b"x" * 20,
        after=[BuildFileVersion(size=64, path_size=64, inode=7)],
    )
    grown = service.read_log_page(job["id"], byte_offset=4, byte_limit=4)
    assert _decode(grown) == b"xxxx"
    assert grown["log_state"] == LOG_STATE_WRITING


def test_closed_log_rejects_an_observed_rewrite_even_at_equal_size(tmp_path: Path):
    service = _service(tmp_path)
    job = _job(service, job_id="build_rewrite", status="completed", log_path="/srv/log")

    # Same size, same inode, new timestamps: an in-place rewrite of a closed log.
    _scripted(
        service,
        LOG_BYTES,
        closed=True,
        after=[
            BuildFileVersion(
                size=len(LOG_BYTES), path_size=len(LOG_BYTES), inode=7,
                mtime_ns=1, ctime_ns=1,
            )
        ],
    )
    with pytest.raises(BuildLogPageConflictError, match="被替换或改写"):
        service.read_log_page(job["id"], byte_offset=0, byte_limit=16)

    # A running log legitimately gets new timestamps on every append.
    running = _job(service, job_id="build_running_ts", log_path="/srv/log")
    _scripted(
        service,
        LOG_BYTES,
        after=[
            BuildFileVersion(
                size=len(LOG_BYTES) + 4, path_size=len(LOG_BYTES) + 4, inode=7,
                mtime_ns=2, ctime_ns=2,
            )
        ],
    )
    page = service.read_log_page(running["id"], byte_offset=0, byte_limit=4096)
    assert _decode(page) == LOG_BYTES
    assert page["log_state"] == LOG_STATE_WRITING


def test_local_same_size_rewrite_around_hash_and_read_is_a_conflict(tmp_path: Path):
    """A real local file rewritten in place must never yield a stale-labelled page."""
    service = _service(tmp_path)
    log_path = tmp_path / "build.log"
    log_path.write_bytes(LOG_BYTES)
    job = _job(service, job_id="build_local", status="completed", log_path=str(log_path))
    Path(build_log_markers(job["id"], str(log_path))[1]).write_text(
        "", encoding="utf-8"
    )

    class RewritingBackend:
        """Opens the real log and rewrites it to the same size mid-read."""

        @contextmanager
        def open_log(self, *, server: dict, path: str, done_path: str = ""):
            del server
            with open(path, "rb") as stream:
                proxy = _RewritingStream(stream, path, b"Y" * len(LOG_BYTES))
                yield BuildLogHandle(
                    stream=proxy,
                    version=local_build_file_version(path, stream),
                    revalidate=lambda: local_build_file_version(path, stream),
                    is_closed=lambda: bool(done_path) and os.path.exists(done_path),
                )

    service.backends["local"] = RewritingBackend()
    with pytest.raises(BuildLogPageConflictError, match="被替换或改写"):
        service.read_log_page(
            job["id"], byte_offset=0, byte_limit=16, include_digest=True
        )


def test_digest_describes_the_bytes_returned_when_metadata_cannot_prove_it(
    tmp_path: Path,
):
    """Remote logs: the page is a slice of the spooled, hashed bytes."""
    service = _service(tmp_path)
    job = _job(service, job_id="build_spool", status="completed", log_path="/srv/log")

    # A transport that reports no identity change at all (SFTP same-tick
    # rewrite) cannot prove the file stopped changing; the digest must still
    # describe whatever page is returned instead of a separate re-read.
    backend = _scripted(service, LOG_BYTES, closed=True)
    page = service.read_log_page(
        job["id"], byte_offset=0, byte_limit=len(LOG_BYTES), include_digest=True
    )
    assert backend.opened == 1
    assert page["sha256"] == hashlib.sha256(LOG_BYTES).hexdigest()
    assert _decode(page) == LOG_BYTES

    tail = service.read_log_page(
        job["id"], byte_offset=8, byte_limit=4, include_digest=True
    )
    assert tail["sha256"] == hashlib.sha256(LOG_BYTES).hexdigest()
    assert _decode(tail) == LOG_BYTES[8:12]


def test_digest_is_only_offered_once_the_launcher_closed_the_log(tmp_path: Path):
    service = _service(tmp_path)
    job = _job(
        service, job_id="build_digest", status="completed", log_path="/srv/build.log"
    )

    # Growth between hashing and the page read would leave the digest covering
    # bytes the caller never received, so the page is refused.
    _scripted(
        service,
        LOG_BYTES,
        closed=True,
        after=[
            BuildFileVersion(
                size=len(LOG_BYTES) + 5, path_size=len(LOG_BYTES) + 5, inode=7
            )
        ],
    )
    with pytest.raises(BuildLogPageConflictError, match="摘要读取前发生变化"):
        service.read_log_page(
            job["id"], byte_offset=0, byte_limit=16, include_digest=True
        )

    # A terminal job without the launcher's completion marker has no proven
    # final content, so no digest is computed at all.
    _scripted(service, LOG_BYTES)
    unproven = service.read_log_page(
        job["id"], byte_offset=0, byte_limit=16, include_digest=True
    )
    assert unproven["sha256"] is None
    assert unproven["digest_requested"] is True
    assert unproven["log_state"] == LOG_STATE_WRITING
    assert unproven["coverage"]["source_complete"] is False


def test_terminal_completeness_requires_the_launcher_marker(tmp_path: Path):
    service = _service(tmp_path)
    job = _job(
        service, job_id="build_done", status="completed", log_path="/srv/build.log"
    )

    # Equal stats around the read are not proof of closure: an idle build can
    # append afterwards, so a terminal job without ``.done`` stays incomplete.
    _scripted(service, LOG_BYTES)
    opened = service.read_log_page(job["id"], byte_offset=0, byte_limit=16)
    assert opened["log_state"] == LOG_STATE_WRITING
    assert opened["log_reason"] == "log_not_final"
    assert opened["coverage"]["source_complete"] is False
    assert opened["coverage"]["response_complete"] is False
    assert opened["coverage"]["next_offset"] == opened["coverage"]["end"]

    # The launcher's marker is durable proof the log redirect closed.
    _scripted(service, LOG_BYTES, closed=True)
    final = service.read_log_page(job["id"], byte_offset=0, byte_limit=16)
    assert final["log_state"] == LOG_STATE_FINAL
    assert final["log_reason"] == ""
    assert final["coverage"]["source_complete"] is True
    # A closed log still hands out resumable windows: only the window that
    # reaches the end reports no next offset.
    assert final["coverage"]["next_offset"] == 16
    tail = service.read_log_page(
        job["id"], byte_offset=final["coverage"]["next_offset"], byte_limit=16
    )
    assert _decode(tail) == LOG_BYTES[16:]
    assert tail["coverage"]["source_complete"] is True
    assert tail["coverage"]["response_complete"] is False
    assert tail["coverage"]["next_offset"] is None

    # A cancelled job is terminal too, but its log only becomes final once the
    # launcher's marker exists; a job that lost its log keeps saying so.
    cancelled = _job(
        service, job_id="build_cancelled", status="cancelled", log_path=""
    )
    cancelled_page = service.read_log_page(
        cancelled["id"], byte_offset=0, byte_limit=16
    )
    assert cancelled_page["log_state"] == LOG_STATE_MISSING
    assert cancelled_page["log_reason"] == "no_log_path"
    assert cancelled_page["coverage"]["source_complete"] is False
    assert cancelled_page["coverage"]["response_complete"] is False


def test_missing_or_unlaunched_log_is_never_reported_complete(tmp_path: Path):
    service = _service(tmp_path)
    log_path = tmp_path / "build.log"
    log_path.write_bytes(LOG_BYTES)
    job = _job(service, job_id="build_gone", status="completed", log_path=str(log_path))
    log_path.unlink()

    gone = service.read_log_page(job["id"], byte_offset=0, byte_limit=16)
    assert gone["log_state"] == LOG_STATE_MISSING
    assert gone["log_reason"] == "log_file_missing"
    assert gone["coverage"]["total"] == 0
    assert gone["coverage"]["source_complete"] is False
    assert gone["coverage"]["response_complete"] is False
    with pytest.raises(BuildLogPageConflictError, match="已消失"):
        service.read_log_page(job["id"], byte_offset=8, byte_limit=16)


def test_launcher_completion_marker_drives_finality_on_real_files(tmp_path: Path):
    """Production layout: finality follows the marker the launcher writes."""
    from features.build.executor import SshTmuxBuildBackend

    service = _service(tmp_path)
    paths = SshTmuxBuildBackend._launch_paths("build_real", str(tmp_path))
    log_path = Path(paths["log_path"])
    log_path.parent.mkdir(parents=True)
    first_half = b"line one\n"
    log_path.write_bytes(first_half)
    assert build_log_markers("build_real", paths["log_path"]) == (
        paths["rc_path"],
        paths["done_path"],
    )
    job = _job(
        service, job_id="build_real", status="completed", log_path=str(log_path)
    )

    opened = service.read_log_page(job["id"], byte_offset=0, byte_limit=4096)
    assert _decode(opened) == first_half
    assert opened["log_state"] == LOG_STATE_WRITING
    assert opened["coverage"]["source_complete"] is False
    assert opened["coverage"]["next_offset"] == len(first_half)

    # The build keeps writing after the page, then the launcher closes the log.
    log_path.write_bytes(first_half + b"line two\n")
    resumed = service.read_log_page(
        job["id"], byte_offset=opened["coverage"]["next_offset"], byte_limit=4096
    )
    assert _decode(resumed) == b"line two\n"
    assert resumed["log_state"] == LOG_STATE_WRITING
    assert resumed["coverage"]["source_complete"] is False

    Path(paths["done_path"]).write_text("", encoding="utf-8")
    final = service.read_log_page(job["id"], byte_offset=0, byte_limit=4096)
    assert final["log_state"] == LOG_STATE_FINAL
    assert _decode(final) == first_half + b"line two\n"
    assert final["coverage"]["source_complete"] is True
    assert final["coverage"]["response_complete"] is True
    assert final["coverage"]["next_offset"] is None

    digest = service.read_log_page(
        job["id"], byte_offset=0, byte_limit=4096, include_digest=True
    )
    assert digest["sha256"] == hashlib.sha256(first_half + b"line two\n").hexdigest()


def test_sftp_log_accepts_empty_or_missing_log_but_artifacts_require_content(
    monkeypatch,
):
    """The shared SFTP opener gates emptiness on the caller's requirement."""
    import paramiko

    from features.build.executor import SshTmuxBuildBackend

    class FakeStat:
        def __init__(self, size: int):
            self.st_size = size

    class FakeSftp:
        def __init__(self, files: dict[str, bytes]):
            self.files = files

        def stat(self, path):
            if path == "/logs/unknown.done":
                raise OSError("SFTP marker probe failed")
            if path not in self.files:
                raise FileNotFoundError(path)
            return FakeStat(len(self.files[path]))

        def open(self, path, _mode):
            return io.BytesIO(self.files[path])

        def close(self):
            return None

    class FakeSsh:
        def __init__(self, files: dict[str, bytes]):
            self.files = files

        def close(self):
            return None

        def open_sftp(self):
            return FakeSftp(self.files)

    server = {"id": "remote", "backend": "ssh", "host": "build.example"}
    backend = SshTmuxBuildBackend()
    sftp_timeouts: list[int | None] = []

    def fake_open_sftp_channel(ssh, timeout=None):
        sftp_timeouts.append(timeout)
        return ssh.open_sftp()

    monkeypatch.setattr(
        "features.build.executor.open_sftp_channel", fake_open_sftp_channel
    )

    def connect(files: dict[str, bytes]):
        monkeypatch.setattr(
            "features.build.executor.open_ssh_connection",
            lambda **_kwargs: FakeSsh(files),
        )

    connect({"/logs/build.log": b"", "/logs/build.log.done": b"",
             "/out/update.img": b""})
    with backend.open_log(
        server=server, path="/logs/build.log", done_path="/logs/build.log.done"
    ) as handle:
        assert handle.stream.read() == b""
        assert handle.version.size == 0
        assert handle.revalidate().size == 0
        assert handle.is_closed() is True

    with backend.open_log(
        server=server, path="/logs/build.log", done_path="/logs/unknown.done"
    ) as handle:
        assert handle.is_closed() is False

    with pytest.raises(
        BuildExecutionError, match="构建产物文件为空"
    ), backend.open_artifact(server=server, path="/out/update.img"):
        pass

    connect({"/out/update.img": LOG_BYTES})
    with backend.open_artifact(server=server, path="/out/update.img") as (
        stream,
        size,
    ):
        assert stream.read() == LOG_BYTES
        assert size == len(LOG_BYTES)

    # A log path with no file yet is missing evidence, not a transport fault.
    connect({})
    with pytest.raises(
        BuildFileMissingError, match="构建文件不存在"
    ), backend.open_log(server=server, path="/logs/missing.log"):
        pass

    def unreachable(**_kwargs):
        raise paramiko.SSHException("handshake failed")

    monkeypatch.setattr("features.build.executor.open_ssh_connection", unreachable)
    with pytest.raises(
        BuildExecutionError, match="读取远端构建文件失败"
    ), backend.open_log(server=server, path="/logs/build.log"):
        pass

    # 连接握手在 SFTP 通道建立前失败：通道尚未打开，不记超时。
    assert sftp_timeouts == [SFTP_IO_TIMEOUT_SECONDS] * 5


def test_sftp_artifact_prefetch_pipelines_bounded_reads(monkeypatch):
    """A large remote artifact pipelines bounded SFTP reads instead of stalling."""
    import paramiko

    from features.build.executor import SshTmuxBuildBackend

    calls = []

    class FakeStat:
        st_size = 1024

    class FakeSFTPFile:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return None

        def prefetch(self, file_size=None, max_concurrent_requests=None):
            calls.append((file_size, max_concurrent_requests))

        def read(self):
            return b"x" * 1024

    class FakeSftp:
        def stat(self, _path):
            return FakeStat()

        def open(self, _path, _mode):
            return FakeSFTPFile()

        def close(self):
            return None

    class FakeSsh:
        def close(self):
            return None

        def open_sftp(self):
            return FakeSftp()

    monkeypatch.setattr(paramiko, "SFTPFile", FakeSFTPFile)
    monkeypatch.setattr(
        "features.build.executor.open_sftp_channel", lambda ssh, timeout=None: ssh.open_sftp(),
    )
    monkeypatch.setattr(
        "features.build.executor.open_ssh_connection", lambda **_kwargs: FakeSsh(),
    )
    backend = SshTmuxBuildBackend()
    server = {"id": "remote", "backend": "ssh", "host": "build.example"}
    with backend.open_artifact(server=server, path="/out/update.img") as (stream, size):
        assert stream.read() == b"x" * 1024
        assert size == 1024
    assert calls == [(1024, 64)]


def _api_client(service: BuildService) -> TestClient:
    app = FastAPI()

    @app.middleware("http")
    async def test_identity(request: Request, call_next):
        username = request.headers.get("X-Test-User", "alice")
        role = request.headers.get("X-Test-Role", "user")
        scopes = [
            item
            for item in request.headers.get("X-Test-Scopes", "").split(",")
            if item.strip()
        ]
        request.state.current_user = CurrentUser(
            id=f"id-{username}",
            username=username,
            role=role,
            extra_permissions=frozenset(scopes),
            resource_owner_id=(
                f"owner-{username}" if role == "agent_service" else f"id-{username}"
            ),
        )
        request.state.auth_method = "agent_token" if role == "agent_service" else "session"
        return await call_next(request)

    app.include_router(build_api.router)
    return TestClient(app)


@pytest.fixture()
def log_api(tmp_path: Path):
    service = _service(tmp_path)
    log_path = tmp_path / "build.log"
    log_path.write_bytes(LOG_BYTES)
    job = _job(service, log_path=str(log_path))
    other = _job(service, job_id="bob-job", log_path=str(log_path), owner="id-bob")
    # An agent Service Token resolves to the enrolling ACCOUNT partition.
    agent_job = _job(
        service, job_id="agent-job", log_path=str(log_path), owner="owner-eve"
    )
    client = _api_client(service)
    with patch.object(build_api, "build_service", service):
        try:
            yield client, job, other, agent_job
        finally:
            client.close()


def test_api_byte_page_returns_base64_bytes_for_the_owner(log_api):
    client, job, _other, _agent_job = log_api

    response = client.get(
        f"/api/build/jobs/{job['id']}/log", params={"byte_offset": 0, "byte_limit": 6}
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert base64.b64decode(data["content"]) == LOG_BYTES[:6]
    assert data["coverage"]["next_offset"] == 6
    assert data["coverage"]["source_complete"] is False
    assert data["log_state"] == LOG_STATE_WRITING
    assert data["sha256"] is None


def test_api_default_line_tail_response_is_unchanged(log_api):
    client, job, _other, _agent_job = log_api
    Path(job["remote_log_path"]).write_bytes(b"alpha\nbeta\n")

    response = client.get(f"/api/build/jobs/{job['id']}/log")

    assert response.status_code == 200
    data = response.json()["data"]
    assert set(data) == {"text"}
    assert data["text"] == "alpha\nbeta\n"


def test_api_page_window_is_validated_before_any_read(log_api):
    client, job, _other, _agent_job = log_api

    too_large = client.get(
        f"/api/build/jobs/{job['id']}/log",
        params={"byte_offset": 0, "byte_limit": BUILD_LOG_PAGE_MAX_BYTES + 1},
    )
    negative = client.get(
        f"/api/build/jobs/{job['id']}/log", params={"byte_offset": -1}
    )
    zero = client.get(
        f"/api/build/jobs/{job['id']}/log",
        params={"byte_offset": 0, "byte_limit": 0},
    )
    generation = client.get(
        f"/api/build/jobs/{job['id']}/log", params={"expected_generation": -1}
    )

    assert [item.status_code for item in (too_large, negative, zero, generation)] == [
        422,
        422,
        422,
        422,
    ]


def test_api_log_page_honors_owner_and_scope_boundaries(log_api):
    client, job, other, agent_job = log_api

    hidden = client.get(
        f"/api/build/jobs/{other['id']}/log", params={"byte_offset": 0}
    )
    assert hidden.status_code == 404

    denied = client.get(
        f"/api/build/jobs/{job['id']}/log",
        params={"byte_offset": 0},
        headers={"X-Test-Role": "agent_service"},
    )
    assert denied.status_code == 403

    allowed = client.get(
        f"/api/build/jobs/{agent_job['id']}/log",
        params={"byte_offset": 0},
        headers={
            "X-Test-User": "eve",
            "X-Test-Role": "agent_service",
            "X-Test-Scopes": "build.read",
        },
    )
    assert allowed.status_code == 200
    assert base64.b64decode(allowed.json()["data"]["content"]) == LOG_BYTES

    # build.read does not widen ownership across accounts.
    cross_account = client.get(
        f"/api/build/jobs/{job['id']}/log",
        params={"byte_offset": 0},
        headers={
            "X-Test-User": "eve",
            "X-Test-Role": "agent_service",
            "X-Test-Scopes": "build.read",
        },
    )
    assert cross_account.status_code == 404

    admin = client.get(
        f"/api/build/jobs/{other['id']}/log",
        params={"byte_offset": 0},
        headers={"X-Test-User": "root", "X-Test-Role": "admin"},
    )
    assert admin.status_code == 200


def test_api_reports_resume_conflicts_and_io_failures_typed(log_api, monkeypatch):
    client, job, _other, _agent_job = log_api

    conflicted = client.get(
        f"/api/build/jobs/{job['id']}/log", params={"byte_offset": 4096}
    )
    assert conflicted.status_code == 409
    payload = conflicted.json()
    assert payload["success"] is False
    assert payload["code"] == "STATE_CONFLICT"

    generation = client.get(
        f"/api/build/jobs/{job['id']}/log",
        params={"byte_offset": 0, "expected_generation": 7},
    )
    assert generation.status_code == 409
    assert generation.json()["code"] == "STATE_CONFLICT"

    def fail(*_args, **_kwargs):
        raise BuildExecutionError("连接构建服务器失败")

    monkeypatch.setattr(build_api.build_service, "read_log_page", fail)
    unavailable = client.get(
        f"/api/build/jobs/{job['id']}/log", params={"byte_offset": 0}
    )
    assert unavailable.status_code == 503
    monkeypatch.undo()

    unknown = client.get("/api/build/jobs/build_unknown/log", params={"byte_offset": 0})
    assert unknown.status_code == 404


def test_digest_is_offered_only_for_a_terminal_log(log_api):
    client, job, _other, _agent_job = log_api

    running = client.get(
        f"/api/build/jobs/{job['id']}/log",
        params={"byte_offset": 0, "include_digest": "true"},
    )
    assert running.status_code == 200
    assert running.json()["data"]["sha256"] is None
    assert running.json()["data"]["digest_requested"] is True

    service = build_api.build_service
    service.store.update_job(job["id"], expected_status="running", status="completed")
    # The status alone is not proof of closure; the launcher marker is.
    Path(build_log_markers(job["id"], job["remote_log_path"])[1]).write_text(
        "", encoding="utf-8"
    )
    finished = client.get(
        f"/api/build/jobs/{job['id']}/log",
        params={"byte_offset": 0, "include_digest": "true"},
    )
    assert finished.status_code == 200
    data = finished.json()["data"]
    assert data["sha256"] == hashlib.sha256(LOG_BYTES).hexdigest()
    assert data["coverage"]["source_complete"] is True
    assert data["coverage"]["response_complete"] is True
    assert data["coverage"]["next_offset"] is None
    assert data["log_state"] == LOG_STATE_FINAL

    continued = client.get(
        f"/api/build/jobs/{job['id']}/log",
        params={"byte_offset": 1, "expected_sha256": data["sha256"]},
    )
    assert continued.status_code == 200
    assert continued.json()["data"]["sha256"] == data["sha256"]
    wrong = client.get(
        f"/api/build/jobs/{job['id']}/log",
        params={"byte_offset": 1, "expected_sha256": "0" * 64},
    )
    assert wrong.status_code == 409


def test_sse_stream_emits_incremental_chunks_and_done(log_api):
    client, job, _other, _agent_job = log_api
    service = build_api.build_service
    service.store.update_job(job["id"], expected_status="running", status="completed")
    Path(build_log_markers(job["id"], job["remote_log_path"])[1]).write_text(
        "", encoding="utf-8"
    )

    with client.stream(
        "GET",
        f"/api/build/jobs/{job['id']}/log/stream",
        params={"byte_offset": 0, "byte_limit": 10},
    ) as resp:
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers["content-type"]
        body = "".join(resp.iter_text())

    events = []
    for block in body.strip().split("\n\n"):
        ev_type = None
        ev_data = None
        for line in block.splitlines():
            if line.startswith("event: "):
                ev_type = line[7:].strip()
            elif line.startswith("data: "):
                ev_data = json.loads(line[6:])
        if ev_type:
            events.append((ev_type, ev_data))

    chunks = [payload for ev, payload in events if ev == "chunk"]
    assert len(chunks) >= 2
    stitched = b"".join(_decode(c) for c in chunks)
    assert stitched == LOG_BYTES
    assert events[-1][0] == "done"
    assert events[-1][1]["source_complete"] is True
    assert events[-1][1]["byte_offset"] == len(LOG_BYTES)

    missing = client.get("/api/build/jobs/build_unknown/log/stream")
    assert missing.status_code == 404
