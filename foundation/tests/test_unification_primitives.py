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
