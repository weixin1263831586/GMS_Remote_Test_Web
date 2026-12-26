"""Concurrency, cross-process locking, and owner-isolation tests for SDK/patch preflight index.

Besides the in-process thread waves, the multi-process tests start real
independent interpreters via ``multiprocessing.get_context("spawn")`` over one
shared ``data_root`` (SQLite WAL + fcntl lock files) and synchronise with a
filesystem barrier plus a loader-call counter file, so "only one real loader
run" is proven across processes, not threads.
"""

from __future__ import annotations

import json
import multiprocessing
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from features.sdk.preflight_index import (
    _lock_path,
    _open_index,
    cross_process_preflight_cached,
    get_preflight_index_metrics,
    invalidate_sdk_preflight_cache,
    invalidate_sdk_preflight_cache_if_stale,
    prune_expired_preflight_rows,
    prune_stale_preflight_lock_files,
    reset_preflight_index_metrics,
)
from features.sdk.source_provider_contract import ProviderConfig
from features.sdk.source_ssh_git import SSHGitProvider
from foundation.proc.command_result import CommandResult


def test_cross_process_singleflight_coalesces_1_10_50_concurrency(tmp_path, monkeypatch):
    from foundation.config import settings

    monkeypatch.setattr("foundation.config.settings", replace(settings, data_root=tmp_path))
    reset_preflight_index_metrics()

    calls = 0
    call_lock = threading.Lock()
    barrier = threading.Barrier(10)

    def _loader() -> dict:
        nonlocal calls
        with call_lock:
            calls += 1
        time.sleep(0.05)
        return {"projects": [{"project": "p", "repo_path": "r", "base_commit": "a" * 40}]}

    def _run_batch(concurrency: int) -> list[dict]:
        def _one(_idx: int) -> dict:
            val, _ = cross_process_preflight_cached(
                kind="sdk_project_identity",
                owner_id="owner-alice",
                namespace=("ssh_git", "sdk-1", "host-a"),
                key_parts={"workspace": "/src/aosp", "requests": {"p": "https://g/p"}},
                ttl_seconds=60.0,
                loader=_loader,
                workspace="/src/aosp",
                source_id="sdk-1",
            )
            return val

        with ThreadPoolExecutor(max_workers=min(concurrency, 16)) as pool:
            return list(pool.map(_one, range(concurrency)))

    # 1 caller -> miss
    single = _run_batch(1)
    assert len(single) == 1
    assert calls == 1

    # Fresh key, 10 concurrent callers -> 1 miss + 9 coalesced/hit, still +1 SSH call!
    calls = 0
    def _one_10(_idx: int) -> dict:
        barrier.wait(timeout=5)
        val, _ = cross_process_preflight_cached(
            kind="sdk_project_identity",
            owner_id="owner-alice",
            namespace=("ssh_git", "sdk-1", "host-a"),
            key_parts={"workspace": "/src/aosp-10", "requests": {"p": "https://g/p"}},
            ttl_seconds=60.0,
            loader=_loader,
            workspace="/src/aosp-10",
            source_id="sdk-1",
        )
        return val

    with ThreadPoolExecutor(max_workers=10) as pool:
        res_10 = list(pool.map(_one_10, range(10)))
    assert len(res_10) == 10
    assert calls == 1

    # Fresh key, 50 concurrent callers -> only 1 SSH call across the wave!
    calls = 0
    def _one_50(_idx: int) -> dict:
        val, _ = cross_process_preflight_cached(
            kind="sdk_project_identity",
            owner_id="owner-alice",
            namespace=("ssh_git", "sdk-1", "host-a"),
            key_parts={"workspace": "/src/aosp-50", "requests": {"p": "https://g/p"}},
            ttl_seconds=60.0,
            loader=_loader,
            workspace="/src/aosp-50",
            source_id="sdk-1",
        )
        return val

    with ThreadPoolExecutor(max_workers=16) as pool:
        res_50 = list(pool.map(_one_50, range(50)))
    assert len(res_50) == 50
    assert calls == 1

    metrics = get_preflight_index_metrics()
    assert metrics["ssh_calls"] == 3
    assert metrics["hits"] + metrics["coalesced"] >= 58


