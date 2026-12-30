"""Unit tests for unified foundation primitives (adb_probe, staging_registry, background_supervisor, turn_contract)."""

from __future__ import annotations

import asyncio

from foundation.agent_runtime.turn_contract import AgentTurnResult, ModelHealthTracker
from foundation.devices.adb_probe import (
    blocked_adb_from_ps,
    remember_adb_probes,
    remember_local_adb_serials,
    remembered_adb_probes,
    remembered_local_adb_serials,
    reset_adb_probe_state,
)
from foundation.task_runtime.background_supervisor import (
    BackgroundSupervisor,
    StartupReconcilerRegistry,
)
from foundation.transfer.staging_registry import StagingNamespaceRegistry


def test_adb_probe_snapshot_and_blocked_detection() -> None:
    reset_adb_probe_state()
    try:
        assert blocked_adb_from_ps("S 5 adb fork-server server\nS 2 adb devices\n") is False
        assert blocked_adb_from_ps("D 1 adb devices\n") is True
        assert blocked_adb_from_ps("S 12 adb devices\nS 15 /usr/bin/adb devices\n") is True
        assert blocked_adb_from_ps("S 20 adb -s ABC123 shell logcat\n") is False

        remember_adb_probes([
            {"serial": "DEV1", "state": "available", "transport": "local_usb", "properties": {"model": "X"}},
            {"serial": "DEV2", "state": "offline", "transport": "local_usb", "properties": {}},
        ])
        assert len(remembered_adb_probes()) == 2
        assert remembered_local_adb_serials() == ["DEV1"]

        remember_local_adb_serials(["DEV1", "DEV3"])
        assert remembered_local_adb_serials() == ["DEV1", "DEV3"]
    finally:
        reset_adb_probe_state()


def test_staging_namespace_registry_phase_filtering_and_isolation() -> None:
    reg = StagingNamespaceRegistry()
    calls: list[str] = []

    reg.register("a", relative_dir="a", reconciler=lambda: calls.append("a") or 1, run_on_startup=True, run_periodically=True)
    reg.register("b", relative_dir="b", reconciler=lambda: calls.append("b") or 2, run_on_startup=False, run_periodically=True)
    reg.register("boom", relative_dir="boom", reconciler=lambda: 1 / 0, run_on_startup=True, run_periodically=True)

    startup_res = reg.reconcile_all(phase="startup")
    assert startup_res == {"a": 1, "boom": None}
    assert calls == ["a"]

    periodic_res = reg.reconcile_all(phase="periodic")
    assert periodic_res == {"a": 1, "b": 2, "boom": None}
    assert calls == ["a", "a", "b"]


