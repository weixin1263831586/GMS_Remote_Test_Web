"""Tests for the unified bottom-layer transfer core (`foundation.transfer`)."""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI, UploadFile
from fastapi.testclient import TestClient

from foundation.transfer import (
    NativeSshUnavailableError,
    SshEndpoint,
    TransferStore,
    configure_transfer_protocol,
    stream_ssh_file_native,
    transfer_router,
)
from foundation.transfer.staging import (
    RangeCallableSource,
    publish_staged_file,
    stage_resumable_binary,
    sweep_stale_stage_partials,
)
from foundation.transfer.uploads import save_upload_to_path


def test_transfer_store_pwrite_out_of_order_cas_dedup_and_hardlink(tmp_path: Path):
    store = TransferStore(tmp_path / "transfers")
    payload = b"RK3588-FIRMWARE-BLOCK-" * 4096
    digest = hashlib.sha256(payload).hexdigest()
    mid = len(payload) // 2

    session = store.create_or_resume(
        owner_id="user:alice",
        filename="update.img",
        size_bytes=len(payload),
        chunk_size=64 * 1024,
    )
    assert session.status == "uploading"

    # Out-of-order pwrite: second half first, then first half.
    part2 = payload[mid:]
    s2 = store.write_part(
        session.transfer_id,
        mid,
        part2,
        owner_id="user:alice",
        expected_sha256=hashlib.sha256(part2).hexdigest(),
    )
    assert s2.uploaded_bytes == len(part2)

    part1 = payload[:mid]
    s1 = store.write_part(session.transfer_id, 0, part1, owner_id="user:alice")
    assert s1.uploaded_bytes == len(payload)

    done = store.complete(session.transfer_id, owner_id="user:alice", expected_sha256=digest)
    assert done.status == "completed"
    assert done.sha256 == digest
    assert store.has_blob(digest)

    # Cross-account caller cannot instant-dedup without proving byte possession.
    cross_account = store.create_or_resume(
        owner_id="user:bob",
        filename="update-copy.img",
        size_bytes=len(payload),
        sha256=digest,
    )
    assert cross_account.status == "uploading"

    # Same owner with identical sha256 hits instant CAS dedup (秒传).
    dedup = store.create_or_resume(
        owner_id="user:alice",
        filename="update-copy.img",
        size_bytes=len(payload),
        sha256=digest,
    )
    assert dedup.status == "completed"
    assert dedup.uploaded_bytes == len(payload)

    # Zero-copy hardlink materialization shares inode on same filesystem.
    out = tmp_path / "materialized" / "update.img"
    store.materialize_to(dedup.transfer_id, out)
    assert out.read_bytes() == payload
    assert out.stat().st_ino == store.blob_path(digest).stat().st_ino

    # Expired completed sessions must not grant instant CAS dedup before sweep_stale().
    for entry in store.sessions_dir.iterdir():
        meta = store._read_meta(entry.name)
        if meta is not None and meta.get("status") == "completed":
            meta["updated_at"] = 1.0
            store._write_meta(entry.name, meta)
    expired_retry = store.create_or_resume(
        owner_id="user:alice",
        filename="update-expired.img",
        size_bytes=len(payload),
        sha256=digest,
    )
    assert expired_retry.status == "uploading"


def test_http_transfer_protocol_four_endpoints_and_range(tmp_path: Path):
    store = TransferStore(tmp_path / "http_transfers")
    app = FastAPI()
    configure_transfer_protocol(auth_resolver=lambda _req: "user:tester", store=store)
    app.include_router(transfer_router)
    client = TestClient(app)

    payload = bytes(range(256)) * 64  # 16 KiB
    digest = hashlib.sha256(payload).hexdigest()

    created = client.post(
        "/api/transfers",
        json={"filename": "boot.img", "size_bytes": len(payload), "chunk_size": 4096},
    )
    assert created.status_code == 200
    tid = created.json()["transfer_id"]

    # Upload 2 parts with per-part SHA-256 verification.
    half = len(payload) // 2
    for offset, chunk in ((half, payload[half:]), (0, payload[:half])):
        resp = client.put(
            f"/api/transfers/{tid}/parts/{offset}",
            content=chunk,
            headers={"X-Part-SHA256": hashlib.sha256(chunk).hexdigest()},
        )
        assert resp.status_code == 200

    completed = client.post(f"/api/transfers/{tid}/complete", json={"sha256": digest})
    assert completed.status_code == 200
    assert completed.json()["status"] == "completed"

    # Full download (HTTP 200).
    full = client.get(f"/api/transfers/{tid}")
    assert full.status_code == 200
    assert full.content == payload
    assert full.headers.get("accept-ranges") == "bytes"

    # Partial download (HTTP 206 Range).
    partial = client.get(f"/api/transfers/{tid}", headers={"Range": "bytes=100-199"})
    assert partial.status_code == 206
    assert partial.content == payload[100:200]
    assert partial.headers.get("content-range") == f"bytes 100-199/{len(payload)}"