def test_preflight_index_enforces_owner_and_namespace_isolation_and_invalidate(tmp_path, monkeypatch):
    from foundation.config import settings

    monkeypatch.setattr("foundation.config.settings", replace(settings, data_root=tmp_path))
    reset_preflight_index_metrics()

    calls: list[str] = []

    def _probe(owner: str, ns: tuple, *, refresh: bool = False):
        return cross_process_preflight_cached(
            kind="sdk_project_identity",
            owner_id=owner,
            namespace=ns,
            key_parts={"workspace": "/src/aosp"},
            ttl_seconds=120.0,
            loader=lambda: calls.append(f"{owner}:{ns}") or {"owner": owner, "ns": list(ns)},
            workspace="/src/aosp",
            source_id="sdk-1",
            refresh=refresh,
        )[0]

    assert _probe("alice", ("host-a",))["owner"] == "alice"
    assert _probe("bob", ("host-a",))["owner"] == "bob"
    assert _probe("alice", ("host-b",))["ns"] == ["host-b"]
    # Cached hit for alice on host-a
    assert _probe("alice", ("host-a",))["owner"] == "alice"
    assert len(calls) == 3

    # Refresh bypasses cache, invalidation evicts alice entries cleanly
    _probe("alice", ("host-a",), refresh=True)
    assert len(calls) == 4
    removed = invalidate_sdk_preflight_cache(owner_id="alice", workspace="/src/aosp")
    assert removed >= 1
    _probe("alice", ("host-a",))
    assert len(calls) == 5


def test_ssh_provider_read_project_identity_reuses_cache_per_owner(tmp_path, monkeypatch):
    from foundation.config import settings

    monkeypatch.setattr("foundation.config.settings", replace(settings, data_root=tmp_path))
    cfg = ProviderConfig(
        source_id="sdk-ssh",
        provider="ssh_git",
        repo_root="/src/aosp",
        ssh_host="10.0.0.10",
        ssh_port=22,
        ssh_username="builder",
    )
    provider = SSHGitProvider(cfg, b"secret-key-for-test-only")
    remote_calls = 0

    def _fake_remote(_cmd: str, _timeout: int) -> CommandResult:
        nonlocal remote_calls
        remote_calls += 1
        payload = {
            "schema_version": 1,
            "workspace_mode": "single_repo",
            "manifest_commit": "a" * 40,
            "effective_manifest_digest": "a" * 40,
            "resolved_manifest_digest": "a" * 40,
            "projects": [{
                "project": "p/a",
                "repo_path": "p/a",
                "base_commit": "b" * 40,
                "remote_verified": True,
                "remote_sha256": "c" * 64,
            }],
        }
        import json as _json

        return CommandResult(code=0, stdout=_json.dumps(payload), stderr="", remote_exit_confirmed=True)

    monkeypatch.setattr(provider, "_run_remote", _fake_remote)
    first = provider.read_project_identity("/src/aosp", {"p/a": "https://g/p/a"}, owner_id="alice")
    second = provider.read_project_identity("/src/aosp", {"p/a": "https://g/p/a"}, owner_id="alice")
    other = provider.read_project_identity("/src/aosp", {"p/a": "https://g/p/a"}, owner_id="bob")
    assert first == second == other
    assert remote_calls == 2  # Once for alice, once for bob; alice's 2nd call hits cache.


# --------------------------------------------------------------------------
# Real multi-process tests: independent spawn interpreters over one shared
# data_root (SQLite WAL + fcntl lock files), synchronised via filesystem
# barrier files and a loader-call counter file.
# --------------------------------------------------------------------------

_SPAWN = multiprocessing.get_context("spawn")


