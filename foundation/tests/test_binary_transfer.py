"""Tests for the unified resumable parallel/sequential binary transfer engine."""
from __future__ import annotations

import hashlib
import threading
import time
from pathlib import Path

import pytest

from foundation.transfer.staging import (
    RangeCallableSource,
    publish_staged_file,
    stage_resumable_binary,
    sweep_stale_stage_partials,
)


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
    import os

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