def test_http_transfer_cross_principal_grant_allows_worker_download(tmp_path: Path):
    store = TransferStore(tmp_path / "grant_transfers")
    app = FastAPI()
    configure_transfer_protocol(
        auth_resolver=lambda req: req.headers.get("X-Test-Principal", "user:alice"),
        store=store,
    )
    app.include_router(transfer_router)
    client = TestClient(app)

    payload = b"CROSS-PRINCIPAL-PAYLOAD" * 128
    digest = hashlib.sha256(payload).hexdigest()

    created = client.post(
        "/api/transfers",
        json={"filename": "update.img", "size_bytes": len(payload), "chunk_size": 4096},
        headers={"X-Test-Principal": "user:alice"},
    )
    tid = created.json()["transfer_id"]
    client.put(
        f"/api/transfers/{tid}/parts/0",
        content=payload,
        headers={"X-Test-Principal": "user:alice"},
    )
    client.post(
        f"/api/transfers/{tid}/complete",
        json={"sha256": digest},
        headers={"X-Test-Principal": "user:alice"},
    )

    # Worker is denied before grant.
    denied = client.get(
        f"/api/transfers/{tid}",
        headers={"X-Test-Principal": "worker:ats-worker-controller"},
    )
    assert denied.status_code == 404

    # Owner grants read access to worker, then worker downloads cleanly.
    granted = client.post(
        f"/api/transfers/{tid}/grants",
        json={"grantee_id": "worker:ats-worker-controller"},
        headers={"X-Test-Principal": "user:alice"},
    )
    assert granted.status_code == 200
    ok = client.get(
        f"/api/transfers/{tid}",
        headers={"X-Test-Principal": "worker:ats-worker-controller"},
    )
    assert ok.status_code == 200
    assert ok.content == payload


def test_native_ssh_stream_rejects_password_endpoint():
    endpoint = SshEndpoint(hostname="10.10.10.206", username="hcq", uses_password=True)
    assert not endpoint.can_use_native_ssh()
    with pytest.raises(NativeSshUnavailableError):
        list(stream_ssh_file_native(endpoint, "/remote/update.img", 0, 1024))


