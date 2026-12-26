from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from foundation.net.outbound import ResolvedOutboundTarget
from worker.app import WorkerAgent
from worker.client import ControllerClient
from worker.config import WorkerConfig


def _client() -> ControllerClient:
    config = WorkerConfig(
        worker_id="worker 246",
        controller_url="https://controller",
        token="token",
    )
    return ControllerClient(config)


def _json_response(payload: bytes) -> MagicMock:
    response = MagicMock()
    response.read.return_value = payload
    response.__enter__.return_value = response
    response.__exit__.return_value = False
    return response


@pytest.fixture(autouse=True)
def pinned_controller():
    with patch("worker.client.resolve_outbound_target") as resolve:
        resolve.side_effect = lambda url, **_: ResolvedOutboundTarget(url, "controller", 443, ("10.0.0.3",))
        yield resolve


def test_heartbeat_quotes_worker_id_in_cluster_url():
    client = _client()
    with patch(
        "worker.client.open_outbound",
        return_value=_json_response(b"{}"),
    ) as opened:
        client.heartbeat({"devices": []})

    assert opened.call_args.args[0].full_url == (
        "https://controller/api/cluster/workers/worker%20246/heartbeat"
    )


def test_poll_quotes_worker_id_in_cluster_url():
    client = _client()
    with patch(
        "worker.client.open_outbound",
        return_value=_json_response(b'{"commands": []}'),
    ) as opened:
        assert client.poll() == []

    assert opened.call_args.args[0].full_url == (
        "https://controller/api/cluster/workers/worker%20246/commands/poll"
    )


def test_ack_quotes_worker_and_command_ids_in_cluster_url():
    client = _client()
    with patch(
        "worker.client.open_outbound",
        return_value=_json_response(b"{}"),
    ) as opened:
        client.ack("cmd 7/failed", "failed", error="boom")

    assert opened.call_args.args[0].full_url == (
        "https://controller/api/cluster/workers/worker%20246/"
        "commands/cmd%207%2Ffailed/ack"
    )


def test_command_events_keep_fencing_headers_and_controller_tls(pinned_controller):
    client = _client()
    client.session_id = "worker-session"
    client.connection_generation = 3
    with patch("worker.client.open_outbound", return_value=_json_response(b"{}")) as opened:
        client.command_events("cmd", [{"message": "ready"}])

    request, target = opened.call_args.args
    headers = {key.lower(): value for key, value in request.header_items()}
    assert headers["authorization"] == "Bearer token"
    assert headers["x-gms-worker-id"] == "worker 246"
    assert headers["x-gms-worker-session"] == "worker-session"
    assert headers["x-gms-worker-generation"] == "3"
    assert target.addresses == ("10.0.0.3",)
    assert opened.call_args.kwargs == {"timeout": 5, "context": client.ssl_context}
    pinned_controller.assert_called_once_with(request.full_url, allowed_private_hosts={"controller"})


def test_events_chunks_batches_at_200_limit(pinned_controller):
    client = _client()
    sent_sizes: list[int] = []

    def fake_open(request, _target, **_kwargs):
        payload = json.loads(request.data.decode("utf-8"))
        sent_sizes.append(len(payload["events"]))
        return _json_response(json.dumps({"success": True, "inserted": len(payload["events"])}).encode())

    events = [{"sequence": i, "message": f"line-{i}"} for i in range(450)]
    with patch("worker.client.open_outbound", side_effect=fake_open):
        result = client.events("job-1", "att-1", events)

    assert sent_sizes == [200, 200, 50]
    assert result["inserted"] == 450


def test_flush_log_events_splits_overlong_lines_at_4096_chars(tmp_path):
    app = object.__new__(WorkerAgent)
    app.config = WorkerConfig(worker_id="worker-1", controller_url="https://controller", token="tok")
    captured: list[dict] = []
    app.client = MagicMock()
    app.client.events.side_effect = lambda _j, _a, batch: captured.extend(batch) or {"success": True, "inserted": len(batch)}

    long_line = "A" * 9000
    (tmp_path / "stdout.log").write_text(long_line + "\n", encoding="utf-8")
    row = {"job_id": "job-1", "attempt_id": "att-1", "work_dir": str(tmp_path)}
    offsets = {"stdout.log": 0, "stderr.log": 0}

    next_seq = app._flush_log_events(row, offsets, 0)

    assert next_seq == 3
    assert [len(item["message"]) for item in captured] == [4096, 4096, 808]
    assert "".join(item["message"] for item in captured) == long_line


def test_drain_log_events_loops_until_eof_across_multiple_batches(tmp_path, monkeypatch):
    monkeypatch.setenv("GMS_WORKER_LOG_BATCH_CHARS", "4096")
    app = object.__new__(WorkerAgent)
    app.config = WorkerConfig(worker_id="worker-1", controller_url="https://controller", token="tok")
    batches: list[int] = []
    messages: list[str] = []

    def fake_events(_j, _a, batch):
        batches.append(len(batch))
        messages.extend(item["message"] for item in batch)
        return {"success": True, "inserted": len(batch)}

    app.client = MagicMock()
    app.client.events.side_effect = fake_events

    lines = [f"12-24 10:10:00 I/ModuleListener: module-{i:04d} PASSED {'x' * 40}" for i in range(180)]
    lines.extend([
        "=============== Summary ===============",
        "1107/1107 modules completed",
        "=============== Result/Log Location ===============",
    ])
    stdout_path = tmp_path / "stdout.log"
    stdout_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    row = {"job_id": "job-2", "attempt_id": "att-2", "work_dir": str(tmp_path)}
    offsets = {"stdout.log": 0, "stderr.log": 0}

    next_seq = app._drain_log_events(row, offsets, 0)

    assert len(batches) >= 3
    assert next_seq == len(lines)
    assert offsets["stdout.log"] == stdout_path.stat().st_size
    assert messages[-3:] == [
        "=============== Summary ===============",
        "1107/1107 modules completed",
        "=============== Result/Log Location ===============",
    ]