def _patch_settings(tmp_path, monkeypatch) -> None:
    """Point this test process and every spawned child at the same data root.

    Children cannot inherit monkeypatched objects, so the data root travels
    through ``GMS_DATA_ROOT`` which ``RuntimeSettings`` reads at import time.
    """
    from foundation.config import settings

    monkeypatch.setattr("foundation.config.settings", replace(settings, data_root=tmp_path))
    monkeypatch.setenv("GMS_DATA_ROOT", str(tmp_path))


def _poll_db_rows(tmp_path) -> list[dict]:
    with _open_index() as conn:
        rows = conn.execute(
            "SELECT cache_key, owner_id, payload_json FROM preflight_index"
        ).fetchall()
    return [
        {"cache_key": row[0], "owner_id": row[1], "payload": json.loads(row[2])}
        for row in rows
    ]


def _barrier_ready_and_wait(directory: str, count: int, timeout: float = 90.0) -> None:
    ready = os.path.join(directory, f"{os.getpid()}.ready")
    with open(ready, "w", encoding="utf-8") as handle:
        handle.write("1")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        present = [name for name in os.listdir(directory) if name.endswith(".ready")]
        if len(present) >= count:
            return
        time.sleep(0.02)
    raise RuntimeError(f"child barrier timeout: {len(present)}/{count}")


