"""Worker runtime utility unit tests: evidence, networking, preparation, schema, data root, and event uploader."""

from __future__ import annotations

import hashlib
import multiprocessing
import threading
import time
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest

from foundation.net.networking import parse_vpn_connection_names
from worker.command_events import CommandEventUploader
from worker.config import WorkerConfig, _default_worker_data_root
from worker.failure_evidence import collect_failure_evidence
from worker.runtime import WorkerRuntime


def _snapshot_writer(serial: str, device_dir: Path) -> list[Path]:
    path = device_dir / "snapshot_getprop.txt"
    path.write_text("prop", encoding="utf-8")
    return [path]


def test_collect_failure_evidence_sanitizes_serial_into_safe_directory(tmp_path):
    """serial 不得信任为路径段："../" 或绝对路径会写出 work_dir 之外。"""
    work_dir = tmp_path / "job-1"
    uploaded = []
    serials = ["../escape", "hub-prefix:ABC-1", "normal-1"]

    with patch(
        "worker.failure_evidence._device_snapshot",
        side_effect=_snapshot_writer,
    ), patch(
        "worker.failure_evidence._logcat_window_files", return_value=[]
    ):
        result = collect_failure_evidence(
            "job-1", "attempt-1", serials, work_dir,
            lambda *args: uploaded.append(args), lambda action: action(),
        )

    evidence_root = work_dir / "failure-evidence"
    # 目录名 = 消毒后的 serial 标签 + serial 内容摘要；不含任何路径分隔符
    # 或 ".." 段，取证文件全部落在 work_dir 之内。
    expected = {
        f"device-___escape-{hashlib.sha256(b'../escape').hexdigest()[:12]}",
        (
            "device-hub-prefix_ABC-1-"
            f"{hashlib.sha256(b'hub-prefix:ABC-1').hexdigest()[:12]}"
        ),
        f"device-normal-1-{hashlib.sha256(b'normal-1').hexdigest()[:12]}",
    }
    assert {path.name for path in evidence_root.iterdir()} == expected
    assert all("/" not in name and ".." not in name for name in expected)
    assert not (tmp_path / "escape").exists()
    assert result
    assert all(
        Path(item["path"]).is_relative_to(evidence_root) for item in result
    )
    assert len(uploaded) == len(serials)
    assert len({args[2].name for args in uploaded}) == len(serials)
    assert all(item["artifact_filename"] == Path(item["path"]).name for item in result)


def test_failed_upload_is_not_reported_as_uploaded(tmp_path):
    def fail(*args):
        raise OSError("upload failed")

    with patch("worker.failure_evidence._device_snapshot", side_effect=_snapshot_writer), patch(
        "worker.failure_evidence._logcat_window_files", return_value=[]
    ):
        assert collect_failure_evidence(
            "job", "attempt", ["serial"], tmp_path, fail, lambda action: action()
        ) == []


def test_vpn_parser_handles_nmcli_escaping_and_active_state():
    output = "\n".join([r"a\:b:vpn:activated", r"a\\b:vpn", "tailscale:tun:activated"])
    assert parse_vpn_connection_names(output) == ["a:b", r"a\b"]


def _runtime_and_command(tmp_path, monkeypatch):
    suites = tmp_path / "suites" / "GMS-Suite"
    suites.mkdir(parents=True)
    script = suites / "run_GMS_Test_Auto.sh"
    script.write_text("#!/bin/sh\nexit 0\n")
    runtime = WorkerRuntime(WorkerConfig(worker_id="w", controller_url="https://controller", token="test",
                                         data_root=tmp_path / "runtime", suite_roots=[suites]))
    monkeypatch.setattr(runtime, "_ensure_test_script", lambda _: None)
    monkeypatch.setattr(runtime, "_validate_requested_module", lambda _: None)
    monkeypatch.setattr("worker.runtime.open_process_group", lambda *_a, **_kw: pytest.fail("must not launch"))
    command = {"id": "command", "job_id": "job", "attempt_id": "attempt", "payload": {
        "devices": ["w:SERIAL"], "execution_spec": {"test_type": "cts", "suite_path": str(suites / "android-cts" / "tools"),
                                                    "devices": ["SERIAL"], "preparations": ["wifi_on"]}}}
    return runtime, command


def test_failed_preparation_is_reportable_without_starting_tradefed(tmp_path, monkeypatch):
    runtime, command = _runtime_and_command(tmp_path, monkeypatch)

    def prepare(_spec, log):
        log.write('[GMS_PREP] {"action":"wifi_on","device":"SERIAL","state":"failed"}\n')
        raise ValueError("preparation failed")

    monkeypatch.setattr("worker.runtime.prepare_test_devices", prepare)
    with pytest.raises(ValueError, match="preparation failed"):
        runtime.start_process(command)
    events = runtime.preparation_failure_events(command)
    assert events[0]["payload"]["progress"]["state"] == "failed"
    assert events[0]["event_type"] == "module_progress"


def test_preparation_rejects_device_outside_job_fence(tmp_path, monkeypatch):
    runtime, command = _runtime_and_command(tmp_path, monkeypatch)
    command["payload"]["devices"] = ["w:OTHER"]
    monkeypatch.setattr("worker.runtime.prepare_test_devices", lambda *_: pytest.fail("outside fence"))
    with pytest.raises(ValueError, match="fenced job devices"):
        runtime.start_process(command)
    assert runtime.preparation_failure_events(command) == []


def _schema_config(root):
    return WorkerConfig(worker_id="test", controller_url="https://controller.invalid",
                        token="synthetic-test-token", data_root=root)


