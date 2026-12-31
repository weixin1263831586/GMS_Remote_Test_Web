"""Regression tests for global audit P0/P1/P2 remediation."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from bootstrap.server import _inject_default_ws_flags
from features.assistant import project_agent
from features.automation.convergence_analysis import (
    extract_failed_cases,
    plan_incremental_strategy,
)
from features.automation.convergence_evidence import extract_log_evidence
from features.automation.convergence_wake import ConvergenceWakeDispatcher
from features.devices.serial.service import SerialConsoleService
from features.devices.serial.storage import BindingStore
from foundation.devices.serial_port import register_serial_tail_provider
from foundation.net.websocket_registry import send_public, send_to_owner
from foundation.storage.database import connect_sqlite, open_write_sqlite, sqlite_transaction
from foundation.storage.sqlite_store import SqliteStore
from foundation.task_runtime.tasks import get_bulkhead_limiter, run_in_bulkhead


# ---------------------------------------------------------------------------
# P0 #1: assumption_failure filtering & GKI / GRF+SSI partition matrix
# ---------------------------------------------------------------------------


def test_extract_failed_cases_excludes_assumption_failure():
    payload = {
        "modules": [
            {
                "name": "CtsCameraTestCases",
                "abi": "arm64-v8a",
                "test_cases": [
                    {"class_name": "a.b.CamTest", "name": "testSkip", "result": "ASSUMPTION_FAILURE"},
                    {"class_name": "a.b.CamTest", "name": "testPass", "result": "PASS"},
                    {"class_name": "a.b.CamTest", "name": "testRealFail", "result": "FAIL"},
                    {"class_name": "a.b.CamTest", "name": "testErr", "result": "error"},
                ],
            }
        ]
    }
    cases = extract_failed_cases(payload)
    keys = [item["case_key"] for item in cases]
    assert keys == [
        "CtsCameraTestCases::a.b.CamTest#testRealFail",
        "CtsCameraTestCases::a.b.CamTest#testErr",
    ]


def test_plan_incremental_strategy_gki_grf_ssi_and_dlkm():
    gki = plan_incremental_strategy(["kernel/drivers/gpu/drm/dw_hdmi.c"], sdk_layout="gki")
    assert gki["build_targets"] == ["bootimage", "vendor_bootimage"]
    assert gki["flash_partitions"] == ["boot", "vendor_boot"]
    assert gki["full_flash_required"] is False

    grf = plan_incremental_strategy(
        ["device/rockchip/common/sepolicy/vendor/hal_audio.te"],
        sdk_layout="grf_ssi",
    )
    assert grf["build_targets"] == ["vendorimage"]
    assert grf["flash_partitions"] == ["vendor"]

    dlkm = plan_incremental_strategy(["vendor_dlkm/lib/modules/wifi.ko"])
    assert dlkm["build_targets"] == ["vendor_dlkmimage"]
    assert dlkm["flash_partitions"] == ["vendor_dlkm"]


# ---------------------------------------------------------------------------
# P0 #2: SQLite IMMEDIATE isolation & explicit write transactions
# ---------------------------------------------------------------------------


class _DemoStore(SqliteStore):
    _REQUIRED_TABLES = frozenset({"items"})

    def _apply_schema(self, conn) -> None:
        conn.execute("CREATE TABLE IF NOT EXISTS items (id INTEGER PRIMARY KEY, val TEXT)")


def test_sqlite_write_connections_use_immediate_isolation(tmp_path: Path):
    db_path = tmp_path / "demo.sqlite3"
    conn = open_write_sqlite(db_path)
    try:
        assert conn.isolation_level == "IMMEDIATE"
    finally:
        conn.close()

    with connect_sqlite(db_path, immediate=True) as tx:
        assert tx.in_transaction is True
        tx.execute("CREATE TABLE IF NOT EXISTS t (x INT)")
        tx.execute("INSERT INTO t VALUES (1)")

    store = _DemoStore(tmp_path / "store.sqlite3")
    with store._write_transaction() as tx:
        assert tx.in_transaction is True
        tx.execute("INSERT INTO items (val) VALUES (?)", ("ok",))
    with store._transaction() as tx:
        row = tx.execute("SELECT val FROM items").fetchone()
        assert row["val"] == "ok"


def test_sqlite_transaction_immediate_idempotent_when_already_in_tx(tmp_path: Path):
    conn = open_write_sqlite(tmp_path / "idempotent.sqlite3")
    conn.execute("BEGIN IMMEDIATE")
    with sqlite_transaction(conn, immediate=True) as tx:
        tx.execute("CREATE TABLE IF NOT EXISTS k (v INT)")
        tx.execute("INSERT INTO k VALUES (42)")


# ---------------------------------------------------------------------------
# P1 #3: WebSocket zombie connection eviction
# ---------------------------------------------------------------------------


class _FakeSocket:
    def __init__(self, *, fail: bool = False):
        self.fail = fail
        self.sent: list[dict] = []

    async def send_json(self, message: dict) -> None:
        if self.fail:
            raise RuntimeError("broken pipe")
        self.sent.append(message)


@pytest.mark.asyncio
async def test_websocket_broadcast_evicts_dead_sockets():
    healthy = _FakeSocket(fail=False)
    zombie = _FakeSocket(fail=True)
    state = SimpleNamespace(
        websocket_connections_lock=threading.Lock(),
        websocket_connections={"u1": {healthy, zombie}, "u2": {zombie}},
    )
    await send_to_owner(state, "u1", {"event": "ping"})
    assert healthy.sent == [{"event": "ping"}]
    assert state.websocket_connections["u1"] == {healthy}

    await send_public(state, {"event": "broadcast"})
    assert healthy.sent == [{"event": "ping"}, {"event": "broadcast"}]
    assert "u2" not in state.websocket_connections


# ---------------------------------------------------------------------------
# P1 #4 & #5: Serial exclusive lock, framing params, decoder reset, buffered log
# ---------------------------------------------------------------------------


def test_serial_binding_framing_and_flow_control_persistence(tmp_path: Path):
    store = BindingStore(tmp_path / "bindings.json")
    saved = store.upsert(
        "usb-ftdi-01",
        {
            "device_id": "RK3588",
            "worker_id": "w1",
            "baudrate": 115200,
            "bytesize": 7,
            "parity": "E",
            "stopbits": 2,
            "rtscts": True,
            "xonxoff": False,
        },
    )
    assert saved["bytesize"] == 7
    assert saved["parity"] == "E"
    assert saved["stopbits"] == 2
    assert saved["rtscts"] is True
    assert saved["xonxoff"] is False

    with pytest.raises(ValueError):
        store.upsert("usb-ftdi-01", {"parity": "Z"})
    with pytest.raises(ValueError):
        store.upsert("usb-ftdi-01", {"bytesize": 9})
    with pytest.raises(ValueError):
        store.upsert("usb-ftdi-01", {"stopbits": 3})


def test_serial_open_passes_exclusive_resets_decoder_and_buffers_log(tmp_path: Path):
    captured_kwargs: dict = {}

    def _fake_serial(**kwargs):
        captured_kwargs.update(kwargs)
        return SimpleNamespace(close=lambda: None)

    svc = SerialConsoleService(tmp_path / "serial", serial_factory=_fake_serial)
    binding = svc.store.upsert(
        "port-1",
        {"device_id": "D1", "worker_id": "w1", "baudrate": 1_500_000, "rtscts": True},
    )
    svc._open_serial_handle(_fake_serial, "/dev/ttyUSB0", binding)
    assert captured_kwargs["exclusive"] is True
    assert captured_kwargs["rtscts"] is True
    assert captured_kwargs["bytesize"] == 8
    assert captured_kwargs["parity"] == "N"

    runtime = svc._runtime("port-1")
    # Feed incomplete 3-byte UTF-8 sequence, then close handle -> decoder resets.
    assert runtime.decoder.decode(b"\xe4\xb8") == ""
    svc._close_handle(runtime)
    assert runtime.decoder.decode(b"A") == "A"

    # Buffered persistent log stream reused across chunks.
    svc._append_log("port-1", runtime, b"line1\n")
    first_stream = runtime.log_stream
    assert first_stream is not None
    svc._append_log("port-1", runtime, b"line2\n")
    assert runtime.log_stream is first_stream
    log_out = svc.read_log("port-1", tail=10)
    assert "line1\nline2\n" in log_out["content"]
    svc._close_log_stream(runtime)
    assert runtime.log_stream is None


def test_serial_break_and_control_lines(tmp_path: Path, monkeypatch):
    from features.devices.serial import access as serial_access

    monkeypatch.setattr(serial_access, "writer_claim_is_current", lambda _claim: True)
    svc = SerialConsoleService(tmp_path / "serial")
    svc.store.upsert("p1", {"device_id": "D1", "worker_id": "w1"})
    events: list[tuple[str, object]] = []
    handle = SimpleNamespace(
        dtr=False,
        rts=False,
        send_break=lambda duration=0.25: events.append(("break", duration)),
    )
    svc._runtime("p1").handle = handle

    dur = svc.send_break("p1", duration=0.5, claim=object())
    assert dur == 0.5
    assert events == [("break", 0.5)]

    res = svc.set_control_lines("p1", dtr=True, rts=False, claim=object())
    assert res == {"dtr": True, "rts": False}
    assert handle.dtr is True
    assert handle.rts is False


# ---------------------------------------------------------------------------
# P1 Performance: Named AnyIO bulkhead
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_in_bulkhead_isolates_with_named_limiter():
    limiter = get_bulkhead_limiter("test_bulkhead", limit=3)
    assert limiter.total_tokens == 3
    result = await run_in_bulkhead("test_bulkhead", lambda a, b: a + b, 2, 3, limit=3)
    assert result == 5


# ---------------------------------------------------------------------------
# P2: Persistent wake dedup, internal wake bridge, serial evidence & config
# ---------------------------------------------------------------------------


def test_convergence_wake_persists_history_and_invokes_internal_handler(tmp_path: Path):
    db_path = tmp_path / "wake.sqlite3"
    received: list[dict] = []

    d1 = ConvergenceWakeDispatcher(db_path=db_path)
    d1.register_internal_handler("butler", lambda payload: (received.append(payload) or {"ok": True}))
    session = {
        "id": "conv-99",
        "name": "CTS",
        "status": "awaiting_triage",
        "iteration_count": 1,
        "latest_run_id": "r1",
        "latest_report_id": "rep1",
    }
    first = d1.dispatch(session)
    assert first["dispatched"] is True
    assert len(received) == 1
    assert first["channels"][0]["channel"] == "internal:butler"

    # Simulate Controller restart with a fresh dispatcher reading the same SQLite DB.
    d2 = ConvergenceWakeDispatcher(db_path=db_path)
    d2.register_internal_handler("butler", lambda payload: (received.append(payload) or {"ok": True}))
    second = d2.dispatch(session)
    assert second["dispatched"] is False
    assert second["reason"] == "duplicate_transition"
    assert len(received) == 1


def test_convergence_evidence_attaches_serial_tail_via_foundation_port():
    register_serial_tail_provider(
        lambda dev, tail: {"port_key": "ttyUSB0", "device_id": dev, "content": "Kernel panic", "lines": 1}
    )
    try:
        ev = extract_log_evidence({"device_id": "RK3588-01"}, clusters=[])
        assert ev["has_serial_log"] is True
        assert ev["serial_tail"]["content"] == "Kernel panic"
    finally:
        register_serial_tail_provider(None)


def test_uvicorn_flags_and_assistant_defaults():
    assert "--ws-per-message-deflate" in _inject_default_ws_flags(["uvicorn", "app:app"])
    assert _inject_default_ws_flags(["uvicorn", "app:app", "--ws", "websockets-sansio"]) == [
        "uvicorn",
        "app:app",
        "--ws",
        "websockets-sansio",
    ]
    assert project_agent.MAX_ROUNDS >= 16
    assert project_agent.CONTEXT_BUDGET_BYTES >= 120_000


# ---------------------------------------------------------------------------
# Step 1: Convergence Assistant Inbox
# ---------------------------------------------------------------------------


def test_assistant_convergence_inbox_records_lists_and_acknowledges(tmp_path: Path):
    from features.assistant.convergence_inbox import (
        acknowledge_convergence_wake,
        list_pending_convergence_wakes,
        record_convergence_wake,
    )

    db_path = tmp_path / "inbox.sqlite3"
    recorded = record_convergence_wake(
        {
            "event": "convergence_needs_attention",
            "session_id": "conv-inbox-1",
            "status": "awaiting_triage",
            "iteration_count": 2,
        },
        db_path=db_path,
    )
    assert recorded["ok"] is True
    pending = list_pending_convergence_wakes(db_path=db_path)
    assert len(pending) == 1
    assert pending[0]["session_id"] == "conv-inbox-1"
    assert pending[0]["iteration_count"] == 2

    assert acknowledge_convergence_wake("conv-inbox-1", db_path=db_path) is True
    assert list_pending_convergence_wakes(db_path=db_path) == []


# ---------------------------------------------------------------------------
# Step 2A: Native AI Runtime Fallback & Durable SQLite Checkpoints
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_native_runtime_fallback_opt_in_and_turn_execution(tmp_path: Path, monkeypatch):
    from features.assistant import native_runtime
    from foundation.ai import GatewayResponse

    providers = {
        "local_vllm": {
            "base_url": "http://127.0.0.1:8000/v1",
            "model": "qwen3-32b",
            "auth_required": False,
        }
    }
    monkeypatch.setattr(native_runtime, "default_runtime_db_path", lambda: tmp_path / "rt.sqlite3")
    monkeypatch.setattr(native_runtime, "provider_catalog", lambda: (["local_vllm"], providers))
    monkeypatch.setenv("GMS_ASSISTANT_NATIVE_FALLBACK", "0")
    assert native_runtime.native_available() is False

    monkeypatch.setenv("GMS_ASSISTANT_NATIVE_FALLBACK", "1")
    assert native_runtime.native_available() is True

    class _FakeGateway:
        def complete(self, _req):
            return GatewayResponse(
                success=True,
                status="completed",
                text='{"type":"answer","answer":"原生推理正常"}',
            )

    monkeypatch.setattr(native_runtime, "get_model_gateway", lambda: _FakeGateway())
    result = await native_runtime.run_native_turn("检查设备状态", context='{"tools":{}}')
    assert result.ok is True
    assert "原生推理正常" in result.text
    assert result.session_id.startswith("native-")
    native_runtime.clear_native_session(result.session_id)


def test_planning_checkpoint_persists_across_memory_reset(tmp_path: Path, monkeypatch):
    from features.assistant import planning_recovery as recovery

    monkeypatch.setattr(
        recovery,
        "_checkpoint_db_path",
        lambda: tmp_path / "assistant_checkpoints.sqlite3",
    )
    session = {
        "session_id": "sess-persist-1",
        "owner_id": "alice",
        "workspace_context": {"page": "devices"},
        "steps": [],
        "messages": [],
    }
    state = recovery.PlanningState(
        message="查询设备状态",
        observations=[{"tool": "devices_list", "ok": True}],
        rounds=2,
        successful_retrievals={"devices_list"},
    )
    retry_id = recovery._checkpoint(session, state)
    # Simulate process restart by clearing in-memory cache.
    recovery._checkpoints.clear()

    restored = recovery.restore(session, retry_id)
    assert restored.message == "查询设备状态"
    assert restored.rounds == 2
    assert restored.successful_retrievals == {"devices_list"}
    assert restored.observations == [{"tool": "devices_list", "ok": True}]


# ---------------------------------------------------------------------------
# Step 2B: Serial Console WS ACK Watermark Flow Control
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_serial_flow_controller_pauses_at_high_watermark_and_resumes_on_ack():
    from features.devices.serial.api import _SerialFlowController

    flow = _SerialFlowController(high_watermark=1024, low_watermark=512, ack_timeout=0.2)
    flow.record_sent(1200)
    assert flow.unacked_bytes == 1200
    assert not flow._resume_event.is_set()

    async def _ack_later():
        await asyncio.sleep(0.02)
        flow.record_ack(800)

    ack_task = asyncio.create_task(_ack_later())
    await flow.wait_if_paused()
    await ack_task
    assert flow.unacked_bytes == 400
    assert flow._resume_event.is_set()


# ---------------------------------------------------------------------------
# Step 3: Remote Worker Distributed Serial Console
# ---------------------------------------------------------------------------


def test_worker_serial_console_validates_paths_and_executes_actions(monkeypatch):
    from features.cluster.state_machine import HOST_COMMANDS
    from worker import serial_console

    assert "serial_console" in HOST_COMMANDS

    with pytest.raises(ValueError, match="不支持的串口设备路径"):
        serial_console.execute_serial_console_action(
            {"action": "write", "device_path": "/etc/passwd", "data": "x"}
        )

    events: list[tuple[str, object]] = []

    class _FakeSerial:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.dtr = False
            self.rts = False

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def write(self, data: bytes) -> int:
            events.append(("write", data, self.kwargs["exclusive"]))
            return len(data)

        def flush(self) -> None:
            events.append(("flush", True))

        def send_break(self, duration: float = 0.25) -> None:
            events.append(("break", duration))

    monkeypatch.setattr(serial_console, "serial", SimpleNamespace(Serial=_FakeSerial))
    monkeypatch.setattr(serial_console.os.path, "realpath", lambda p: p)

    write_res = serial_console.execute_serial_console_action(
        {"action": "write", "device_path": "/dev/ttyUSB0", "data": "ls", "append_newline": True}
    )
    assert write_res["written"] == 4
    assert events[0] == ("write", b"ls\r\n", True)

    break_res = serial_console.execute_serial_console_action(
        {"action": "send_break", "device_path": "/dev/ttyUSB0", "duration": 0.4}
    )
    assert break_res["duration"] == 0.4

    ctrl_res = serial_console.execute_serial_console_action(
        {"action": "set_control_lines", "device_path": "/dev/ttyUSB0", "dtr": True, "rts": False}
    )
    assert ctrl_res["dtr"] is True
    assert ctrl_res["rts"] is False


@pytest.mark.asyncio
async def test_controller_remote_serial_proxy_dispatches_worker_command(monkeypatch):
    from features.devices.serial import api as serial_api

    dispatched: list[tuple[str, str, dict, float]] = []

    async def _fake_run_worker_command(worker_id, command_type, payload, timeout=10, *, actor_id=""):
        dispatched.append((worker_id, command_type, payload, timeout))
        return {"ports": [{"port_key": "abc", "device_path": "/dev/ttyUSB0"}], "count": 1}

    monkeypatch.setattr(serial_api, "run_worker_command", _fake_run_worker_command)
    fake_request = SimpleNamespace(
        state=SimpleNamespace(current_user=None), headers={}, cookies={}
    )
    result = await serial_api._dispatch_remote_serial(fake_request, "worker-2", "list_ports", {})
    assert result["worker_id"] == "worker-2"
    assert result["count"] == 1
    assert dispatched == [("worker-2", "serial_console", {"action": "list_ports"}, 10.0)]


def test_transfer_store_sweep_stale_detailed_dry_run_and_freed_bytes(tmp_path: Path):
    import os
    import time

    from foundation.transfer.store import TransferStore

    store = TransferStore(tmp_path / "transfers")
    stale_dir = store.sessions_dir / "tx-stale-1"
    stale_dir.mkdir(parents=True)
    payload_file = stale_dir / "part.bin"
    payload_file.write_bytes(b"x" * 1024)
    old_ts = time.time() - 7200
    (stale_dir / "meta.json").write_text(
        f'{{"updated_at": {old_ts}, "sha256": ""}}', encoding="utf-8"
    )
    os.utime(stale_dir, (old_ts, old_ts))

    preview = store.sweep_stale_detailed(max_age_seconds=60, dry_run=True)
    assert preview["removed_sessions"] == 1
    assert preview["freed_bytes"] >= 1024
    assert stale_dir.exists()

    actual = store.sweep_stale_detailed(max_age_seconds=60, dry_run=False)
    assert actual["removed_sessions"] == 1
    assert actual["freed_bytes"] == preview["freed_bytes"]
    assert not stale_dir.exists()


def test_worker_flush_log_events_preserves_utf8_boundary_without_newlines(
    tmp_path: Path, monkeypatch
):
    from worker.app import WorkerAgent

    monkeypatch.setenv("GMS_WORKER_LOG_BATCH_CHARS", "4096")
    # 1365 * 3 = 4095 bytes; plus 2 more 3-byte chars => 4101 bytes, splitting mid-char at 4096.
    text = "中" * 1367
    work_dir = tmp_path / "job1"
    work_dir.mkdir()
    (work_dir / "stdout.log").write_bytes(text.encode("utf-8"))

    sent: list[dict] = []
    agent = WorkerAgent.__new__(WorkerAgent)
    agent.config = SimpleNamespace(worker_id="w-1")
    agent.client = SimpleNamespace(
        events=lambda _job_id, _attempt_id, batch: sent.extend(batch) or {"inserted": len(batch)}
    )
    row = {"job_id": "j-1", "attempt_id": "a-1", "work_dir": str(work_dir)}
    offsets = {"stdout.log": 0, "stderr.log": 0}
    seq = agent._drain_log_events(row, offsets, 0)
    assert seq >= 2
    reconstructed = "".join(ev["message"] for ev in sent)
    assert "\ufffd" not in reconstructed
    assert reconstructed == text