def _run_child_mode(mode: str, payload: dict):
    """Child-side dispatch; runs in a fresh spawn interpreter over shared files."""
    from features.sdk.preflight_index import cross_process_preflight_cached, get_preflight_index_metrics

    if mode == "singleflight":
        if payload.get("barrier_dir"):
            _barrier_ready_and_wait(payload["barrier_dir"], int(payload["children"]))

        def _loader() -> dict:
            with open(payload["calls_file"], "a", encoding="utf-8") as handle:
                handle.write("1\n")
            time.sleep(float(payload.get("loader_sleep", 0.4)))
            return {"projects": [{"project": "p", "repo_path": "r", "base_commit": "a" * 40}]}

        value, meta = cross_process_preflight_cached(
            kind="sdk_project_identity",
            owner_id=payload["owner_id"],
            namespace=payload["namespace"],
            key_parts=payload["key_parts"],
            ttl_seconds=payload["ttl_seconds"],
            loader=_loader,
            workspace=payload.get("workspace", ""),
            source_id=payload.get("source_id", ""),
        )
        try:
            with open(payload["calls_file"], encoding="utf-8") as handle:
                loader_seen = sum(1 for line in handle if line.strip())
        except OSError:
            loader_seen = 0
        return {
            "value": value,
            "cache_status": meta["cache_status"],
            "metrics": get_preflight_index_metrics(),
            "loader_seen": loader_seen,
        }
    if mode == "crash_winner":
        from foundation.proc.sync import hold_sync_lock

        with hold_sync_lock(_lock_path(payload["cache_key"])):
            with open(payload["held_marker"], "w", encoding="utf-8") as handle:
                handle.write("held")
            time.sleep(float(payload.get("hold_seconds", 0.8)))
        return {"held": True}
    if mode == "provider":
        cfg = ProviderConfig(
            source_id=payload["source_id"],
            provider="ssh_git",
            repo_root=payload["repo_root"],
            ssh_host=payload["ssh_host"],
            ssh_port=22,
            ssh_username=payload["ssh_username"],
        )
        provider = SSHGitProvider(cfg, b"secret-key-for-test-only")
        remote_calls = 0

        def _fake_remote(_cmd: str, _timeout: int) -> CommandResult:
            nonlocal remote_calls
            remote_calls += 1
            payload_json = {
                "schema_version": 1,
                "workspace_mode": "single_repo",
                "manifest_commit": payload["manifest_digest"],
                "effective_manifest_digest": payload["manifest_digest"],
                "resolved_manifest_digest": payload["manifest_digest"],
                "projects": [{
                    "project": "p/a",
                    "repo_path": "p/a",
                    "base_commit": payload["head_commit"],
                    "remote_verified": True,
                    "remote_sha256": "c" * 64,
                }],
            }
            return CommandResult(code=0, stdout=json.dumps(payload_json), stderr="", remote_exit_confirmed=True)

        provider._run_remote = _fake_remote
        requests = {"p/a": payload["remote"]}
        first = provider.read_project_identity(payload["repo_root"], requests, owner_id=payload["owner_id"])
        second = provider.read_project_identity(payload["repo_root"], requests, owner_id=payload["owner_id"])
        return {"first": first, "second": second, "remote_calls": remote_calls}
    if mode == "identity_call":
        def _loader() -> dict:
            with open(payload["calls_file"], "a", encoding="utf-8") as handle:
                handle.write("1\n")
            return {"ready": payload["ready"], "digest": payload["digest"]}

        value, meta = cross_process_preflight_cached(
            kind="build_patch_compatibility",
            owner_id=payload["owner_id"],
            namespace=payload["namespace"],
            key_parts=payload["key_parts"],
            ttl_seconds=payload["ttl_seconds"],
            loader=_loader,
            workspace=payload.get("workspace", ""),
            source_id=payload.get("source_id", ""),
        )
        return {
            "value": value,
            "cache_status": meta["cache_status"],
            "cache_key": meta["cache_key"],
            "metrics": get_preflight_index_metrics(),
        }
    if mode == "password_call":
        from features.build.gerrit_preflight import cached_patch_compatibility

        def _runner() -> dict:
            with open(payload["calls_file"], "a", encoding="utf-8") as handle:
                handle.write("1\n")
            return {"status": "compatible", "projects": []}

        result = cached_patch_compatibility(
            server={
                "host": "build.example", "port": 22, "username": "builder",
                "gerrit_fetch_base": "https://gerrit.example.com",
            },
            server_id="srv-iso",
            workspace=payload["workspace"],
            sdk_source_id=payload["source_id"],
            patches=[{
                "change_id": "1", "patchset": "1",
                "project": "p/a", "branch": "main", "commit": "a" * 40,
            }],
            identity={"workspace_mode": "single_repo", "projects": []},
            owner_id=payload["owner_id"],
            refresh=False,
            has_runtime_password=bool(payload["has_runtime_password"]),
            cancel_check=None,
            runner=_runner,
        )
        with open(payload["calls_file"], encoding="utf-8") as handle:
            runner_seen = sum(1 for line in handle if line.strip())
        return {"result": result, "runner_seen": runner_seen, "metrics": get_preflight_index_metrics()}
    if mode == "expires_probe":
        def _loader() -> dict:
            return {"ready": True}

        value, meta = cross_process_preflight_cached(
            kind="build_patch_compatibility",
            owner_id=payload["owner_id"],
            namespace=payload["namespace"],
            key_parts=payload["key_parts"],
            ttl_seconds=payload["ttl_seconds"],
            loader=_loader,
            workspace=payload.get("workspace", ""),
            source_id=payload.get("source_id", ""),
        )
        with _open_index() as conn:
            row = conn.execute(
                "SELECT expires_at FROM preflight_index WHERE cache_key = ?",
                (meta["cache_key"],),
            ).fetchone()
        return {"expires_at": row[0] if row else None, "value": value}
    raise RuntimeError(f"unknown child mode {mode}")


def _child_entry(mode: str, payload_json: str, result_queue) -> None:
    try:
        result_queue.put(_run_child_mode(mode, json.loads(payload_json)))
    except BaseException as exc:  # surface child failures to the parent
        result_queue.put({"__child_error__": f"{type(exc).__name__}: {exc}"})


def _spawn_child(mode: str, payload: dict, *, timeout: float = 240.0):
    """Run one real spawn interpreter and return (result, exitcode)."""
    queue = _SPAWN.Queue()
    proc = _SPAWN.Process(target=_child_entry, args=(mode, json.dumps(payload), queue))
    proc.start()
    result = None
    try:
        result = queue.get(timeout=timeout)
    except Exception:
        result = None
    proc.join(timeout=60)
    return result, proc.exitcode


