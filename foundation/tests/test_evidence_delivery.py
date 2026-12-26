"""A response may only serve the private evidence copy its digest was computed from."""

import asyncio
import hashlib
import json
import os
import stat
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from foundation.config.paths import runtime_tmp_root
from foundation.observability import evidence_delivery
from foundation.observability.evidence_delivery import (
    PinnedEvidence,
    discard_pinned_evidence,
    pin_evidence_file,
    pinned_evidence_handoff,
    pinned_evidence_response,
)
from foundation.storage import files as evidence_files
from foundation.storage.files import (
    EvidenceDigestMismatchError,
    EvidenceFileChangedError,
    open_regular_file,
)
from foundation.web.error_model import ApiError


PAYLOAD = "证据原件\n".encode() + bytes(range(0x80, 0x90)) + b"\xff\xfe\x00tail"
DIGEST = hashlib.sha256(PAYLOAD).hexdigest()


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "evidence.bin"
    path.write_bytes(PAYLOAD)
    return path


def _scratch_copies():
    """Private evidence directories that currently exist under the scratch root."""
    root = runtime_tmp_root()
    if not root.is_dir():
        return []
    return sorted(path.name for path in root.iterdir() if path.name.startswith("gms-evidence-"))


def _scope(request_headers=None):
    """Minimal ASGI HTTP scope for invoking a response object directly."""
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/evidence/download",
        "raw_path": b"/api/evidence/download",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (str(key).lower().encode("latin-1"), str(value).encode("latin-1"))
            for key, value in (request_headers or {}).items()
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    }


async def _collect(response, request_headers=None):
    messages = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        messages.append(message)

    await response(_scope(request_headers), receive, send)
    start = messages[0]
    headers = {
        key.decode("latin-1"): value.decode("latin-1")
        for key, value in start["headers"]
    }
    body = b"".join(
        message.get("body", b"")
        for message in messages
        if message["type"] == "http.response.body"
    )
    return start["status"], headers, body


def test_pin_copies_and_digests_the_bytes_of_the_opened_file(source):
    before = _scratch_copies()

    pinned = pin_evidence_file(lambda: open_regular_file(source), name="evidence.bin")

    assert isinstance(pinned, PinnedEvidence)
    assert pinned.sha256 == DIGEST
    assert Path(pinned.directory).is_relative_to(runtime_tmp_root())
    assert Path(pinned.path).parent == Path(pinned.directory)
    assert Path(pinned.path).name == "evidence.bin"
    assert stat.S_IMODE(os.stat(pinned.path).st_mode) == 0o600
    assert Path(pinned.path).read_bytes() == PAYLOAD
    assert _scratch_copies() == sorted([*before, Path(pinned.directory).name])

    discard_pinned_evidence(pinned.directory)
    # Releasing an already released copy is harmless.
    discard_pinned_evidence(pinned.directory)
    assert _scratch_copies() == before


def test_pin_copies_the_whole_file_from_the_opener_descriptor(tmp_path):
    path = tmp_path / "evidence.bin"
    path.write_bytes(PAYLOAD)
    opened = []

    def open_partly_read():
        # The opener hands a live handle to the pin, which owns closing it.
        handle = open(path, "rb")  # noqa: SIM115
        handle.seek(11)
        opened.append(handle)
        return handle

    pinned = pin_evidence_file(open_partly_read, name="evidence.bin")

    assert Path(pinned.path).read_bytes() == PAYLOAD
    assert pinned.sha256 == DIGEST
    assert opened[0].closed
    discard_pinned_evidence(pinned.directory)


def test_pin_checks_a_recorded_digest_before_the_copy_can_be_served(source):
    before = _scratch_copies()
    declared = hashlib.sha256(b"declared by an earlier download").hexdigest()

    with pytest.raises(EvidenceDigestMismatchError) as refused:
        pin_evidence_file(
            lambda: open_regular_file(source), expected_sha256=declared, name="evidence.bin"
        )

    assert refused.value.details == {"expected_sha256": declared, "actual_sha256": DIGEST}
    assert _scratch_copies() == before

    # 已登记摘要与字节一致时照常交付；大小写与首尾空白不构成不匹配。
    pinned = pin_evidence_file(
        lambda: open_regular_file(source), expected_sha256=f"  {DIGEST.upper()} ", name="evidence.bin"
    )
    assert pinned.sha256 == DIGEST
    discard_pinned_evidence(pinned.directory)
    assert _scratch_copies() == before


