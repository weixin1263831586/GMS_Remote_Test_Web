from __future__ import annotations

import asyncio
import os
import shutil
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from features.apk import runtime
from features.apk import service as apk
from features.apk.store import ORPHAN_UPLOAD_COOLDOWN_SECONDS, ApkTaskStore
from foundation.storage.database import connect_sqlite
from foundation.task_runtime.registry import TaskExecution


def _bind_registry(tmp_path, monkeypatch):
    from foundation.task_runtime import mirror as task_mirror
    from foundation.task_runtime.registry import TaskRegistry

    registry = TaskRegistry(tmp_path / "task-registry.sqlite3")
    monkeypatch.setattr(task_mirror, "_registry", registry)
    return registry


def _task(root, task_id: str, owner_id: str = "alice", actor_id: str = "actor-alice"):
    task_root = root / task_id
    task_root.mkdir()
    apk_path = task_root / "app.apk"
    apk_path.write_bytes(b"apk")
    return {
        "status": "analyzing",
        "progress": 10,
        "apk_path": str(apk_path),
        "output_dir": str(task_root / "jadx_output"),
        "filename": "app.apk",
        "timestamp": 1,
        "error": None,
        "owner_id": owner_id,
        "actor_id": actor_id,
    }


def test_apk_task_metadata_survives_store_restart(tmp_path):
    path = tmp_path / "tasks.sqlite3"
    task_id = "00000000-0000-0000-0000-000000000001"
    first = ApkTaskStore(path)
    first.upsert(task_id, _task(tmp_path, task_id))

    restarted = ApkTaskStore(path)

    assert restarted.get(task_id)["owner_id"] == "alice"
    assert restarted.list()[task_id]["status"] == "analyzing"


def test_apk_outbox_replays_after_registry_unavailable(tmp_path, monkeypatch):
    from foundation.task_runtime import mirror as task_mirror
    from foundation.task_runtime.registry import TaskRegistry

    monkeypatch.setattr(task_mirror, "_registry", None)
    store = ApkTaskStore(tmp_path / "tasks.sqlite3")
    task_id = str(uuid.uuid4())
    task = {**_task(tmp_path, task_id), "actor_id": "agent-1", "status": "uploaded", "progress": 0}
    store.upsert(task_id, task)
    store.upsert(task_id, {**task, "status": "analyzing", "progress": 10})
    store.upsert(task_id, {**task, "status": "completed", "progress": 100})
    with pytest.raises(ValueError, match="identity is immutable"):
        store.upsert(task_id, {**task, "owner_id": "bob"})
    registry = TaskRegistry(tmp_path / "registry.sqlite3")
    monkeypatch.setattr(task_mirror, "_registry", registry)
    assert task_mirror.flush_task_outbox(store.db_path) == 3
    record, = registry.list_tasks(owner_id="alice", kind="apk_analysis")
    assert (record.status, record.progress, record.actor_id) == ("completed", 100, "agent-1")
    assert task_mirror.flush_task_outbox(store.db_path) == 0


def test_apk_store_recovers_after_runtime_data_directory_deletion(tmp_path):
    data_dir = tmp_path / "apk_uploads"
    store = ApkTaskStore(data_dir / "tasks.sqlite3")

    shutil.rmtree(data_dir)

    assert store.list() == {}


def test_capacity_replacement_keeps_prior_task_when_commit_fails(tmp_path, monkeypatch):
    prior_id, new_id = str(uuid.uuid4()), str(uuid.uuid4())
    prior = {**_task(tmp_path, prior_id), "actor_id": "agent-prior", "status": "completed"}
    store = ApkTaskStore(tmp_path / "tasks.sqlite3")
    store.upsert(prior_id, prior)
    with connect_sqlite(store.db_path) as connection:
        connection.execute("""CREATE TRIGGER deny_eviction BEFORE DELETE ON apk_analysis_tasks
                              BEGIN SELECT RAISE(ABORT, 'eviction failed'); END""")
    tasks = {prior_id: prior}
    monkeypatch.setattr(runtime, "global_state", SimpleNamespace(
        apk_analysis_tasks=tasks, apk_analysis_tasks_lock=threading.RLock(),
    ))
    monkeypatch.setattr(runtime, "apk_task_store", store)
    monkeypatch.setattr(runtime, "apk_upload_dir", str(tmp_path))
    monkeypatch.setattr(runtime, "apk_max_tasks", 1)

    with pytest.raises(sqlite3.IntegrityError, match="eviction failed"):
        apk.create_apk_task(
        new_id, str(tmp_path / "new.apk"), "new.apk", "alice", actor_id="actor-alice",
    )

    assert tasks == {prior_id: prior}
    assert store.list() == {prior_id: prior}
    assert os.path.isfile(prior["apk_path"])