def _spawn_wave(mode: str, payload: dict, concurrency: int, tmp_path):
    """Launch ``concurrency`` real processes that start together via a file barrier."""
    if concurrency == 1:
        result, exitcode = _spawn_child(mode, payload)
        assert exitcode == 0 and result is not None
        return [result]
    barrier_dir = tmp_path / f"barrier-{payload['key_parts']['wave']}"
    barrier_dir.mkdir(exist_ok=True)
    wave_payload = {**payload, "barrier_dir": str(barrier_dir), "children": concurrency}
    procs = []
    queues = []
    for _ in range(concurrency):
        queue = _SPAWN.Queue()
        proc = _SPAWN.Process(
            target=_child_entry, args=(mode, json.dumps(wave_payload), queue),
        )
        proc.start()
        procs.append(proc)
        queues.append(queue)
    results = []
    for proc, queue in zip(procs, queues):
        try:
            result = queue.get(timeout=240)
        except Exception:
            result = None
        proc.join(timeout=60)
        assert proc.exitcode == 0, f"child exited with {proc.exitcode}"
        assert result is not None and "__child_error__" not in result, result
        results.append(result)
    assert len(results) == concurrency
    return results


def test_real_multiprocess_1_10_50_singleflight_runs_loader_once(tmp_path, monkeypatch):
    _patch_settings(tmp_path, monkeypatch)
    reset_preflight_index_metrics()
    base = {
        "owner_id": "owner-mp-alice",
        "namespace": ["ssh_git", "sdk-mp", "host-mp"],
        "ttl_seconds": 120.0,
        "workspace": "/src/mp",
        "source_id": "sdk-mp",
    }

    def _run_wave(concurrency: int):
        calls_file = tmp_path / f"loader-calls-{concurrency}.txt"
        calls_file.write_text("", encoding="utf-8")
        payload = {
            **base,
            "key_parts": {"workspace": "/src/mp", "wave": concurrency},
            "calls_file": str(calls_file),
            "loader_sleep": 0.4,
        }
        results = _spawn_wave("singleflight", payload, concurrency, tmp_path)
        statuses = [item["cache_status"] for item in results]
        assert all(item["value"]["projects"] for item in results)
        # File-counted loader invocations across ALL processes: exactly one.
        assert len(calls_file.read_text(encoding="utf-8").split()) == 1
        assert statuses.count("miss") == 1
        assert all(item["loader_seen"] <= 1 for item in results)
        return statuses

    assert _run_wave(1) == ["miss"]
    statuses_10 = _run_wave(10)
    assert statuses_10.count("miss") == 1
    assert statuses_10.count("coalesced") + statuses_10.count("hit") == 9
    statuses_50 = _run_wave(50)
    assert statuses_50.count("miss") == 1
    assert statuses_50.count("coalesced") + statuses_50.count("hit") == 49


def _canonical_key(kind: str, owner_id: str, namespace: list, key_parts: dict) -> str:
    from features.sdk.preflight_index import _canonical_digest

    return _canonical_digest({
        "kind": kind,
        "owner_id": owner_id,
        "namespace": _canonical_digest(namespace),
        "key": key_parts,
        "parser_version": "v1",
    })