def test_startup_reconciler_registry_and_background_supervisor() -> None:
    reg = StartupReconcilerRegistry()
    reg.register("ok_list", lambda: ["t1", "t2"])
    reg.register("ok_count", lambda: 3)
    reg.register("broken", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    res = reg.run_all()
    assert res == {"ok_list": ["t1", "t2"], "ok_count": 3, "broken": None}

    async def _exercise_supervisor() -> None:
        sup = BackgroundSupervisor()

        async def _loop() -> None:
            await asyncio.sleep(60)

        sup.spawn("demo", _loop())
        assert sup.status() == {"demo": "running"}
        await sup.shutdown()
        assert sup.status() == {}

    asyncio.run(_exercise_supervisor())


def test_agent_turn_result_and_model_health_tracker() -> None:
    result = AgentTurnResult(ok=True, text="hi", session_id="s1")
    assert result.ok is True
    assert result.tools_used == []

    tracker = ModelHealthTracker()
    assert tracker.as_availability_fields()["model_state"] == "unknown"
    tracker.record(False, detail="timeout", error_code="timeout")
    assert tracker.as_availability_fields()["model_state"] == "failed"
    assert tracker.as_availability_fields()["model_detail"] == "timeout"
    tracker.record(True)
    assert tracker.as_availability_fields()["model_state"] == "ready"
    assert tracker.as_availability_fields()["model_detail"] == ""


def test_device_execution_channel_resolution() -> None:
    from foundation.devices.execution_channel import (
        DeviceExecutionChannel,
        is_local_execution_channel,
        resolve_device_execution_channel,
    )

    assert resolve_device_execution_channel({"ubuntu_host": "localhost"}) is DeviceExecutionChannel.LOCAL_SUBPROCESS
    assert resolve_device_execution_channel({"ubuntu_host": "127.0.0.1"}) is DeviceExecutionChannel.LOCAL_SUBPROCESS
    assert is_local_execution_channel({"ubuntu_host": "localhost"}) is True

    assert resolve_device_execution_channel({"ubuntu_host": "172.16.14.66"}) is DeviceExecutionChannel.LEGACY_SSH_FALLBACK
    assert is_local_execution_channel({"ubuntu_host": "172.16.14.66"}) is False

    # Explicit ssh override forces LEGACY_SSH_FALLBACK even when host is local.
    assert resolve_device_execution_channel({"ubuntu_host": "localhost"}, ssh_override=object()) is DeviceExecutionChannel.LEGACY_SSH_FALLBACK
    assert is_local_execution_channel({"ubuntu_host": "localhost"}, ssh_override=object()) is False

    # Explicit worker_id routes to WORKER_RPC.
    assert resolve_device_execution_channel({"ubuntu_host": "localhost"}, worker_id="worker-01") is DeviceExecutionChannel.WORKER_RPC
    assert is_local_execution_channel({"ubuntu_host": "localhost"}, worker_id="worker-01") is False

    # Direct host string input is also supported for concise call sites.
    assert is_local_execution_channel("127.0.0.1") is True
    assert is_local_execution_channel("192.0.2.10") is False


def test_staging_subdir_creation_and_validation(tmp_path) -> None:
    from foundation.transfer.staging_registry import (
        SUITE_STAGE_PREFIX,
        create_staging_subdir,
        is_managed_staging_subdir,
    )

    extract_root = tmp_path / "suites"
    stage_dir = create_staging_subdir(str(extract_root), ensure_root=True)
    assert stage_dir.startswith(str(extract_root))
    assert is_managed_staging_subdir(stage_dir, str(extract_root), prefix=SUITE_STAGE_PREFIX) is True
    assert is_managed_staging_subdir(str(tmp_path / "other"), str(extract_root)) is False
    assert is_managed_staging_subdir("", str(extract_root)) is False


def test_process_store_registry_lazy_init_and_reset() -> None:
    from foundation.storage.store_registry import ProcessStoreRegistry

    reg = ProcessStoreRegistry()
    created: list[int] = []
    cleaned: list[int] = []

    holder = reg.register(
        "demo.store",
        lambda: (created.append(len(created) + 1) or created[-1]),
        on_reset=lambda inst: cleaned.append(inst),
    )
    assert reg.list_names() == ["demo.store"]
    assert holder.is_initialized is False
    assert holder.get() == 1
    assert holder.get() == 1
    assert holder.is_initialized is True
    assert created == [1]

    assert reg.reset_all() == 1
    assert holder.is_initialized is False
    assert cleaned == [1]
    assert holder.get() == 2
    assert created == [1, 2]


def test_transfer_store_quota_and_disk_watermark(tmp_path) -> None:
    import pytest

    from foundation.transfer.store import (
        TransferInsufficientStorageError,
        TransferQuotaExceededError,
        TransferStore,
    )

    store = TransferStore(
        tmp_path / "transfers",
        min_free_bytes=0,
        max_active_sessions_per_owner=2,
    )
    store.create_or_resume(owner_id="owner:alice", filename="a.bin", size_bytes=16)
    store.create_or_resume(owner_id="owner:alice", filename="b.bin", size_bytes=16)
    with pytest.raises(TransferQuotaExceededError):
        store.create_or_resume(owner_id="owner:alice", filename="c.bin", size_bytes=16)
    # Different owner still has its own quota.
    store.create_or_resume(owner_id="owner:bob", filename="b.bin", size_bytes=16)

    tight_store = TransferStore(
        tmp_path / "transfers_tight",
        min_free_bytes=10**18,
    )
    with pytest.raises(TransferInsufficientStorageError):
        tight_store.create_or_resume(owner_id="owner:alice", filename="big.bin", size_bytes=16)
    assert list((tmp_path / "transfers_tight" / "sessions").iterdir()) == []


def test_run_periodic_sync_exits_promptly_on_stop_event_alone_with_wake_event() -> None:
    import logging
    import threading
    import time

    from foundation.task_runtime.tasks import run_periodic_sync

    stop = threading.Event()
    wake = threading.Event()
    ticks: list[int] = []

    def _tick() -> None:
        ticks.append(1)

    thread = threading.Thread(
        target=run_periodic_sync,
        args=(_tick,),
        kwargs={
            "name": "test.wake.stop",
            "interval": 60.0,
            "logger": logging.getLogger("test.wake.stop"),
            "stop_event": stop,
            "wake_event": wake,
        },
        daemon=True,
    )
    thread.start()
    deadline = time.monotonic() + 2.0
    while not ticks and time.monotonic() < deadline:
        time.sleep(0.01)
    assert ticks, "initial tick did not run"

    t0 = time.monotonic()
    stop.set()  # Intentionally do NOT set wake_event
    thread.join(timeout=2.0)
    elapsed = time.monotonic() - t0
    assert not thread.is_alive(), "run_periodic_sync hung when only stop_event was set"
    assert elapsed < 1.0


def test_process_store_registry_keyed_store_map_and_reset() -> None:
    from foundation.storage.store_registry import ProcessStoreRegistry

    reg = ProcessStoreRegistry()
    created: list[str] = []
    cleaned: list[str] = []

    stores = reg.register_keyed(
        "demo.keyed",
        on_reset=lambda inst: cleaned.append(inst),
    )
    assert stores.get("a") is None
    assert stores.get_or_create("a", lambda: (created.append("a") or "val-a")) == "val-a"
    assert stores.get_or_create("a", lambda: (created.append("a2") or "val-a2")) == "val-a"
    assert stores.get_or_create("b", lambda: (created.append("b") or "val-b")) == "val-b"
    assert sorted(stores.keys()) == ["a", "b"]
    assert reg.reset_all() == 1
    assert stores.keys() == []
    assert sorted(cleaned) == ["val-a", "val-b"]


def test_process_store_registry_reset_hook_and_keyed_concurrency() -> None:
    import threading

    from foundation.storage.store_registry import ProcessStoreRegistry

    reg = ProcessStoreRegistry()
    hook_calls: list[int] = []
    reg.register_reset_hook("demo.hook", lambda: hook_calls.append(1))
    assert reg.reset_all() == 1
    assert hook_calls == [1]

    stores = reg.register_keyed("demo.concurrent")
    a_entered = threading.Event()
    b_entered = threading.Event()

    def build_a() -> str:
        a_entered.set()
        assert b_entered.wait(timeout=2.0), "key B was blocked by key A initialization"
        return "inst-a"

    def build_b() -> str:
        b_entered.set()
        assert a_entered.wait(timeout=2.0), "key A was blocked by key B initialization"
        return "inst-b"

    results: dict[str, str] = {}
    errors: list[BaseException] = []

    def run(key: str, fn) -> None:
        try:
            results[key] = stores.get_or_create(key, fn)
        except BaseException as exc:
            errors.append(exc)

    t1 = threading.Thread(target=run, args=("a", build_a))
    t2 = threading.Thread(target=run, args=("b", build_b))
    t1.start()
    t2.start()
    t1.join(timeout=3.0)
    t2.join(timeout=3.0)
    assert not errors
    assert results == {"a": "inst-a", "b": "inst-b"}