def test_interrupted_analysis_is_rescheduled_only_from_valid_task_paths(tmp_path, monkeypatch):
    valid_id = "00000000-0000-0000-0000-000000000002"
    invalid_id = "00000000-0000-0000-0000-000000000003"
    valid = _task(tmp_path, valid_id)
    invalid = {
        **_task(tmp_path, invalid_id),
        "apk_path": "/etc/passwd",
    }
    state = SimpleNamespace(
        apk_analysis_tasks={valid_id: valid, invalid_id: invalid},
        apk_analysis_tasks_lock=threading.RLock(),
        background_tasks=set(),
    )
    store = ApkTaskStore(tmp_path / "tasks.sqlite3")
    _bind_registry(tmp_path, monkeypatch)
    store.upsert(valid_id, valid)
    store.upsert(invalid_id, invalid)
    monkeypatch.setattr(runtime, "global_state", state)
    monkeypatch.setattr(runtime, "apk_task_store", store)
    monkeypatch.setattr(runtime, "apk_upload_dir", str(tmp_path))

    async def exercise():
        runner = AsyncMock(return_value=None)
        with patch("features.apk.service.run_jadx_analysis", new=runner):
            recovered = apk.recover_apk_analysis_tasks()
            await asyncio.gather(*recovered)
        return runner, recovered

    runner, recovered = asyncio.run(exercise())

    assert len(recovered) == 1
    runner.assert_awaited_once()
    execution = runner.call_args.kwargs["execution"]
    assert execution.generation == 1
    assert store.get(valid_id)["fence_token"] == execution.token
    assert state.apk_analysis_tasks[invalid_id]["status"] == "error"
    assert store.get(invalid_id)["status"] == "error"


@pytest.mark.parametrize("published", [False, True])
def test_restart_restores_previous_tree_before_new_generation(tmp_path, monkeypatch, published):
    task_id = str(uuid.uuid4())
    task = _task(tmp_path, task_id)
    store = ApkTaskStore(tmp_path / "tasks.sqlite3")
    _bind_registry(tmp_path, monkeypatch)
    store.upsert(task_id, task)
    state = SimpleNamespace(
        apk_analysis_tasks={task_id: task}, apk_analysis_tasks_lock=threading.RLock(),
        background_tasks=set(),
    )
    monkeypatch.setattr(runtime, "global_state", state)
    monkeypatch.setattr(runtime, "apk_task_store", store)
    monkeypatch.setattr(runtime, "apk_upload_dir", str(tmp_path))
    prior = apk.claim_apk_analysis_locked(task_id, task["output_dir"], recovery=True)
    output = tmp_path / task_id / "jadx_output"
    staged = apk._jadx_tmp_output_dir(str(output), prior)
    backup = staged + ".previous"
    os.mkdir(backup)
    with open(os.path.join(backup, "Old.java"), "w") as stream:
        stream.write("old")
    interrupted_tree = str(output) if published else staged
    os.mkdir(interrupted_tree)
    with open(os.path.join(interrupted_tree, "New.java"), "w") as stream:
        stream.write("new")

    async def exercise():
        with patch.object(apk, "run_jadx_analysis", new=AsyncMock()) as runner:
            await asyncio.gather(*apk.recover_apk_analysis_tasks())
            runner.assert_awaited_once()
            assert runner.call_args.kwargs["execution"].generation == prior.generation + 1

    asyncio.run(exercise())
    assert (output / "Old.java").read_text() == "old"
    assert not (output / "New.java").exists()
    assert os.path.isfile(os.path.join(staged, "New.java"))
    assert not os.path.exists(backup)


def test_restart_does_not_take_over_ambiguous_publication(tmp_path, monkeypatch):
    task_id = str(uuid.uuid4())
    task = _task(tmp_path, task_id)
    store = ApkTaskStore(tmp_path / "tasks.sqlite3")
    _bind_registry(tmp_path, monkeypatch)
    store.upsert(task_id, task)
    monkeypatch.setattr(runtime, "global_state", SimpleNamespace(
        apk_analysis_tasks={task_id: task}, apk_analysis_tasks_lock=threading.RLock(),
        background_tasks=set(),
    ))
    monkeypatch.setattr(runtime, "apk_task_store", store)
    monkeypatch.setattr(runtime, "apk_upload_dir", str(tmp_path))
    prior = apk.claim_apk_analysis_locked(task_id, task["output_dir"], recovery=True)
    staged = apk._jadx_tmp_output_dir(task["output_dir"], prior)
    for path in (task["output_dir"], staged, staged + ".previous"):
        os.mkdir(path)
    assert apk.recover_apk_analysis_tasks() == []
    assert store.get(task_id)["generation"] == prior.generation
    assert all(os.path.isdir(path) for path in (task["output_dir"], staged, staged + ".previous"))


def test_resolve_jadx_path_prefers_config_override(monkeypatch):
    class Manager:
        @staticmethod
        def load_config():
            return {"jadx_path": "/opt/jadx-wrapper/bin/jadx"}

    monkeypatch.setattr(apk.runtime.get_runtime(), "config_manager", Manager())
    monkeypatch.setattr(apk.runtime.get_runtime(), "jadx_path", "/fallback/jadx")
    assert apk._resolve_jadx_path() == "/opt/jadx-wrapper/bin/jadx"