def test_real_multiprocess_winner_crash_releases_lock_and_rolls_back(tmp_path, monkeypatch):
    _patch_settings(tmp_path, monkeypatch)
    reset_preflight_index_metrics()
    key_parts = {"workspace": "/src/crash", "wave": "crash"}
    digest_namespace = ["ssh_git", "sdk-crash", "host-crash"]
    cache_key = _canonical_key("sdk_project_identity", "owner-mp-alice", digest_namespace, key_parts)
    assert _lock_path(cache_key) == _lock_path(cache_key)  # stable per-key lock path
    held_marker = tmp_path / "winner-held.marker"

    # A winner child holds the cross-process lock and dies without committing.
    crash_payload = {
        "cache_key": cache_key,
        "held_marker": str(held_marker),
        "hold_seconds": 0.8,
    }
    crash_result, crash_exit = _spawn_child("crash_winner", crash_payload)
    assert held_marker.exists() and crash_result is not None
    loader_calls = 0

    def _raising_loader() -> dict:
        nonlocal loader_calls
        loader_calls += 1
        raise RuntimeError("winner crashed mid-SSH")

    started = time.monotonic()
    with pytest.raises(RuntimeError, match="winner crashed"):
        cross_process_preflight_cached(
            kind="sdk_project_identity",
            owner_id="owner-mp-alice",
            namespace=digest_namespace,
            key_parts=key_parts,
            ttl_seconds=120.0,
            loader=_raising_loader,
            workspace="/src/crash",
            source_id="sdk-crash",
        )
    assert loader_calls == 1
    # The fcntl lock was released by the dead child, so the wait was short.
    assert time.monotonic() - started < 20
    assert crash_exit == 0  # orderly spawn exit; the lock vanished with the process
    assert len(_poll_db_rows(tmp_path)) == 0  # failed loader wrote nothing

    # A follower process takes over cleanly: fresh loader, no poisoned row.
    calls_file = tmp_path / "loader-calls-recovery.txt"
    calls_file.write_text("", encoding="utf-8")
    follow_payload = {
        "owner_id": "owner-mp-alice",
        "namespace": digest_namespace,
        "key_parts": key_parts,
        "ttl_seconds": 120.0,
        "workspace": "/src/crash",
        "source_id": "sdk-crash",
        "calls_file": str(calls_file),
        "loader_sleep": 0,
    }
    result, exitcode = _spawn_child("singleflight", follow_payload)
    assert exitcode == 0 and result["cache_status"] == "miss"
    assert len(calls_file.read_text(encoding="utf-8").split()) == 1
    rows = _poll_db_rows(tmp_path)
    assert len(rows) == 1 and rows[0]["payload"]["projects"]

    # An exception-raising winner (no crash) must also roll back its transaction.
    def _exploding_loader() -> dict:
        raise ValueError("winner exploded")

    with pytest.raises(ValueError, match="winner exploded"):
        cross_process_preflight_cached(
            kind="sdk_project_identity",
            owner_id="owner-mp-alice",
            namespace=digest_namespace,
            key_parts={"workspace": "/src/crash", "wave": "explode"},
            ttl_seconds=120.0,
            loader=_exploding_loader,
            workspace="/src/crash",
            source_id="sdk-crash",
        )
    assert len(_poll_db_rows(tmp_path)) == 1  # still only the healthy row
    assert get_preflight_index_metrics()["ssh_calls"] == 2  # both failed parent attempts


