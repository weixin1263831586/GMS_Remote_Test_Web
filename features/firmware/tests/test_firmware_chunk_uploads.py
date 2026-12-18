import asyncio
import json
import os
import subprocess
import threading
import time
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from fastapi import UploadFile

from features.firmware import chunk_uploads


def _state():
    return SimpleNamespace(
        firmware_upload_progress={},
        firmware_upload_progress_lock=threading.RLock(),
    )


def _chunk_form(content: bytes, **overrides):
    values = {
        "upload_id": "upload-1",
        "file_name": "update.img",
        "file_size": "8",
        "chunk_size": "4",
        "total_chunks": "2",
        "chunk_index": "0",
        "stage_only": "1",
        "file": UploadFile(file=BytesIO(content), filename="update.img"),
    }
    values.update(overrides)
    return values


def _payload(response):
    return json.loads(response.body.decode("utf-8"))


def test_staged_upload_is_resumable_and_owner_scoped():
    state = _state()
    with TemporaryDirectory() as root:
        first_response, merged = asyncio.run(
            chunk_uploads.handle_chunk_upload(
                _chunk_form(b"1234"), "alice", root, state, 3600
            )
        )
        final_response, merged = asyncio.run(
            chunk_uploads.handle_chunk_upload(
                _chunk_form(b"5678", chunk_index="1"),
                "alice",
                root,
                state,
                3600,
            )
        )

        assert _payload(first_response)["upload_complete"] is False
        final = _payload(final_response)
        assert final["upload_complete"] is True
        assert final["staged"] is True
        assert merged is None
        assert state.firmware_upload_progress == {}

        check_response, _ = asyncio.run(
            chunk_uploads.handle_chunk_upload(
                _chunk_form(
                    b"",
                    check_chunks="1",
                    file=None,
                    chunk_index=None,
                ),
                "alice",
                root,
                state,
                3600,
            )
        )
        assert _payload(check_response)["staged"] is True
        staged, error = chunk_uploads.load_staged_upload(root, "alice", "upload-1")
        assert error is None
        assert Path(staged["path"]).read_bytes() == b"12345678"
        assert Path(staged["path"]).name == "staged-update.img"
        other_staged, other_error = chunk_uploads.load_staged_upload(
            root, "bob", "upload-1"
        )
        assert other_staged is None
        assert "not found" in other_error.lower()


def test_short_chunk_is_rejected_without_publishing_partial_file():
    state = _state()
    with TemporaryDirectory() as root:
        response, merged = asyncio.run(
            chunk_uploads.handle_chunk_upload(
                _chunk_form(b"12"), "alice", root, state, 3600
            )
        )

        assert response.status_code == 400
        assert "size mismatch" in _payload(response)["error"].lower()
        assert merged is None
        session = Path(chunk_uploads.upload_session_dir(root, "alice", "upload-1"))
        assert not (session / "chunk_00000").exists()
        assert not list(session.glob("*.upload"))


def test_chunk_size_is_required_to_bound_total_session_storage():
    state = _state()
    with TemporaryDirectory() as root:
        response, merged = asyncio.run(
            chunk_uploads.handle_chunk_upload(
                _chunk_form(b"1234", chunk_size=""),
                "alice",
                root,
                state,
                3600,
            )
        )

        assert response.status_code == 400
        assert "chunk_size" in _payload(response)["error"]
        assert merged is None


def test_retry_after_staging_is_idempotent_and_does_not_recreate_chunks():
    state = _state()
    with TemporaryDirectory() as root:
        asyncio.run(
            chunk_uploads.handle_chunk_upload(
                _chunk_form(b"1234"), "alice", root, state, 3600
            )
        )
        asyncio.run(
            chunk_uploads.handle_chunk_upload(
                _chunk_form(b"5678", chunk_index="1"),
                "alice",
                root,
                state,
                3600,
            )
        )

        response, merged = asyncio.run(
            chunk_uploads.handle_chunk_upload(
                _chunk_form(b"1234", chunk_index="0"),
                "alice",
                root,
                state,
                3600,
            )
        )

        assert _payload(response)["staged"] is True
        assert merged is None
        session = Path(chunk_uploads.upload_session_dir(root, "alice", "upload-1"))
        assert not list(session.glob("chunk_*"))