def test_resolve_jadx_path_falls_back_without_config(monkeypatch):
    monkeypatch.setattr(apk.runtime.get_runtime(), "config_manager", None)
    monkeypatch.setattr(apk.runtime.get_runtime(), "jadx_path", "/fallback/jadx")
    assert apk._resolve_jadx_path() == "/fallback/jadx"


def test_resolve_jadx_path_ignores_broken_config_manager(monkeypatch):
    class BrokenManager:
        @staticmethod
        def load_config():
            raise RuntimeError("config unavailable")

    monkeypatch.setattr(apk.runtime.get_runtime(), "config_manager", BrokenManager())
    monkeypatch.setattr(apk.runtime.get_runtime(), "jadx_path", "/fallback/jadx")
    assert apk._resolve_jadx_path() == "/fallback/jadx"


def _old_dir(path, *, age_seconds: float) -> None:
    path.mkdir(parents=True, exist_ok=True)
    old = time.time() - age_seconds
    os.utime(path, (old, old))


def test_reconcile_removes_orphan_dirs_without_task_row(tmp_path):
    """无任务行、无上传会话、超冷却期的目录被清理。"""
    store = ApkTaskStore(tmp_path / "tasks.sqlite3")
    orphan = uuid.uuid4().hex
    kept_task = "00000000-0000-0000-0000-000000000010"
    task_row = _task(tmp_path, kept_task)
    _old_dir(tmp_path / kept_task, age_seconds=ORPHAN_UPLOAD_COOLDOWN_SECONDS * 2)
    store.upsert(kept_task, task_row)
    _old_dir(tmp_path / orphan, age_seconds=ORPHAN_UPLOAD_COOLDOWN_SECONDS * 2)

    cleaned = store.reconcile_orphan_uploads()

    assert cleaned == [orphan]
    assert not (tmp_path / orphan).exists()
    assert (tmp_path / kept_task).exists()


def test_reconcile_keeps_active_upload_sessions_and_fresh_dirs(tmp_path):
    """含分块会话（metadata/.part）的目录按续传 TTL 判定，未过期保留。"""
    store = ApkTaskStore(tmp_path / "tasks.sqlite3")
    resumable = uuid.uuid4().hex
    (tmp_path / resumable).mkdir()
    (tmp_path / resumable / "upload_metadata.json").write_text("{}")
    fresh_orphan = uuid.uuid4().hex
    _old_dir(tmp_path / fresh_orphan, age_seconds=60)  # 冷却期内
    chunks = uuid.uuid4().hex
    (tmp_path / chunks).mkdir()
    (tmp_path / chunks / "app.apk.part0").write_bytes(b"x")

    cleaned = store.reconcile_orphan_uploads()

    assert cleaned == []
    assert (tmp_path / resumable).exists()
    assert (tmp_path / fresh_orphan).exists()
    assert (tmp_path / chunks).exists()


def test_reconcile_removes_expired_upload_session(tmp_path):
    """放弃的分块会话（超续传 TTL）必须能回收，而不是永久排除。"""
    from features.apk.store import UPLOAD_SESSION_TTL_SECONDS

    store = ApkTaskStore(tmp_path / "tasks.sqlite3")
    abandoned = uuid.uuid4().hex
    (tmp_path / abandoned).mkdir()
    (tmp_path / abandoned / "upload_metadata.json").write_text("{}")
    (tmp_path / abandoned / "app.apk.part0").write_bytes(b"x" * 10)
    # 先写内容再回拨时间：写文件会刷新目录 mtime；会话内全部文件
    # 都计入"最后活动时间"，需一并回拨。
    old = time.time() - UPLOAD_SESSION_TTL_SECONDS - 3600
    for item in (tmp_path / abandoned).iterdir():
        os.utime(item, (old, old))
    os.utime(tmp_path / abandoned, (old, old))

    cleaned = store.reconcile_orphan_uploads()

    assert cleaned == [abandoned]
    assert not (tmp_path / abandoned).exists()


def test_reconcile_failed_rmtree_not_counted_as_cleaned(tmp_path, monkeypatch):
    """rmtree 失败（权限/占用）不得计入 cleaned——如实报告而非虚报。"""
    store = ApkTaskStore(tmp_path / "tasks.sqlite3")
    orphan = uuid.uuid4().hex
    _old_dir(tmp_path / orphan, age_seconds=ORPHAN_UPLOAD_COOLDOWN_SECONDS * 2)

    real_rmtree = __import__("shutil").rmtree

    def failing_rmtree(path, *args, **kwargs):
        real_rmtree(path, *args, **kwargs)  # 先真删，模拟竞态后仍失败的场景反例：
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(
        "features.apk.store.shutil.rmtree", failing_rmtree
    )

    cleaned = store.reconcile_orphan_uploads()

    assert cleaned == []


def test_reconcile_ignores_non_uuid_and_files(tmp_path):
    """非 UUID 名目录与普通文件不碰（tasks.sqlite3 等同住一个根）。"""
    store = ApkTaskStore(tmp_path / "tasks.sqlite3")
    foreign = tmp_path / "not-a-uuid-dir"
    _old_dir(foreign, age_seconds=ORPHAN_UPLOAD_COOLDOWN_SECONDS * 2)
    plain = tmp_path / "tasks.sqlite3"

    assert store.reconcile_orphan_uploads() == []
    assert foreign.exists()
    assert plain.exists()