def test_real_multiprocess_manifest_head_remote_patchset_changes_recompute(tmp_path, monkeypatch):
    _patch_settings(tmp_path, monkeypatch)
    reset_preflight_index_metrics()
    owner = "owner-mp-keys"
    base_key_parts = {"workspace": "/src/keys"}
    manifest_v1 = ["ssh_git", "sdk-keys", "host-keys", "manifest-v1"]
    manifest_v2 = ["ssh_git", "sdk-keys", "host-keys", "manifest-v2"]

    def _call(digest: str, namespace: list, workspace: str = "/src/keys", ttl: float = 120.0):
        calls_file = tmp_path / "loader-calls-keys.txt"
        payload = {
            "owner_id": owner,
            "namespace": namespace,
            # key_parts is the key contract; workspace changes ride inside it
            # exactly like production callers (cached_patch_compatibility).
            "key_parts": {**base_key_parts, "change_digest": digest, "workspace": workspace},
            "ttl_seconds": ttl,
            "workspace": workspace,
            "source_id": "sdk-keys",
            "digest": digest,
            "ready": int(digest, 16) % 100 + 1,
            "calls_file": str(calls_file),
        }
        result, exitcode = _spawn_child("identity_call", payload)
        assert exitcode == 0, result
        assert result is not None and "__child_error__" not in result, result
        return result

    calls_file = tmp_path / "loader-calls-keys.txt"
    calls_file.write_text("", encoding="utf-8")
    first = _call("d1", manifest_v1)
    assert first["cache_status"] == "miss"
    second = _call("d1", manifest_v1)
    assert second["cache_status"] == "hit"
    # The hitting child never ran a loader; its own counters prove it.
    assert second["metrics"]["hits"] >= 1 and second["metrics"]["ssh_calls"] == 0
    assert len(calls_file.read_text(encoding="utf-8").split()) == 1

    # Patchset change -> new change digest -> recompute.
    patchset_changed = _call("d2", manifest_v1)
    assert patchset_changed["cache_status"] == "miss"
    # Workspace change -> new key -> recompute.
    workspace_changed = _call("d2", manifest_v1, workspace="/src/keys-other")
    assert workspace_changed["cache_status"] == "miss"
    # Manifest / HEAD change -> new namespace digest -> recompute.
    manifest_changed = _call("d2", manifest_v2)
    assert manifest_changed["cache_status"] == "miss"

    # Scoped invalidation (Manifest refresh path) recomputes the old key too.
    removed = invalidate_sdk_preflight_cache(
        owner_id=owner, source_id="sdk-keys", workspace="/src/keys",
    )
    assert removed >= 2
    assert _call("d1", manifest_v1)["cache_status"] == "miss"

    # Stale-row helper: an expired row is evicted, a fresh row is kept.
    stale = _call("d3", manifest_v1, ttl=1.0)
    assert stale["cache_status"] == "miss"
    time.sleep(1.2)
    fresh_key = _call("d4", manifest_v1)
    assert fresh_key["cache_status"] == "miss"
    assert _call("d4", manifest_v1)["cache_status"] == "hit"

    def _key_parts(digest: str) -> dict:
        return {**base_key_parts, "change_digest": digest, "workspace": "/src/keys"}

    assert invalidate_sdk_preflight_cache_if_stale(
        kind="build_patch_compatibility",
        owner_id=owner,
        namespace=manifest_v1,
        key_parts=_key_parts("d3"),
        workspace="/src/keys",
        source_id="sdk-keys",
    ) is True
    assert invalidate_sdk_preflight_cache_if_stale(
        kind="build_patch_compatibility",
        owner_id=owner,
        namespace=manifest_v1,
        key_parts=_key_parts("d4"),
        workspace="/src/keys",
        source_id="sdk-keys",
    ) is False
    assert _call("d3", manifest_v1)["cache_status"] == "miss"

    # The bounded maintenance helpers behave deterministically on the shared
    # store: a directly inserted expired row is pruned, fresh rows survive.
    from foundation.storage.database import open_write_sqlite, sqlite_transaction

    expired_at = "2000-01-01T00:00:00+00:00"
    conn = open_write_sqlite(tmp_path / "sdk" / "preflight_index.sqlite3", timeout=30.0)
    try:
        with sqlite_transaction(conn):
            conn.execute(
                "INSERT INTO preflight_index (cache_key, kind, owner_id, namespace_digest, workspace,"
                " source_id, payload_json, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("expired-row-key", "build_patch_compatibility", owner, "ns", "/src/keys",
                 "sdk-keys", "{}", expired_at, expired_at),
            )
    finally:
        conn.close()
    assert prune_expired_preflight_rows(limit=4) >= 1
    with _open_index() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM preflight_index WHERE cache_key = 'expired-row-key'",
        ).fetchone()[0] == 0
    stale_lock = tmp_path / "sdk" / "locks" / "stale.lock"
    stale_lock.parent.mkdir(parents=True, exist_ok=True)
    stale_lock.write_text("", encoding="utf-8")
    stale_old = time.time() - 7200
    os.utime(stale_lock, (stale_old, stale_old))
    assert prune_stale_preflight_lock_files(min_age_seconds=3600.0) >= 1
    assert not stale_lock.exists()