def test_parallel_range_staging_resumes_and_verifies_sha256(tmp_path: Path):
    payload = b"ABCD1234" * (700 * 1024)  # ~5.6 MiB across >4 chunks at 1 MiB slice size
    target = tmp_path / "run_1" / "update.img"
    part = tmp_path / "run_1" / ".gms-stage-test.tmp"
    seen_threads: set[int] = set()
    chunk0_done = threading.Event()
    fail_once = {"done": False}
    lock = threading.Lock()
    progress: list[dict] = []

    def fetch_range(offset: int, length: int):
        if offset >= 4 * 1024 * 1024:
            chunk0_done.wait(timeout=2)
            with lock:
                seen_threads.add(threading.get_ident())
                if not fail_once["done"]:
                    fail_once["done"] = True
                    raise ConnectionError("simulated transient drop")
        else:
            with lock:
                seen_threads.add(threading.get_ident())
        yield payload[offset : offset + length // 2]
        yield payload[offset + length // 2 : offset + length]
        if offset == 0:
            chunk0_done.set()

    src_fail = RangeCallableSource(
        fetch_range,
        size=len(payload),
        parallel_threshold_bytes=1024 * 1024,
    )
    with pytest.raises(ConnectionError, match="simulated transient drop"):
        stage_resumable_binary(
            src_fail,
            target_path=target,
            part_path=part,
            size=len(payload),
            max_bytes=20 * 1024 * 1024,
            chunk_size=1024 * 1024,
            concurrency=4,
            source_identity="job-1:update.img",
            on_progress=progress.append,
            auto_publish=False,
            keep_partial_on_error=True,
        )
    assert part.exists()
    assert Path(f"{part}.meta.json").exists()
    assert not target.exists()

    fetched_after_resume: list[int] = []

    def fetch_resumed(offset: int, length: int):
        with lock:
            seen_threads.add(threading.get_ident())
            fetched_after_resume.append(offset)
        yield payload[offset : offset + length]

    src_ok = RangeCallableSource(
        fetch_resumed,
        size=len(payload),
        parallel_threshold_bytes=1024 * 1024,
    )
    staged = stage_resumable_binary(
        src_ok,
        target_path=target,
        part_path=part,
        size=len(payload),
        max_bytes=20 * 1024 * 1024,
        chunk_size=1024 * 1024,
        concurrency=4,
        source_identity="job-1:update.img",
        on_progress=progress.append,
        auto_publish=False,
        keep_partial_on_error=True,
    )
    assert staged.sha256 == hashlib.sha256(payload).hexdigest()
    assert staged.size_bytes == len(payload)
    # Chunk 0 finished before the drop, so resume skips offset 0.
    assert 0 not in fetched_after_resume
    assert len(seen_threads) >= 2
    assert not Path(f"{part}.meta.json").exists()

    publish_staged_file(staged.part_path, target)
    assert target.read_bytes() == payload
    assert not part.exists()


def test_parallel_range_staging_rejects_overlong_slice(tmp_path: Path):
    payload_size = 2 * 1024 * 1024
    target = tmp_path / "run_over" / "update.img"
    part = tmp_path / "run_over" / ".gms-stage-over.tmp"

    def fetch_overlong(offset: int, length: int):
        yield b"x" * (length + 16)

    source = RangeCallableSource(
        fetch_overlong,
        size=payload_size,
        parallel_threshold_bytes=1024 * 1024,
    )
    with pytest.raises(ValueError, match="exceeded length"):
        stage_resumable_binary(
            source,
            target_path=target,
            part_path=part,
            size=payload_size,
            max_bytes=4 * 1024 * 1024,
            chunk_size=1024 * 1024,
            concurrency=2,
            source_identity="over-1",
            keep_partial_on_error=False,
        )
    assert not part.exists()
    assert not Path(f"{part}.meta.json").exists()


def test_sweep_stale_stage_partials_cleans_inactive_meta_and_temp(tmp_path: Path):
    active_dir = tmp_path / "run_active"
    active_dir.mkdir()
    keep_tmp = active_dir / ".gms-stage-abc.tmp"
    keep_meta = active_dir / ".gms-stage-abc.tmp.meta.json"
    keep_tmp.write_bytes(b"123")
    keep_meta.write_text("{}", encoding="utf-8")

    stale_dir = tmp_path / "run_old"
    stale_dir.mkdir()
    old_tmp = stale_dir / ".gms-stage-xyz.tmp"
    old_meta = stale_dir / ".gms-stage-xyz.tmp.meta.json"
    old_part = stale_dir / ".gms-share-123.part"
    old_part_meta = stale_dir / ".gms-share-123.part.meta.json"
    old_tmp.write_bytes(b"12345")
    old_meta.write_text("{}", encoding="utf-8")
    old_part.write_bytes(b"abcd")
    old_part_meta.write_text("{}", encoding="utf-8")

    old_ts = time.time() - 7200
    for item in (keep_tmp, keep_meta, old_tmp, old_meta, old_part, old_part_meta):
        os.utime(item, (old_ts, old_ts))

    summary = sweep_stale_stage_partials(
        tmp_path, active_run_ids={"run_active"}, max_age_seconds=1800,
    )
    assert summary["removed_files"] == 4
    assert summary["freed_bytes"] == 13
    assert keep_tmp.exists() and keep_meta.exists()
    assert not stale_dir.exists()


def test_cancelled_upload_waits_for_copy_exit():
    async def exercise():
        started = threading.Event()
        release = threading.Event()
        exited = threading.Event()
        upload = UploadFile(file=io.BytesIO(b"report"), filename="report.xml")

        def blocking_copy(source, destination, max_size):
            started.set()
            try:
                assert release.wait(5)
                assert not source.closed
                return len(source.read())
            finally:
                exited.set()

        with patch("foundation.transfer.uploads.copy_fileobj_to_path", side_effect=blocking_copy):
            task = asyncio.create_task(save_upload_to_path(upload, "unused"))
            try:
                assert await asyncio.to_thread(started.wait, 5)
                task.cancel()
                await asyncio.sleep(0)
                assert not task.done()
            finally:
                release.set()
                try:
                    with pytest.raises(asyncio.CancelledError):
                        await task
                    assert exited.is_set()
                finally:
                    await upload.close()

    asyncio.run(exercise())