def _analysis_state(tmp_path, task_id: str):
    task = {
        "status": "analyzing",
        "progress": 10,
        "apk_path": str(tmp_path / "app.apk"),
        "output_dir": None,
        "filename": "app.apk",
        "timestamp": 1,
        "error": None,
        "owner_id": "alice",
        "actor_id": "actor-alice",
        "generation": 1,
        "fence_token": "test-fence",
    }
    state = SimpleNamespace(
        apk_analysis_tasks={task_id: task},
        apk_analysis_tasks_lock=threading.RLock(),
    )
    return state, task


class _FakeJadxProcess:
    def __init__(self, returncode: int, stderr: bytes = b""):
        self.returncode = returncode
        self._stderr = stderr

    async def communicate(self):
        return (b"", self._stderr)


def _run_analysis(task_id, output_dir, fake_process, monkeypatch, tmp_path, seed=None):
    """驱动 run_jadx_analysis；seed 在 jadx 启动时机执行，模拟其产物写入。

    run_jadx_analysis 先清空临时目录再启动子进程，因此模拟 jadx 输出的
    夹具必须在 create_subprocess_exec 被调用时创建，而不是预先写好。
    """
    state, task = _analysis_state(tmp_path, task_id)
    task.update(status="uploaded", generation=0, fence_token="", progress=0)
    store = ApkTaskStore(tmp_path / "tasks.sqlite3")
    _bind_registry(tmp_path, monkeypatch)
    store.upsert(task_id, task)
    monkeypatch.setattr(runtime, "global_state", state)
    monkeypatch.setattr(runtime, "apk_task_store", store)
    monkeypatch.setattr(runtime, "jadx_timeout", 10)
    monkeypatch.setattr(runtime, "config_manager", None)
    monkeypatch.setattr(runtime, "jadx_path", "jadx")
    execution = apk.claim_apk_analysis_locked(task_id, output_dir)
    assert execution is not None
    staged = Path(apk._jadx_tmp_output_dir(output_dir, execution))

    async def fake_exec(*args, **kwargs):
        if seed is not None:
            seed(staged)
        return fake_process

    async def exercise():
        with patch("asyncio.create_subprocess_exec", new=fake_exec):
            await apk.run_jadx_analysis(
                task_id, str(tmp_path / "app.apk"), output_dir,
                execution=execution,
            )

    asyncio.run(exercise())
    if task["status"] == "completed":
        assert not staged.exists()
    return task


def test_jadx_partial_errors_with_sources_still_complete(tmp_path, monkeypatch):
    """rc=3（finished with errors）但本次临时目录已有源码 → completed+partial。

    GtsBackupAgentTestApp.apk 实测：jadx 1.5.6 simple 模式 19/2897 个方法
    代码生成失败，其余 4178 个 .java 与 AndroidManifest.xml 均正常输出，
    不能整体判死；同时必须标记 partial 并带回退出码与错误计数。
    """
    task_id = "00000000-0000-0000-0000-000000000020"
    output_dir = tmp_path / "out"
    def seed_jadx_output(tmp_output):
        (tmp_output / "sources" / "a").mkdir(parents=True)
        (tmp_output / "sources" / "a" / "B.java").write_text("class B {}")

    task = _run_analysis(
        task_id,
        str(output_dir),
        _FakeJadxProcess(returncode=3, stderr=b"ERROR - finished with errors, count: 19"),
        monkeypatch,
        tmp_path,
        seed=seed_jadx_output,
    )

    assert task["status"] == "completed"
    assert task["progress"] == 100
    assert task["output_dir"] == str(output_dir)
    assert task["partial"] is True
    assert task["jadx_exit_code"] == 3
    assert task["jadx_error_count"] == 19
    # 临时目录已原子切换为正式目录
    assert (output_dir / "sources" / "a" / "B.java").is_file()


def test_jadx_stale_output_does_not_masquerade_as_success(tmp_path, monkeypatch):
    """上次残留的 .java + 本次立即失败（临时目录无源码）→ error，不得冒充成功。"""
    task_id = "00000000-0000-0000-0000-000000000022"
    output_dir = tmp_path / "out"
    stale = output_dir / "sources" / "old"
    stale.mkdir(parents=True)
    (stale / "Stale.java").write_text("class Stale {}")

    task = _run_analysis(
        task_id,
        str(output_dir),
        _FakeJadxProcess(returncode=1, stderr=b"ERROR - failed to load input"),
        monkeypatch,
        tmp_path,
    )

    assert task["status"] == "error"
    assert task["partial"] is False
    assert "failed to load input" in task["error"]