@pytest.mark.parametrize("rewrite", ["grows", "same size"])
def test_pin_refuses_a_file_rewritten_during_the_copy(source, rewrite):
    before = _scratch_copies()
    original = evidence_files.evidence_file_version
    seen = []

    def rewrite_after_first_version(handle):
        version = original(handle)
        seen.append(version)
        if len(seen) == 1:
            if rewrite == "grows":
                with source.open("ab") as extra:
                    extra.write(b"grew while copying")
            else:
                # 同大小改写：长度不变，只有打开描述符的版本能识别。
                info = source.stat()
                source.write_bytes(b"x" * info.st_size)
                os.utime(source, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000))
        return version

    with patch.object(
        evidence_files, "evidence_file_version", side_effect=rewrite_after_first_version
    ), pytest.raises(EvidenceFileChangedError) as refused:
        pin_evidence_file(lambda: open_regular_file(source), name="evidence.bin")

    # 版本变化不是摘要判定：异常不携带 expected/actual 摘要。
    assert not isinstance(refused.value, EvidenceDigestMismatchError)
    assert not hasattr(refused.value, "details")
    assert _scratch_copies() == before


def test_pin_leaves_nothing_behind_when_the_open_fails(source):
    before = _scratch_copies()

    def missing():
        raise FileNotFoundError(str(source))

    with pytest.raises(FileNotFoundError):
        pin_evidence_file(missing, name="evidence.bin")
    with pytest.raises(IsADirectoryError):
        pin_evidence_file(lambda: open_regular_file(source.parent), name="evidence.bin")
    assert _scratch_copies() == before


def test_pin_removes_its_copy_when_writing_the_copy_fails(source):
    before = _scratch_copies()
    real_fdopen = os.fdopen

    class FailingSink:
        def __init__(self, handle):
            self._handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            self._handle.close()

        def write(self, data):
            self._handle.write(data)
            raise OSError("disk full")

    def failing_fdopen(descriptor, *args, **kwargs):
        handle = real_fdopen(descriptor, *args, **kwargs)
        if "w" in str((args[0] if args else kwargs.get("mode")) or "r"):
            return FailingSink(handle)
        return handle

    with patch.object(
        evidence_delivery.os, "fdopen", side_effect=failing_fdopen
    ), pytest.raises(OSError, match="disk full"):
        pin_evidence_file(lambda: open_regular_file(source), name="evidence.bin")

    assert _scratch_copies() == before


def test_response_serves_the_digest_bound_copy_with_the_domain_headers(source):
    pinned = pin_evidence_file(lambda: open_regular_file(source), name="report.bin")
    response = pinned_evidence_response(
        pinned,
        headers={
            "Content-Disposition": 'attachment; filename="report.bin"',
            "X-Content-Type-Options": "nosniff",
        },
    )

    assert response.media_type == "application/octet-stream"
    assert response.headers["etag"] == f'"{DIGEST}"'
    assert response.headers["x-evidence-sha256"] == DIGEST
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["accept-ranges"] == "bytes"
    assert response.headers["content-disposition"] == 'attachment; filename="report.bin"'
    assert response.headers["x-content-type-options"] == "nosniff"

    status, headers, body = asyncio.run(_collect(response))

    assert (status, body) == (200, PAYLOAD)
    assert headers["content-length"] == str(len(PAYLOAD))
    assert headers["etag"] == f'"{DIGEST}"'
    assert headers["cache-control"] == "private, no-store"
    assert not Path(pinned.directory).exists()


def test_response_owns_evidence_headers_case_insensitively(source):
    pinned = pin_evidence_file(lambda: open_regular_file(source))
    response = pinned_evidence_response(
        pinned,
        headers={
            "etag": '"stale"',
            "CACHE-CONTROL": "public, max-age=3600",
            "x-evidence-sha256": "wrong",
            "X-Content-Type-Options": "nosniff",
        },
    )
    try:
        for key, value in (
            ("etag", f'"{DIGEST}"'),
            ("cache-control", "private, no-store"),
            ("x-evidence-sha256", DIGEST),
        ):
            assert response.headers.getlist(key) == [value]
        assert response.headers["x-content-type-options"] == "nosniff"
        status, _, body = asyncio.run(_collect(response, {"range": "bytes=0-3", "if-range": '"stale"'}))
        assert (status, body) == (200, PAYLOAD)
    finally:
        discard_pinned_evidence(pinned.directory)