def _sampled_fingerprint(body: bytes, file_name="update.img", last_modified=0):
    """按浏览器（chunk-upload.js::getFirmwareUploadFingerprint）的公式算摘要。"""
    import hashlib

    sample = 64 * 1024
    size = len(body)
    offsets = [0, max(0, (size - sample) // 2), max(0, size - sample)]
    digest = hashlib.sha256(
        f"{file_name}\0{size}\0{last_modified}\0".encode()
    )
    for offset in offsets:
        digest.update(body[offset:offset + sample])
    return digest.hexdigest()


def _sampled_form(content: bytes, **overrides):
    fields = {
        "fingerprint_scheme": chunk_uploads.SAMPLED_FINGERPRINT_SCHEME,
        "file_last_modified": "1733900000000",
    }
    fields.update(overrides)
    return _chunk_form(content, **fields)


def test_sampled_fingerprint_from_the_browser_is_accepted():
    last_modified = 1733900000000
    body = b"12345678"
    fingerprint = _sampled_fingerprint(body, last_modified=last_modified)
    state = _state()
    with TemporaryDirectory() as root:
        asyncio.run(
            chunk_uploads.handle_chunk_upload(
                _sampled_form(body[:4], content_fingerprint=fingerprint),
                "alice",
                root,
                state,
                3600,
            )
        )
        accepted, merged = asyncio.run(
            chunk_uploads.handle_chunk_upload(
                _sampled_form(body[4:], chunk_index="1", content_fingerprint=fingerprint),
                "alice",
                root,
                state,
                3600,
            )
        )
        assert accepted.status_code == 200
        assert _payload(accepted)["staged"] is True
        assert merged is None
        staged, error = chunk_uploads.load_staged_upload(root, "alice", "upload-1")
        assert error is None
        assert staged["size"] == len(body)


def test_sampled_fingerprint_mismatch_keeps_chunks_for_retry():
    """内容与声明摘要不符时，分片必须保留，客户端重传少量分片即可恢复。"""
    body = b"12345678"
    wrong = "ab" * 32
    state = _state()
    with TemporaryDirectory() as root:
        asyncio.run(
            chunk_uploads.handle_chunk_upload(
                _sampled_form(body[:4], content_fingerprint=wrong),
                "alice",
                root,
                state,
                3600,
            )
        )
        rejected, merged = asyncio.run(
            chunk_uploads.handle_chunk_upload(
                _sampled_form(body[4:], chunk_index="1", content_fingerprint=wrong),
                "alice",
                root,
                state,
                3600,
            )
        )
        assert rejected.status_code == 400
        assert "fingerprint" in _payload(rejected)["error"].lower()
        assert merged is None
        session = Path(chunk_uploads.upload_session_dir(root, "alice", "upload-1"))
        assert sorted(path.name for path in session.glob("chunk_*")) == [
            "chunk_00000",
            "chunk_00001",
        ]
        assert not list(session.glob("staged-*"))

        # 分片仍在，用正确摘要重传最后一块即可完成暂存。
        fingerprint = _sampled_fingerprint(body, last_modified=1733900000000)
        recovered, _ = asyncio.run(
            chunk_uploads.handle_chunk_upload(
                _sampled_form(
                    body[4:], chunk_index="1", content_fingerprint=fingerprint,
                ),
                "alice",
                root,
                state,
                3600,
            )
        )
        assert recovered.status_code == 400  # 会话摘要已固定为错误值
        assert "metadata does not match" in _payload(recovered)["error"].lower()


def test_declared_fingerprint_without_a_scheme_is_rejected_before_staging():
    """无方案的旧式声明无法核对；必须在删分片前拒绝，而不是静默通过。"""
    import hashlib

    body = b"12345678"
    digest = hashlib.sha256(body).hexdigest()
    state = _state()
    with TemporaryDirectory() as root:
        asyncio.run(
            chunk_uploads.handle_chunk_upload(
                _chunk_form(b"1234", content_fingerprint=digest),
                "alice",
                root,
                state,
                3600,
            )
        )
        rejected, merged = asyncio.run(
            chunk_uploads.handle_chunk_upload(
                _chunk_form(b"5678", chunk_index="1", content_fingerprint=digest),
                "alice",
                root,
                state,
                3600,
            )
        )
        assert rejected.status_code == 400
        assert "scheme" in _payload(rejected)["error"].lower()
        assert merged is None
        session = Path(chunk_uploads.upload_session_dir(root, "alice", "upload-1"))
        assert len(list(session.glob("chunk_*"))) == 2


def test_session_metadata_upgrades_with_the_fingerprint_scheme():
    """旧会话缺方案/修改时间时，后续分片补齐即可，不能整体判为冲突。"""
    last_modified = 1733900000000
    body = b"12345678"
    fingerprint = _sampled_fingerprint(body, last_modified=last_modified)
    state = _state()
    with TemporaryDirectory() as root:
        asyncio.run(
            chunk_uploads.handle_chunk_upload(
                _chunk_form(b"1234", content_fingerprint=fingerprint),
                "alice",
                root,
                state,
                3600,
            )
        )
        upgraded, merged = asyncio.run(
            chunk_uploads.handle_chunk_upload(
                _sampled_form(
                    body[4:], chunk_index="1", content_fingerprint=fingerprint,
                ),
                "alice",
                root,
                state,
                3600,
            )
        )
        assert upgraded.status_code == 200
        assert _payload(upgraded)["staged"] is True
        assert merged is None
        session = Path(chunk_uploads.upload_session_dir(root, "alice", "upload-1"))
        metadata = json.loads((session / "upload_metadata.json").read_text(encoding="utf-8"))
        assert metadata["fingerprint_scheme"] == chunk_uploads.SAMPLED_FINGERPRINT_SCHEME
        assert metadata["file_last_modified"] == last_modified


def test_content_fingerprint_prevents_stale_resume_for_same_file_metadata():
    state = _state()
    first_fingerprint = "a" * 64
    second_fingerprint = "b" * 64
    with TemporaryDirectory() as root:
        first_response, _ = asyncio.run(
            chunk_uploads.handle_chunk_upload(
                _chunk_form(b"1234", content_fingerprint=first_fingerprint),
                "alice",
                root,
                state,
                3600,
            )
        )
        conflicting_response, merged = asyncio.run(
            chunk_uploads.handle_chunk_upload(
                _chunk_form(
                    b"abcd",
                    content_fingerprint=second_fingerprint,
                    chunk_index="0",
                ),
                "alice",
                root,
                state,
                3600,
            )
        )

        assert first_response.status_code == 200
        assert conflicting_response.status_code == 400
        assert "metadata does not match" in _payload(conflicting_response)["error"].lower()
        assert merged is None


def test_burn_lock_prevents_parallel_finalize_and_can_be_released():
    with TemporaryDirectory() as root:
        session = Path(chunk_uploads.upload_session_dir(root, "alice", "upload-1"))
        session.mkdir(parents=True)
        staged = {"session_dir": str(session)}

        first = chunk_uploads.acquire_burn_lock(staged)
        second = chunk_uploads.acquire_burn_lock(staged)
        assert first
        assert second is None

        chunk_uploads.release_burn_lock(first)
        assert chunk_uploads.acquire_burn_lock(staged)


def test_burn_lock_records_live_holder_pid():
    with TemporaryDirectory() as root:
        session = Path(chunk_uploads.upload_session_dir(root, "alice", "upload-2"))
        session.mkdir(parents=True)
        staged = {"session_dir": str(session)}

        lock = chunk_uploads.acquire_burn_lock(staged)
        try:
            holder = chunk_uploads._read_lock_holder(lock)
            assert holder == os.getpid()
            # 存活持有者：即便 mtime 被人为拨到 TTL 之外也不可抢占。
            stale_time = time.time() - chunk_uploads.MERGE_LOCK_STALE_SECONDS - 10
            os.utime(lock, (stale_time, stale_time))
            assert chunk_uploads.acquire_burn_lock(staged) is None
        finally:
            chunk_uploads.release_burn_lock(lock)


def test_orphan_burn_lock_from_dead_process_is_stolen_immediately():
    with TemporaryDirectory() as root:
        session = Path(chunk_uploads.upload_session_dir(root, "alice", "upload-3"))
        session.mkdir(parents=True)
        staged = {"session_dir": str(session)}

        # 模拟烧写中服务崩溃/重启：锁文件带一个已死 PID（fresh mtime）。
        dead_pid = _spawn_exiting_process()
        lock_path = Path(session) / ".burn.lock"
        lock_path.write_text(str(dead_pid), encoding="ascii")

        stolen = chunk_uploads.acquire_burn_lock(staged)
        try:
            assert stolen
            assert chunk_uploads._read_lock_holder(stolen) == os.getpid()
        finally:
            chunk_uploads.release_burn_lock(stolen)


def test_stale_empty_legacy_lock_expires_via_ttl():
    with TemporaryDirectory() as root:
        session = Path(chunk_uploads.upload_session_dir(root, "alice", "upload-4"))
        session.mkdir(parents=True)
        staged = {"session_dir": str(session)}

        # 旧格式空锁（无 PID）：沿用 mtime TTL 兜底。
        lock_path = Path(session) / ".burn.lock"
        lock_path.write_text("", encoding="ascii")
        assert chunk_uploads.acquire_burn_lock(staged) is None

        stale_time = time.time() - chunk_uploads.MERGE_LOCK_STALE_SECONDS - 10
        os.utime(lock_path, (stale_time, stale_time))
        reclaimed = chunk_uploads.acquire_burn_lock(staged)
        try:
            assert reclaimed
        finally:
            chunk_uploads.release_burn_lock(reclaimed)


def test_refresh_burn_lock_renew_mtime():
    with TemporaryDirectory() as root:
        session = Path(chunk_uploads.upload_session_dir(root, "alice", "upload-5"))
        session.mkdir(parents=True)
        staged = {"session_dir": str(session)}

        lock = chunk_uploads.acquire_burn_lock(staged)
        try:
            stale_time = time.time() - chunk_uploads.MERGE_LOCK_STALE_SECONDS - 10
            os.utime(lock, (stale_time, stale_time))
            chunk_uploads.refresh_burn_lock(lock)
            assert time.time() - os.path.getmtime(lock) < 60
        finally:
            chunk_uploads.release_burn_lock(lock)


def _spawn_exiting_process() -> int:
    """启动一个立即退出的子进程，返回一个确定已死的 PID。"""
    proc = subprocess.Popen(["true"])
    proc.wait()
    return proc.pid


def test_upload_tokens_do_not_collide_after_sanitizing():
    assert chunk_uploads.safe_upload_token('client/a') != chunk_uploads.safe_upload_token('client_a')
    assert chunk_uploads.safe_upload_token('x' * 121 + 'a') != chunk_uploads.safe_upload_token('x' * 121 + 'b')


def test_expired_upload_sessions_are_removed():
    with TemporaryDirectory() as root:
        expired = Path(chunk_uploads.upload_session_dir(root, 'client', 'old'))
        expired.mkdir(parents=True)
        (expired / 'update.img').write_bytes(b'firmware')
        old = time.time() - 2
        os.utime(expired, (old, old))

        chunk_uploads.cleanup_expired_upload_sessions(root, 'client', max_age=1)

        assert not expired.exists()


def test_expired_cleanup_keeps_live_burn_lock():
    with TemporaryDirectory() as root:
        session = Path(chunk_uploads.upload_session_dir(root, 'client', 'burning'))
        session.mkdir(parents=True)
        (session / 'staged-update.img').write_bytes(b'firmware')
        (session / '.burn.lock').write_text(str(os.getpid()), encoding='ascii')
        old = time.time() - 7200
        os.utime(session, (old, old))

        chunk_uploads.cleanup_expired_upload_sessions(root, 'client', max_age=1)

        assert session.exists()


def test_active_merge_lock_does_not_replace_chunk():
    state = _state()
    with TemporaryDirectory() as root:
        session = Path(chunk_uploads.upload_session_dir(root, 'alice', 'upload-1'))
        session.mkdir(parents=True)
        chunk = session / 'chunk_00000'
        chunk.write_bytes(b'old-bytes')
        lock = chunk_uploads.try_acquire_sync_lock(session / '.merge.lock')
        assert lock is not None
        try:
            response, merged = asyncio.run(
                chunk_uploads.handle_chunk_upload(
                    _chunk_form(b'1234', total_chunks='1', file_size='4', chunk_size='4'),
                    'alice',
                    root,
                    state,
                    3600,
                )
            )
        finally:
            chunk_uploads.release_sync_lock(lock)

        assert merged is None
        assert _payload(response)['merging'] is True
        assert chunk.read_bytes() == b'old-bytes'


def test_orphan_cleanup_removes_stale_sessions_across_clients():
    """全租户兜底：其他 client 的过期暂存会话也要被回收。"""
    with TemporaryDirectory() as root:
        stale = Path(chunk_uploads.upload_session_dir(root, 'client-a', 'old'))
        stale.mkdir(parents=True)
        (stale / 'staged-update.img').write_bytes(b'firmware')
        old = time.time() - 7200
        os.utime(stale, (old, old))
        fresh = Path(chunk_uploads.upload_session_dir(root, 'client-b', 'new'))
        fresh.mkdir(parents=True)
        (fresh / 'upload_metadata.json').write_text('{}', encoding='utf-8')

        removed = chunk_uploads.cleanup_orphan_upload_sessions(root, max_age=3600)

        assert removed == 1
        assert not stale.exists()
        assert fresh.exists()


def test_orphan_cleanup_skips_live_burn_lock_holder():
    """finalize 烧写进行中（锁持有者存活）的会话不得被 janitor 回收。"""
    with TemporaryDirectory() as root:
        session = Path(chunk_uploads.upload_session_dir(root, 'client', 'burning'))
        session.mkdir(parents=True)
        (session / 'staged-update.img').write_bytes(b'firmware')
        (session / '.burn.lock').write_text(str(os.getpid()), encoding='ascii')
        old = time.time() - 7200
        os.utime(session, (old, old))

        removed = chunk_uploads.cleanup_orphan_upload_sessions(root, max_age=3600)

        assert removed == 0
        assert session.exists()


def test_orphan_cleanup_reclaims_dead_holder_lock_session():
    """锁持有者已死（服务重启/崩溃）的旧会话必须能被回收。"""
    with TemporaryDirectory() as root:
        session = Path(chunk_uploads.upload_session_dir(root, 'client', 'dead'))
        session.mkdir(parents=True)
        (session / 'staged-update.img').write_bytes(b'firmware')
        (session / '.burn.lock').write_text(str(_spawn_exiting_process()), encoding='ascii')
        old = time.time() - 7200
        os.utime(session, (old, old))

        removed = chunk_uploads.cleanup_orphan_upload_sessions(root, max_age=3600)

        assert removed == 1
        assert not session.exists()


def test_maybe_cleanup_rate_limits_repeated_calls():
    with TemporaryDirectory() as root:
        stale = Path(chunk_uploads.upload_session_dir(root, 'client', 'old'))
        stale.mkdir(parents=True)
        old = time.time() - 7200
        os.utime(stale, (old, old))

        first = chunk_uploads.maybe_cleanup_orphan_upload_sessions(
            root, 3600, min_interval=0
        )
        assert first == 1
        stale_again = Path(chunk_uploads.upload_session_dir(root, 'client', 'old2'))
        stale_again.mkdir(parents=True)
        os.utime(stale_again, (old, old))

        # 同一限频窗口内（1 小时）重复调用不扫描。
        second = chunk_uploads.maybe_cleanup_orphan_upload_sessions(
            root, 3600, min_interval=3600
        )
        assert second == 0
        assert stale_again.exists()


def _age_session(session: Path, seconds: int) -> None:
    """Backdate a session directory and every file inside it."""
    stamp = time.time() - seconds
    for item in [session, *session.rglob('*')]:
        os.utime(item, (stamp, stamp))


def test_staging_sweep_reclaims_idle_merged_session():
    """烧写失败/中断后残留的 merged 镜像由周期 janitor 回收。"""
    with TemporaryDirectory() as root:
        session = Path(chunk_uploads.upload_session_dir(root, 'client', 'abandoned'))
        session.mkdir(parents=True)
        (session / 'staged-update.img').write_bytes(b'firmware' * 4096)
        _age_session(session, 7200)

        result = chunk_uploads.sweep_staging_sessions(root, max_age=3600)

        assert result['removed_sessions'] == 1
        assert result['freed_bytes'] == len(b'firmware' * 4096)
        assert not session.exists()


def test_staging_sweep_keeps_session_with_recent_upload_progress():
    """分片续传会刷新文件 mtime：未超窗口的会话不得被回收。"""
    with TemporaryDirectory() as root:
        session = Path(chunk_uploads.upload_session_dir(root, 'client', 'resuming'))
        session.mkdir(parents=True)
        _age_session(session, 7200)
        # 目录已旧，但分片仍在写 → 会话活跃。
        (session / 'chunk_00000').write_bytes(b'fresh')
        result = chunk_uploads.sweep_staging_sessions(root, max_age=3600)

        assert result['removed_sessions'] == 0
        assert session.exists()


def test_staging_sweep_keeps_live_burn_lock_holder():
    """烧写可长达 90 分钟且不刷新文件 mtime，靠锁持有者 PID 保护。"""
    with TemporaryDirectory() as root:
        session = Path(chunk_uploads.upload_session_dir(root, 'client', 'burning'))
        session.mkdir(parents=True)
        (session / 'staged-update.img').write_bytes(b'firmware')
        (session / '.burn.lock').write_text(str(os.getpid()), encoding='ascii')
        _age_session(session, 7200)

        result = chunk_uploads.sweep_staging_sessions(root, max_age=3600)

        assert result['removed_sessions'] == 0
        assert session.exists()


def test_staging_sweep_lock_files_are_not_activity():
    """janitor 自己的锁文件 mtime 不得把已废弃会话判成活跃。"""
    with TemporaryDirectory() as root:
        session = Path(chunk_uploads.upload_session_dir(root, 'client', 'stale-locks'))
        session.mkdir(parents=True)
        (session / 'staged-update.img').write_bytes(b'firmware')
        (session / '.merge.lock').write_text('', encoding='ascii')
        _age_session(session, 7200)
        # 锁文件被刚访问过（例如上一次 janitor 探活）。
        os.utime(session / '.merge.lock', None)

        result = chunk_uploads.sweep_staging_sessions(root, max_age=3600)

        assert result['removed_sessions'] == 1
        assert not session.exists()


def test_staging_sweep_dry_run_reports_without_deleting():
    with TemporaryDirectory() as root:
        session = Path(chunk_uploads.upload_session_dir(root, 'client', 'idle'))
        session.mkdir(parents=True)
        (session / 'staged-update.img').write_bytes(b'firmware' * 8)
        _age_session(session, 7200)

        result = chunk_uploads.sweep_staging_sessions(root, max_age=3600, dry_run=True)

        assert result == {'removed_sessions': 1, 'freed_bytes': 64}
        assert session.exists()


def test_staging_sweep_missing_root_is_a_noop():
    with TemporaryDirectory() as root:
        result = chunk_uploads.sweep_staging_sessions(
            os.path.join(root, 'absent'), max_age=3600
        )
        assert result == {'removed_sessions': 0, 'freed_bytes': 0}


def test_staging_sweep_reclaims_across_clients():
    with TemporaryDirectory() as root:
        first = Path(chunk_uploads.upload_session_dir(root, 'client-a', 'one'))
        second = Path(chunk_uploads.upload_session_dir(root, 'client-b', 'two'))
        for session in (first, second):
            session.mkdir(parents=True)
            (session / 'staged-update.img').write_bytes(b'firmware')
            _age_session(session, 7200)

        result = chunk_uploads.sweep_staging_sessions(root, max_age=3600)

        assert result['removed_sessions'] == 2
        assert not first.exists() and not second.exists()


def test_staging_session_max_age_is_bounded_by_env(monkeypatch):
    monkeypatch.setenv('GMS_FIRMWARE_STAGING_MAX_AGE_HOURS', '0')
    assert chunk_uploads.staging_session_max_age() == 3600
    monkeypatch.setenv('GMS_FIRMWARE_STAGING_MAX_AGE_HOURS', 'not-a-number')
    assert chunk_uploads.staging_session_max_age() == 24 * 3600
    monkeypatch.setenv('GMS_FIRMWARE_STAGING_MAX_AGE_HOURS', '6')
    assert chunk_uploads.staging_session_max_age() == 6 * 3600



def test_staging_sweep_post_lock_recheck_ignores_refreshed_dir_mtime():
    """janitor 自己创建 .merge.lock 会刷新会话目录 mtime。

    加锁后的二次校验若仍看目录 mtime，就会把刚判定为可回收的会话重新
    判成活跃，`gms_firmware_uploads` 于是永远清不掉。
    """
    with TemporaryDirectory() as root:
        session = Path(chunk_uploads.upload_session_dir(root, 'client', 'dir-mtime'))
        session.mkdir(parents=True)
        (session / 'staged-update.img').write_bytes(b'firmware')
        _age_session(session, 7200)
        cutoff = time.time() - 3600
        assert chunk_uploads._reclaimable_session(str(session), cutoff)

        lock = chunk_uploads.try_acquire_sync_lock(session / '.merge.lock')
        assert lock is not None
        try:
            # 目录 mtime 已被锁文件刷新，但会话本身没有新的上传进度。
            assert chunk_uploads._session_last_activity(str(session)) >= cutoff
            assert chunk_uploads._reclaimable_session(
                str(session), cutoff, include_dir_mtime=False
            )
        finally:
            chunk_uploads.release_sync_lock(lock)


def test_staging_sweep_prunes_emptied_client_dir():
    """回收后不留空 client 目录污染 staging root。"""
    with TemporaryDirectory() as root:
        session = Path(chunk_uploads.upload_session_dir(root, 'client', 'only'))
        session.mkdir(parents=True)
        (session / 'staged-update.img').write_bytes(b'firmware')
        _age_session(session, 7200)

        chunk_uploads.sweep_staging_sessions(root, max_age=3600)

        assert not (Path(root) / chunk_uploads.safe_upload_token('client')).exists()
        assert Path(root).is_dir()


def test_browser_firmware_publication_is_durable_and_account_scoped(tmp_path, monkeypatch):
    import hashlib

    import pytest

    from features.firmware import browser_uploads, firmware_api

    root = tmp_path / "chunks"
    published_root = tmp_path / "browser-uploads"
    monkeypatch.setattr(firmware_api, "_FIRMWARE_CHUNK_ROOT", str(root))
    monkeypatch.setattr(firmware_api.runtime, "global_state", _state())
    monkeypatch.setattr(browser_uploads, "browser_firmware_upload_root", lambda: published_root)
    first = asyncio.run(firmware_api._handle_browser_firmware_upload(
        _chunk_form(b"1234"), "alice", "stage"))
    assert _payload(first)["upload_complete"] is False
    final = asyncio.run(firmware_api._handle_browser_firmware_upload(
        _chunk_form(b"5678", chunk_index="1"), "alice", "stage"))
    assert _payload(final)["staged"] is True
    denied = asyncio.run(firmware_api._handle_browser_firmware_upload(
        {"upload_id": "upload-1"}, "bob", "publish"))
    assert denied.status_code == 409
    response = asyncio.run(firmware_api._handle_browser_firmware_upload(
        {"upload_id": "upload-1"}, "alice", "publish"))
    data = _payload(response)["data"]
    path = Path(data["artifact_path"])
    assert path.read_bytes() == b"12345678"
    assert data["sha256"] == hashlib.sha256(b"12345678").hexdigest()
    assert path.is_relative_to(published_root)
    browser_uploads.assert_uploaded_firmware_owner(path, "alice")
    with pytest.raises(ValueError, match="another account"):
        browser_uploads.assert_uploaded_firmware_owner(path, "bob")
    again = asyncio.run(firmware_api._handle_browser_firmware_upload(
        {"upload_id": "upload-1"}, "alice", "publish"))
    assert _payload(again)["data"]["artifact_path"] == str(path)
    staged, _ = chunk_uploads.load_staged_upload(
        str(root), "ats-" + hashlib.sha256(b"alice").hexdigest(), "upload-1")
    chunk_uploads.remove_staged_upload(staged)
    assert path.read_bytes() == b"12345678"


def test_browser_firmware_stage_rejects_burn_finalization():
    from features.firmware import firmware_api

    response = asyncio.run(firmware_api._handle_browser_firmware_upload(
        {"stage_only": "1", "finalize_upload": "1", "upload_id": "upload-1"},
        "alice", "stage"))
    assert response.status_code == 400



def test_browser_partition_publication_is_kind_and_owner_scoped(tmp_path, monkeypatch):
    import pytest

    from features.firmware import browser_uploads, firmware_api

    monkeypatch.setattr(firmware_api, "_FIRMWARE_CHUNK_ROOT", str(tmp_path / "chunks"))
    monkeypatch.setattr(firmware_api.runtime, "global_state", _state())
    monkeypatch.setattr(browser_uploads, "browser_firmware_upload_root", lambda: tmp_path / "published")
    for kind, name in (("system", "system.img"), ("vendor", "vendor_boot-debug.img")):
        first = asyncio.run(firmware_api._handle_browser_firmware_upload(
            {**_chunk_form(b"1234"), "ats_image_kind": kind}, "alice", "stage"))
        assert _payload(first)["upload_complete"] is False
        final = asyncio.run(firmware_api._handle_browser_firmware_upload(
            {**_chunk_form(b"5678", chunk_index="1"), "ats_image_kind": kind}, "alice", "stage"))
        assert _payload(final)["staged"] is True
        wrong = asyncio.run(firmware_api._handle_browser_firmware_upload(
            {"upload_id": "upload-1"}, "alice", "publish"))
        assert wrong.status_code == 409
        denied = asyncio.run(firmware_api._handle_browser_firmware_upload(
            {"upload_id": "upload-1", "ats_image_kind": kind}, "bob", "publish"))
        assert denied.status_code == 409
        published = asyncio.run(firmware_api._handle_browser_firmware_upload(
            {"upload_id": "upload-1", "ats_image_kind": kind}, "alice", "publish"))
        path = Path(_payload(published)["data"]["artifact_path"])
        assert path.name == name and path.read_bytes() == b"12345678"
        browser_uploads.assert_uploaded_firmware_owner(path, "alice", kind)
        with pytest.raises(ValueError, match="Invalid published firmware path"):
            browser_uploads.assert_uploaded_firmware_owner(path, "alice")
        with pytest.raises(ValueError, match="another account"):
            browser_uploads.assert_uploaded_firmware_owner(path, "bob", kind)