def test_jadx_success_replaces_stale_output(tmp_path, monkeypatch):
    """成功运行用本次产物整体替换旧输出，旧残留文件不得留存。"""
    task_id = "00000000-0000-0000-0000-000000000023"
    output_dir = tmp_path / "out"
    stale = output_dir / "sources" / "old"
    stale.mkdir(parents=True)
    (stale / "Stale.java").write_text("class Stale {}")
    def seed_fresh_output(tmp_output):
        fresh = tmp_output / "sources" / "new"
        fresh.mkdir(parents=True)
        (fresh / "Fresh.java").write_text("class Fresh {}")

    task = _run_analysis(
        task_id,
        str(output_dir),
        _FakeJadxProcess(returncode=0, stderr=b""),
        monkeypatch,
        tmp_path,
        seed=seed_fresh_output,
    )

    assert task["status"] == "completed"
    assert task["partial"] is False
    assert task["jadx_exit_code"] == 0
    assert (output_dir / "sources" / "new" / "Fresh.java").is_file()
    assert not (output_dir / "sources" / "old").exists()


def test_jadx_success_without_readable_sources_stays_incomplete(tmp_path, monkeypatch):
    """退出码 0 但切换后读不到 .java，不能把任务写成完成。"""
    task_id = "00000000-0000-0000-0000-000000000024"
    output_dir = tmp_path / "out"
    def seed_empty_output(tmp_output):
        (tmp_output / "sources").mkdir(parents=True)

    task = _run_analysis(
        task_id,
        str(output_dir),
        _FakeJadxProcess(returncode=0, stderr=b""),
        monkeypatch,
        tmp_path,
        seed=seed_empty_output,
    )
    assert task["status"] == "error"
    assert "产物未能回读" in task["error"]


def test_apk_receipt_is_stored_for_the_same_actor(tmp_path):
    from features.apk.service import _record_apk_receipt
    from foundation.diagnosis import DiagnosisRepository, bind_diagnosis_repository

    repository = DiagnosisRepository(tmp_path / "diagnosis.sqlite3")
    bind_diagnosis_repository(repository)
    try:
        _record_apk_receipt("alice", "actor-a", "task-1", 2, str(tmp_path / "out"))
        found = repository.find_reusable(
            "alice", "actor-a", "task-1", "2",
            subject_type="apk_analysis", subject_id="task-1",
        )
        assert found["result"]["read_model"]["kind"] == "apk_analysis"
    finally:
        bind_diagnosis_repository(None)


def test_jadx_failure_without_sources_marks_error(tmp_path, monkeypatch):
    """完全无源码产出（如输入损坏）→ 保持 error 且带回 stderr 尾部。"""
    task_id = "00000000-0000-0000-0000-000000000021"
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    task = _run_analysis(
        task_id,
        str(output_dir),
        _FakeJadxProcess(returncode=1, stderr=b"ERROR - failed to load input"),
        monkeypatch,
        tmp_path,
    )

    assert task["status"] == "error"
    assert task["partial"] is False
    assert task["jadx_exit_code"] == 1
    assert "failed to load input" in task["error"]


def test_stop_jadx_kills_a_process_that_ignores_terminate():
    process = MagicMock()
    process.returncode = None

    async def wait():
        if not process.kill.called:
            raise AssertionError("terminate wait must be bounded")
        process.returncode = -9
        return -9

    async def wait_for(awaitable, timeout):
        awaitable.close()
        raise asyncio.TimeoutError

    process.wait = wait
    with patch.object(apk.asyncio, "wait_for", wait_for):
        asyncio.run(apk._stop_jadx_process(process))

    process.terminate.assert_called_once()
    process.kill.assert_called_once()
    assert process.returncode == -9


def test_claim_does_not_mint_a_fence_without_the_registry(tmp_path, monkeypatch):
    from foundation.task_runtime import mirror as task_mirror

    task_id = str(uuid.uuid4())
    task = _task(tmp_path, task_id)
    store = ApkTaskStore(tmp_path / "tasks.sqlite3")
    monkeypatch.setattr(task_mirror, "_registry", None)
    store.upsert(task_id, task)
    monkeypatch.setattr(runtime, "apk_task_store", store)
    monkeypatch.setattr(runtime, "global_state", SimpleNamespace(
        apk_analysis_tasks={task_id: task}, apk_analysis_tasks_lock=threading.RLock(),
    ))

    assert apk.claim_apk_analysis_locked(task_id, task["output_dir"], recovery=True) is None
    assert store.get(task_id).get("generation", 0) == 0
    assert store.get(task_id)["status"] == "analyzing"


def test_generation_step_rejects_a_token_the_registry_did_not_issue(tmp_path, monkeypatch):
    task_id = str(uuid.uuid4())
    task = {**_task(tmp_path, task_id), "status": "uploaded", "progress": 0, "generation": 0, "fence_token": ""}
    store = ApkTaskStore(tmp_path / "tasks.sqlite3")
    _bind_registry(tmp_path, monkeypatch)
    store.upsert(task_id, task)
    prior = TaskExecution(task_id, 0, "")

    with pytest.raises(ValueError, match="not issued by the task registry"):
        store.upsert(
            task_id,
            {**task, "status": "analyzing", "generation": 1, "fence_token": "forged-token-value"},
            expected_execution=prior,
        )
    assert store.get(task_id)["status"] == "uploaded"


