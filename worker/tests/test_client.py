from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from foundation.outbound import ResolvedOutboundTarget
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