def test_caller_etag_cannot_bind_an_invalid_digest(source):
    pinned = pin_evidence_file(lambda: open_regular_file(source))._replace(sha256="invalid")
    with pytest.raises(ApiError):
        pinned_evidence_response(pinned, headers={"ETag": '"caller-value"'})
    assert not Path(pinned.directory).exists()


@pytest.mark.parametrize(
    ("filename", "disposition"),
    [
        ("diagram.png", 'inline; filename="diagram.png"'),
        ("图示.png", "inline; filename*=utf-8''%E5%9B%BE%E7%A4%BA.png"),
    ],
)
def test_response_keeps_the_domain_filename_and_disposition(source, filename, disposition):
    pinned = pin_evidence_file(lambda: open_regular_file(source), name="evidence.bin")
    try:
        response = pinned_evidence_response(
            pinned, media_type="image/png", filename=filename, content_disposition_type="inline"
        )
        assert response.media_type == "image/png"
        assert response.headers["content-disposition"] == disposition
        assert response.headers["etag"] == f'"{DIGEST}"'
    finally:
        discard_pinned_evidence(pinned.directory)


@pytest.mark.parametrize(
    ("media_type", "expected"),
    [
        (None, "application/octet-stream"),
        ("text/plain", "text/plain; charset=utf-8"),
        ("application/zip", "application/zip"),
    ],
)
def test_response_passes_the_caller_media_type_through(source, media_type, expected):
    pinned = pin_evidence_file(lambda: open_regular_file(source), name="evidence.log")
    try:
        response = pinned_evidence_response(pinned, media_type=media_type, filename="evidence.log")
        assert response.headers["content-type"] == expected
        # media_type 只影响类型：内容身份仍由副本摘要决定。
        assert response.headers["etag"] == f'"{DIGEST}"'
    finally:
        discard_pinned_evidence(pinned.directory)


@pytest.mark.parametrize(
    ("request_headers", "status", "body"),
    [
        ({}, 200, PAYLOAD),
        ({"range": "bytes=6-15"}, 206, PAYLOAD[6:16]),
        ({"range": "bytes=0-3", "if-range": f'"{DIGEST}"'}, 206, PAYLOAD[:4]),
        ({"range": "bytes=0-3", "if-range": '"stale-digest"'}, 200, PAYLOAD),
        ({"range": "bytes=999999-"}, 416, b""),
    ],
)
def test_response_releases_the_copy_on_every_exit(source, request_headers, status, body):
    pinned = pin_evidence_file(lambda: open_regular_file(source), name="evidence.bin")
    response = pinned_evidence_response(pinned)

    got_status, headers, got_body = asyncio.run(_collect(response, request_headers))

    assert (got_status, got_body) == (status, body)
    if status == 416:
        assert headers["content-range"] == f"bytes */{len(PAYLOAD)}"
    else:
        # 每个成功或续传的响应都带同一份字节的内容身份，且不进入任何缓存。
        assert headers["etag"] == f'"{DIGEST}"'
        assert headers["cache-control"] == "private, no-store"
    if status == 206:
        assert headers["content-range"].startswith("bytes ")
    if status == 200:
        assert "content-range" not in headers
    assert not Path(pinned.directory).exists()


def test_response_releases_the_copy_when_the_client_disconnects(source):
    pinned = pin_evidence_file(lambda: open_regular_file(source), name="evidence.bin")
    response = pinned_evidence_response(pinned)

    async def disconnect_after_first_chunk():
        messages = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            messages.append(message)
            # 首个 body chunk 之后客户端断开：ASGI 服务器抛出传输异常。
            if message["type"] == "http.response.body":
                raise ConnectionResetError("client disconnected")

        with pytest.raises(ConnectionResetError):
            await response(_scope(), receive, send)
        return messages

    messages = asyncio.run(disconnect_after_first_chunk())

    assert messages[0]["status"] == 200
    assert not Path(pinned.directory).exists()