def test_apk_recovery_generation_rejects_stale_persisted_writes(tmp_path, monkeypatch):
    task_id = str(uuid.uuid4())
    task = _task(tmp_path, task_id)
    store = ApkTaskStore(tmp_path / "tasks.sqlite3")
    _bind_registry(tmp_path, monkeypatch)
    store.upsert(task_id, task)
    monkeypatch.setattr(runtime, "apk_task_store", store)
    monkeypatch.setattr(runtime, "global_state", SimpleNamespace(
        apk_analysis_tasks={task_id: task}, apk_analysis_tasks_lock=threading.RLock(),
    ))
    first = apk.claim_apk_analysis_locked(task_id, task["output_dir"], recovery=True)
    stale = dict(task)
    second = apk.claim_apk_analysis_locked(task_id, task["output_dir"], recovery=True)
    assert (first.generation, second.generation) == (1, 2)
    assert first.token != second.token
    with pytest.raises(ValueError, match="execution generation"):
        store.upsert(task_id, {**stale, "status": "completed"}, expected_execution=first)
    assert not apk.transition_apk_task_locked(task_id, "error", execution=first)
    assert store.get(task_id)["generation"] == 2
    assert store.get(task_id)["status"] == "analyzing"


def test_rejected_jadx_execution_transition_prevents_process_launch(tmp_path, monkeypatch):
    task_id = str(uuid.uuid4())
    state, task = _analysis_state(tmp_path, task_id)
    monkeypatch.setattr(runtime, "global_state", state)
    monkeypatch.setattr(runtime, "apk_task_store", None)
    execution = TaskExecution(task_id, 1, "test-fence")
    output_dir = str(tmp_path / "out")
    staged = tmp_path / "out.tmp-test-fence"
    staged.mkdir()
    (staged / "retained.txt").write_text("retained")

    async def exercise():
        with (
            patch.object(apk, "transition_apk_task_locked", return_value=False),
            patch("asyncio.create_subprocess_exec") as launch,
        ):
            await apk.run_jadx_analysis(
                task_id, str(tmp_path / "app.apk"), output_dir, execution=execution,
            )
            launch.assert_not_called()

    asyncio.run(exercise())
    assert task["status"] == "analyzing"
    assert (staged / "retained.txt").read_text() == "retained"


def test_old_jadx_result_cannot_replace_new_attempt_output(tmp_path, monkeypatch):
    task_id = str(uuid.uuid4())
    output_dir = tmp_path / "out"
    state, task = _analysis_state(tmp_path, task_id)
    monkeypatch.setattr(runtime, "global_state", state)
    monkeypatch.setattr(runtime, "apk_task_store", None)
    monkeypatch.setattr(runtime, "jadx_timeout", 10)
    monkeypatch.setattr(runtime, "config_manager", None)
    monkeypatch.setattr(runtime, "jadx_path", "jadx")
    execution = TaskExecution(task_id, 1, "test-fence")

    async def fake_exec(*args, **kwargs):
        (tmp_path / "out.tmp-test-fence" / "sources").mkdir(parents=True)
        (tmp_path / "out.tmp-test-fence" / "sources" / "Old.java").write_text("class Old {}")
        task.update(generation=2, fence_token="new-fence", status="analyzing")
        output_dir.mkdir()
        (output_dir / "New.java").write_text("class New {}")
        return _FakeJadxProcess(returncode=0)

    async def exercise():
        with patch("asyncio.create_subprocess_exec", new=fake_exec):
            await apk.run_jadx_analysis(task_id, str(tmp_path / "app.apk"), str(output_dir), execution=execution)

    asyncio.run(exercise())
    assert task["generation"] == 2 and task["status"] == "analyzing"
    assert (output_dir / "New.java").is_file()
    assert not (output_dir / "sources" / "Old.java").exists()
    assert not (tmp_path / "out.tmp-test-fence").exists()