def test_real_multiprocess_owner_isolation_and_runtime_password(tmp_path, monkeypatch):
    _patch_settings(tmp_path, monkeypatch)
    reset_preflight_index_metrics()
    base = {
        "namespace": ["ssh_git", "sdk-iso", "host-iso"],
        "ttl_seconds": 120.0,
        "key_parts": {"workspace": "/src/iso"},
        "workspace": "/src/iso",
        "source_id": "sdk-iso",
    }

    def _call(owner: str, ready: int = 7, *, runtime_password: bool = False):
        serial = getattr(_call, "serial", 0) + 1
        _call.serial = serial
        calls_file = tmp_path / f"loader-calls-{owner.replace(':', '_')}-{int(runtime_password)}-{serial}.txt"
        calls_file.write_text("", encoding="utf-8")
        payload = {
            **base,
            "owner_id": owner,
            "ready": ready,
            "digest": "shared-digest",
            "calls_file": str(calls_file),
            "has_runtime_password": runtime_password,
        }
        result, exitcode = _spawn_child("identity_call", payload)
        assert exitcode == 0 and result is not None and "__child_error__" not in result, result
        return result, calls_file

    alice_first, _ = _call("owner:alice")
    assert alice_first["cache_status"] == "miss"
    bob_first, _ = _call("owner:bob")
    assert bob_first["cache_status"] == "miss"  # owner scope keeps caches apart
    assert bob_first["value"]["ready"] == alice_first["value"]["ready"] == 7
    alice_second, _ = _call("owner:alice")
    assert alice_second["cache_status"] == "hit"
    assert alice_second["metrics"]["hits"] >= 1 and alice_second["metrics"]["ssh_calls"] == 0
    bob_second, _ = _call("owner:bob")
    assert bob_second["cache_status"] == "hit"
    assert bob_second["metrics"]["hits"] >= 1 and bob_second["metrics"]["ssh_calls"] == 0

    # Runtime-password results never enter the shared cache and never hit it:
    # the production wrapper (cached_patch_compatibility) bypasses the shared
    # store entirely when has_runtime_password=True, while the same wrapper
    # with False reuses the row across real processes.
    def _password_call(owner: str, *, has_runtime_password: bool):
        serial = getattr(_password_call, "serial", 0) + 1
        _password_call.serial = serial
        calls_file = tmp_path / (
            f"loader-calls-pw-{owner.replace(':', '_')}-{int(has_runtime_password)}"
            f"-{serial}.txt"
        )
        calls_file.write_text("", encoding="utf-8")
        payload = {
            "owner_id": owner,
            "workspace": "/src/iso",
            "source_id": "sdk-iso",
            "has_runtime_password": has_runtime_password,
            "calls_file": str(calls_file),
        }
        result, exitcode = _spawn_child("password_call", payload)
        assert exitcode == 0 and result is not None and "__child_error__" not in result, result
        return result, calls_file

    pw_first, pw_file_1 = _password_call("owner:alice", has_runtime_password=True)
    assert pw_first["runner_seen"] == 1
    pw_second, pw_file_2 = _password_call("owner:alice", has_runtime_password=True)
    assert pw_second["runner_seen"] == 1  # password variant never coalesces or caches
    assert pw_file_1.read_text(encoding="utf-8").split() == ["1"]
    assert pw_file_2.read_text(encoding="utf-8").split() == ["1"]
    # The password path bypasses the shared index entirely (runner invoked
    # directly), so its process-local index counters stay untouched.
    assert pw_second["metrics"] == {"hits": 0, "misses": 0, "coalesced": 0, "evictions": 0, "ssh_calls": 0, "latency_ms_total": 0}

    plain_first, plain_file_1 = _password_call("owner:carol", has_runtime_password=False)
    assert plain_first["runner_seen"] == 1
    plain_second, plain_file_2 = _password_call("owner:carol", has_runtime_password=False)
    # Cross-process cache hit: the second process never re-ran the runner.
    assert plain_second["runner_seen"] == 0
    assert plain_second["metrics"]["hits"] >= 1 and plain_second["metrics"]["ssh_calls"] == 0
    assert plain_file_1.read_text(encoding="utf-8").split() == ["1"]
    assert plain_file_2.read_text(encoding="utf-8").split() == []

    rows = _poll_db_rows(tmp_path)
    owners = {row["owner_id"] for row in rows}
    assert "owner:alice" in owners and "owner:bob" in owners and "owner:carol" in owners
    assert all(row["payload"].get("has_runtime_password") is not True for row in rows)