def initialized_columns(root):
    runtime = WorkerRuntime(_schema_config(root))
    with closing(runtime.connect()) as conn:
        return {table: {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
                for table in ("commands", "jobs", "usbip_assignments")}


def test_worker_initializes_full_schema_and_stamps_user_version(tmp_path):
    runtime = WorkerRuntime(_schema_config(tmp_path))
    with closing(runtime.connect()) as conn:
        assert "operation_id" in {row[1] for row in conn.execute("PRAGMA table_info(jobs)")}
        assert "controller_synced" in {row[1] for row in conn.execute("PRAGMA table_info(commands)")}
        assert "generation" in {row[1] for row in conn.execute("PRAGMA table_info(usbip_assignments)")}
        assert conn.execute("PRAGMA user_version").fetchone()[0] == runtime._SCHEMA_VERSION


def test_concurrent_processes_initialize_worker_database(tmp_path):
    with ProcessPoolExecutor(max_workers=3, mp_context=multiprocessing.get_context("spawn")) as pool:
        results = list(pool.map(initialized_columns, [tmp_path] * 3))
    assert all("operation_id" in result["jobs"] and "controller_synced" in result["commands"]
               and "generation" in result["usbip_assignments"] for result in results)


def test_default_data_root_stays_inside_the_controller_data_tree(monkeypatch):
    """同机 Worker 默认落盘必须在 Controller 的 data 树内。"""
    monkeypatch.delenv("GMS_WORKER_DATA_ROOT", raising=False)
    root = _default_worker_data_root()
    assert root.name == "worker"
    assert root.parent.name == "data"


def test_default_data_root_honours_explicit_override(monkeypatch, tmp_path):
    """远程部署仍可通过环境变量指定自己的目录。"""
    monkeypatch.setenv("GMS_WORKER_DATA_ROOT", str(tmp_path / "remote-worker"))
    assert _default_worker_data_root() == tmp_path / "remote-worker"


def test_loaded_config_uses_the_shared_data_root_by_default(monkeypatch, tmp_path):
    """配置文件未写 data_root 时，加载结果与默认落点一致。"""
    monkeypatch.delenv("GMS_WORKER_DATA_ROOT", raising=False)
    config_file = tmp_path / "config.json"
    config_file.write_text(
        '{"worker_id": "w1", "controller_url": "https://controller.example.com:5001"}',
        encoding="utf-8",
    )
    token_file = tmp_path / "token"
    token_file.write_text("token-value\n", encoding="utf-8")
    token_file.chmod(0o600)
    monkeypatch.setenv("GMS_WORKER_CONFIG", str(config_file))

    with pytest.raises(RuntimeError):
        # Controller URL without a token must fail closed rather than fall back.
        WorkerConfig.load()

    monkeypatch.setenv("GMS_WORKER_TOKEN", "token-value")
    config = WorkerConfig.load()
    assert Path(config.data_root) == _default_worker_data_root()
    assert config.data_root.name == "worker"


def _uploaded_done(_uploader):
    return True


def test_submit_after_flush_drops_and_counts():
    """flush() 之后迟到的 submit 不再无限滞留队列，计入 dropped。"""
    uploaded: list[list[dict]] = []
    uploader = CommandEventUploader(
        lambda batch: uploaded.append(batch), batch_size=10)
    uploader.submit({"sequence": 0})
    uploader.flush(timeout=5)
    assert uploaded, "flush 前提交的事件应已上传"

    uploader.submit({"sequence": 1})
    assert uploader._dropped == 1
    assert uploader._queue.empty()


def test_flush_waits_for_inflight_batch():
    """HTTP 慢时 flush 等待 in-flight batch ACK，不提前返回。"""
    release = {"go": False}

    def slow_upload(batch):
        deadline = time.monotonic() + 5
        while not release["go"] and time.monotonic() < deadline:
            time.sleep(0.02)

    uploader = CommandEventUploader(slow_upload, batch_size=10)
    uploader.submit({"sequence": 0})
    time.sleep(0.3)  # 让 uploader dequeue 并进入 in-flight
    assert not uploader._inflight.wait_zero(0)

    result = {}
    t = threading.Thread(target=lambda: result.setdefault(
        "done", (uploader.flush(timeout=5), _uploaded_done(uploader))))
    t.start()
    time.sleep(0.5)
    assert t.is_alive(), "in-flight 未 ACK 时 flush 必须继续等待"
    release["go"] = True
    t.join(timeout=6)
    assert not t.is_alive()
    assert uploader._inflight.wait_zero(0)


def test_flush_timeout_final_upload_attempt():
    """flush 超时放弃后，uploader 对 pending batch 做最后一次投递。"""
    attempts = {"n": 0}

    def flaky_upload(batch):
        attempts["n"] += 1
        if attempts["n"] < 2:
            raise RuntimeError("transient")
        # 第二次（flush 触发的 final attempt）成功

    uploader = CommandEventUploader(flaky_upload, batch_size=10)
    uploader.submit({"sequence": 0})
    # 第一次上传失败进入 backoff；flush 把超时压到 0.2s 并触发 final attempt
    uploader.flush(timeout=0.2)
    assert attempts["n"] >= 2
    assert uploader._dropped == 0


def test_flush_timeout_drops_after_final_failure():
    """final attempt 仍失败时事件计入 dropped，不静默消失。"""
    attempts = {"n": 0}

    def always_fail(batch):
        attempts["n"] += 1
        raise RuntimeError("down")

    uploader = CommandEventUploader(always_fail, batch_size=10)
    uploader.submit({"sequence": 0})
    uploader.flush(timeout=0.2)
    assert attempts["n"] >= 2
    assert uploader._dropped == 1