def test_jadx_publication_restores_prior_tree_on_failed_commit(tmp_path, monkeypatch):
    task_id = str(uuid.uuid4())
    task = _task(tmp_path, task_id)
    store = ApkTaskStore(tmp_path / "tasks.sqlite3")
    _bind_registry(tmp_path, monkeypatch)
    store.upsert(task_id, task)
    monkeypatch.setattr(runtime, "apk_task_store", store)
    monkeypatch.setattr(runtime, "global_state", SimpleNamespace(
        apk_analysis_tasks={task_id: task}, apk_analysis_tasks_lock=threading.RLock(),
    ))
    execution = apk.claim_apk_analysis_locked(task_id, task["output_dir"], recovery=True)
    output = tmp_path / task_id / "jadx_output"
    output.mkdir()
    (output / "Old.java").write_text("old")
    staged = apk._jadx_tmp_output_dir(str(output), execution)
    os.makedirs(os.path.join(staged, "sources"))
    with open(os.path.join(staged, "sources", "New.java"), "w") as file:
        file.write("new")
    with connect_sqlite(store.db_path) as conn:
        conn.execute("""CREATE TRIGGER deny_completion BEFORE UPDATE ON apk_analysis_tasks
                         WHEN NEW.status='completed'
                         BEGIN SELECT RAISE(ABORT, 'completion failed'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="completion failed"):
        apk._publish_jadx_output_locked(task_id, staged, str(output), execution, progress=100)
    assert (output / "Old.java").read_text() == "old"
    assert not (output / "sources" / "New.java").exists()
    assert os.path.isfile(os.path.join(staged, "sources", "New.java"))
    assert not os.path.exists(staged + ".previous")
    assert store.get(task_id)["status"] == "analyzing"
    assert task["status"] == "analyzing"


def test_committed_apk_analysis_is_projected_and_a_rollback_is_not(tmp_path):
    from features.apk.service import APK_ANALYSIS
    from foundation.storage.database import open_write_sqlite
    from foundation.task_runtime.mirror import bind_task_registry, flush_task_outbox, stage_task_mirror
    from foundation.task_runtime.registry import TaskRegistry

    registry = TaskRegistry(tmp_path / "tasks.db")
    bind_task_registry(registry)
    try:
        store = ApkTaskStore(tmp_path / "tasks.sqlite3")
        store.upsert("apk-1", {
            "owner_id": "owner-a", "actor_id": "actor-a",
            "status": "uploaded", "progress": 0,
        })
        assert APK_ANALYSIS.kind == "apk_analysis"
        records = registry.list_tasks(owner_id="owner-a", kind="apk_analysis")
        assert [(record.status, record.actor_id) for record in records] == [("uploaded", "actor-a")]

        conn = open_write_sqlite(store.db_path)
        conn.execute("BEGIN")
        stage_task_mirror(conn, "apk_analysis", "apk-1", owner_id="owner-a",
                          actor_id="actor-a", status="analyzing", progress=10)
        conn.rollback()
        conn.close()
        flush_task_outbox(store.db_path)

        records = registry.list_tasks(owner_id="owner-a", kind="apk_analysis")
        assert [record.status for record in records] == ["uploaded"]
    finally:
        bind_task_registry(None)


def _stage_completed_without_analyzing(store: ApkTaskStore, *, generation: int) -> None:
    import json

    from foundation.task_runtime.mirror import stage_task_mirror

    payload = store.get("apk-1")
    assert payload is not None
    payload["status"] = "completed"
    payload["generation"] = generation
    with connect_sqlite(store.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE apk_analysis_tasks SET status='completed', payload_json=? WHERE task_id='apk-1'",
            (json.dumps(payload, ensure_ascii=False, separators=(",", ":")),),
        )
        stage_task_mirror(
            conn, "apk_analysis", "apk-1", owner_id="owner-a", actor_id="actor-a", status="completed",
        )


def test_quarantined_apk_completion_is_redelivered_only_after_a_claim(tmp_path):
    """A completion cannot skip upload unless this task already recorded a claim."""
    from foundation.task_runtime.mirror import bind_task_registry, flush_task_outbox
    from foundation.task_runtime.registry import TaskRegistry

    registry = TaskRegistry(tmp_path / "tasks.db")
    bind_task_registry(registry)
    try:
        store = ApkTaskStore(tmp_path / "tasks.sqlite3")
        store.upsert("apk-1", {
            "owner_id": "owner-a", "actor_id": "actor-a",
            "status": "uploaded", "progress": 0, "generation": 0, "fence_token": "",
        })
        (record,) = registry.list_tasks(owner_id="owner-a", kind="apk_analysis")
        assert record.status == "uploaded"
        _stage_completed_without_analyzing(store, generation=1)
        assert flush_task_outbox(store.db_path) == 0
        with connect_sqlite(store.db_path) as conn:
            seq, reason = conn.execute(
                "SELECT seq, conflict_reason FROM task_status_outbox"
            ).fetchone()
        assert reason
        assert store.repair_outbox_conflict(seq=seq, expected_reason="wrong") is False
        assert registry.get(record.task_id, owner_id="owner-a").status == "uploaded"
        assert store.repair_outbox_conflict(seq=seq, expected_reason=reason) is True
        assert registry.get(record.task_id, owner_id="owner-a").status == "completed"
        with connect_sqlite(store.db_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM task_status_outbox").fetchone()[0] == 0
    finally:
        bind_task_registry(None)


def test_apk_repair_does_not_invent_a_claim(tmp_path):
    from foundation.task_runtime.mirror import bind_task_registry, flush_task_outbox
    from foundation.task_runtime.registry import TaskRegistry

    registry = TaskRegistry(tmp_path / "tasks.db")
    bind_task_registry(registry)
    try:
        store = ApkTaskStore(tmp_path / "tasks.sqlite3")
        store.upsert("apk-1", {
            "owner_id": "owner-a", "actor_id": "actor-a",
            "status": "uploaded", "progress": 0, "generation": 0, "fence_token": "",
        })
        (record,) = registry.list_tasks(owner_id="owner-a", kind="apk_analysis")
        _stage_completed_without_analyzing(store, generation=0)
        assert flush_task_outbox(store.db_path) == 0
        with connect_sqlite(store.db_path) as conn:
            seq, reason = conn.execute(
                "SELECT seq, conflict_reason FROM task_status_outbox"
            ).fetchone()
        assert store.repair_outbox_conflict(seq=seq, expected_reason=reason) is False
        assert registry.get(record.task_id, owner_id="owner-a").status == "uploaded"
    finally:
        bind_task_registry(None)


def _jadx_archive_bytes() -> bytes:
    import io
    import zipfile

    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("bin/jadx", "#!/bin/sh\nexit 0\n")
        archive.writestr("lib/jadx-1.5.6-all.jar", b"test-jadx-jar")
    return output.getvalue()


def _jadx_response(payload: bytes):
    import io

    class _Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

    return _Response(payload)


def _configure_test_jadx_release(monkeypatch, payload: bytes) -> None:
    import hashlib

    from features.apk import jadx_runtime

    monkeypatch.setattr(jadx_runtime, "RELEASE_ARCHIVE_SIZE", len(payload))
    monkeypatch.setattr(jadx_runtime, "RELEASE_ARCHIVE_SHA256", hashlib.sha256(payload).hexdigest())


def test_lazy_install_verifies_archive_and_extracted_files(tmp_path, monkeypatch):
    import hashlib
    import json
    from pathlib import Path

    from features.apk import jadx_runtime

    payload = _jadx_archive_bytes()
    _configure_test_jadx_release(monkeypatch, payload)
    calls = []

    def opener(url, timeout):
        calls.append((url, timeout))
        return _jadx_response(payload)

    launcher = Path(jadx_runtime.ensure_jadx_installed(tmp_path, opener=opener))
    assert launcher.is_file()
    assert launcher.stat().st_mode & 0o111
    assert (launcher.parent.parent / "lib" / "jadx-1.5.6-all.jar").read_bytes() == b"test-jadx-jar"
    marker = json.loads((launcher.parent.parent / "install.json").read_text())
    assert marker["archive_sha256"] == hashlib.sha256(payload).hexdigest()
    assert len(calls) == 1


def test_valid_cached_install_does_not_download_again(tmp_path, monkeypatch):
    from features.apk import jadx_runtime

    payload = _jadx_archive_bytes()
    _configure_test_jadx_release(monkeypatch, payload)
    launcher = jadx_runtime.ensure_jadx_installed(tmp_path, opener=lambda *_args, **_kwargs: _jadx_response(payload))

    def unexpected_download(*_args, **_kwargs):
        raise AssertionError("cached JADX must not be downloaded again")

    assert jadx_runtime.ensure_jadx_installed(tmp_path, opener=unexpected_download) == launcher


def test_bad_archive_checksum_never_publishes_install(tmp_path, monkeypatch):
    from features.apk import jadx_runtime

    payload = _jadx_archive_bytes()
    _configure_test_jadx_release(monkeypatch, payload)
    monkeypatch.setattr(jadx_runtime, "RELEASE_ARCHIVE_SHA256", "0" * 64)

    with pytest.raises(jadx_runtime.JadxInstallError, match="SHA256"):
        jadx_runtime.ensure_jadx_installed(tmp_path, opener=lambda *_args, **_kwargs: _jadx_response(payload))

    assert not (tmp_path / "tools" / "jadx" / jadx_runtime.JADX_VERSION).exists()


def test_extraction_is_limited_to_required_runtime_files(tmp_path, monkeypatch):
    import io
    import zipfile
    from pathlib import Path

    from features.apk import jadx_runtime

    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("bin/jadx", "#!/bin/sh\nexit 0\n")
        archive.writestr("lib/jadx-1.5.6-all.jar", b"test-jadx-jar")
        archive.writestr("../escaped.txt", b"must not be extracted")
    payload = output.getvalue()
    _configure_test_jadx_release(monkeypatch, payload)

    launcher = Path(jadx_runtime.ensure_jadx_installed(
        tmp_path, opener=lambda *_args, **_kwargs: _jadx_response(payload)
    ))
    assert launcher.is_file()
    assert not (tmp_path / "escaped.txt").exists()
    assert sorted(p.relative_to(launcher.parent.parent).as_posix()
                  for p in launcher.parent.parent.rglob("*") if p.is_file()) == [
        "bin/jadx", "install.json", "lib/jadx-1.5.6-all.jar"
    ]


def test_service_auto_installs_only_the_managed_default(tmp_path, monkeypatch):
    from pathlib import Path

    from features.apk import service

    cache_root = tmp_path / "jadx-cache"
    monkeypatch.setattr(service, "env_get", lambda _name, _default="": str(cache_root))
    default_path = str(
        Path(service.__file__).resolve().parents[2] / "tools" / "jadx" / "bin" / "jadx"
    )
    calls = []

    def install(data_root):
        calls.append(data_root)
        return str(tmp_path / "cache" / "jadx" / "bin" / "jadx")

    monkeypatch.setattr(service, "ensure_jadx_installed", install)
    assert service._ensure_jadx_runtime_path(default_path).endswith("/cache/jadx/bin/jadx")
    assert calls == [str(cache_root)]

    assert service._ensure_jadx_runtime_path("/opt/custom-jadx/bin/jadx") == "/opt/custom-jadx/bin/jadx"
    assert calls == [str(cache_root)]