def test_response_builder_refuses_a_copy_whose_digest_cannot_be_bound(source):
    before = _scratch_copies()
    pinned = pin_evidence_file(lambda: open_regular_file(source), name="evidence.bin")

    # 没有强校验器时绝不用 Starlette 的 mtime+size 元数据 ETag 顶替内容绑定。
    with patch.object(
        evidence_files,
        "evidence_download_headers",
        return_value={"Cache-Control": "private, no-store"},
    ), pytest.raises(ApiError) as refused:
        pinned_evidence_response(pinned)

    assert refused.value.code == "INTERNAL_ERROR"
    assert _scratch_copies() == before


@pytest.mark.parametrize("sha256", ["", "not-a-sha", "ABCDEF"])
def test_response_answers_without_bytes_when_the_digest_is_not_strong(source, sha256):
    before = _scratch_copies()
    pinned = pin_evidence_file(lambda: open_regular_file(source), name="evidence.bin")._replace(
        sha256=sha256
    )
    try:
        response = evidence_delivery.PinnedEvidenceResponse(pinned)
        assert not response.digest_bound

        status, headers, body = asyncio.run(_collect(response))

        assert status == 500
        assert json.loads(body)["code"] == "INTERNAL_ERROR"
        assert PAYLOAD[:8] not in body
        assert "etag" not in headers and "content-range" not in headers
    finally:
        discard_pinned_evidence(pinned.directory)
    assert _scratch_copies() == before


def _slow_pin(created, started, release, finished):
    real_pin = evidence_delivery.pin_evidence_file

    def slow_pin(open_source, *, expected_sha256=None, name="evidence.bin"):
        started.set()
        assert release.wait(5)
        try:
            result = real_pin(open_source, expected_sha256=expected_sha256, name=name)
            created.append(result.directory)
            return result
        finally:
            finished.set()

    return slow_pin


async def test_handoff_returns_the_pinned_copy_to_the_response(source):
    before = _scratch_copies()

    pinned = await pinned_evidence_handoff(
        lambda: open_regular_file(source), expected_sha256=DIGEST, name="evidence.bin"
    )

    assert (pinned.sha256, Path(pinned.path).read_bytes()) == (DIGEST, PAYLOAD)
    discard_pinned_evidence(pinned.directory)
    assert _scratch_copies() == before


async def test_handoff_joins_a_cancelled_copy_and_removes_it(source):
    before = _scratch_copies()
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    created = []

    # 复制线程已在运行且无法停止：负责清理的响应永远不会创建，取消传播之前
    # 必须并入该线程并清掉它的副本。
    with patch.object(
        evidence_delivery, "pin_evidence_file", side_effect=_slow_pin(created, started, release, finished)
    ):
        task = asyncio.create_task(pinned_evidence_handoff(lambda: open_regular_file(source)))
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await asyncio.to_thread(finished.wait, 5)

    assert created
    assert _scratch_copies() == before


async def test_handoff_keeps_joining_through_a_second_cancellation(source):
    before = _scratch_copies()
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    created = []

    with patch.object(
        evidence_delivery, "pin_evidence_file", side_effect=_slow_pin(created, started, release, finished)
    ):
        task = asyncio.create_task(pinned_evidence_handoff(lambda: open_regular_file(source)))
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await asyncio.to_thread(finished.wait, 5)

    # 并入等待期间再次被取消：不能因此放弃线程，副本完成后仍要清理。
    assert created
    assert _scratch_copies() == before


async def test_handoff_propagates_a_failed_copy_without_a_copy_to_release(source):
    before = _scratch_copies()

    def missing():
        raise FileNotFoundError(str(source))

    with pytest.raises(FileNotFoundError):
        await pinned_evidence_handoff(missing, name="evidence.bin")
    assert _scratch_copies() == before


async def test_join_ends_when_the_copy_itself_was_cancelled():
    work = asyncio.get_running_loop().create_future()
    work.cancel()
    await evidence_delivery._join_pinned_evidence(work)


async def test_join_ends_when_the_copy_failed_after_cancellation(caplog):
    work = asyncio.get_running_loop().create_future()
    work.set_exception(OSError("disk full"))
    with caplog.at_level("WARNING", logger="foundation.observability.evidence_delivery"):
        await evidence_delivery._join_pinned_evidence(work)
    assert any("failed after cancellation" in record.getMessage() for record in caplog.records)
