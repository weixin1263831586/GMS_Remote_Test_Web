"""Jenkins artifact downloads stay on the configured origin, stay pinned, and track progress safely."""

import json
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlparse

import pytest

from features.automation.artifacts import (
    artifact_download_progress,
    artifact_progress_callback,
    open_jenkins_artifact,
)
from features.automation.execution_fence import issue_fence
from features.automation.executor_contract import StubAutomationExecutor
from features.automation.models import AutomationRunCreateRequest
from features.automation.orchestrator import AutomationOrchestrator
from features.automation.repository import AutomationStore
from features.automation.telemetry import run_progress


class _Stream:
    """Minimal http.client-shaped response returned by the pinned transport."""

    def __init__(self, status=200, headers=None, body=b""):
        self.status = status
        self.headers = headers or {}
        self._body = body
        self.closed = False

    def read(self, size=-1):
        if size is None or size < 0:
            chunk, self._body = self._body, b""
            return chunk
        chunk, self._body = self._body[:size], self._body[size:]
        return chunk

    def close(self):
        self.closed = True


def _target(url, allowed_private_hosts=None):
    parsed = urlparse(url)
    return SimpleNamespace(
        url=url,
        hostname=parsed.hostname or "",
        port=parsed.port or 443,
        addresses=("203.0.113.10",),
    )


def _open(url, configured_url="https://jenkins.example", responses=()):
    """Call open_jenkins_artifact with the pinned transport stubbed out."""

    calls = []
    queue = list(responses)

    def fake_open(request, target, *, timeout=60, connect_timeout=None, context=None):
        calls.append({"request": request, "target": target, "timeout": timeout,
                      "connect_timeout": connect_timeout, "context": context})
        item = queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    with (
        patch("features.automation.artifacts.resolve_outbound_target", side_effect=_target),
        patch("features.automation.artifacts.open_outbound", fake_open),
    ):
        response = open_jenkins_artifact(
            url,
            configured_url=configured_url,
            auth=("user", "token"),
            verify=True,
        )
    return response, calls


def _http_error(status, location=None):
    headers = {"Location": location} if location else {}
    return HTTPError(
        "https://jenkins.example/job/a/artifact/update.img",
        status,
        "redirect",
        headers,
        None,
    )


def test_cross_origin_redirect_is_not_contacted():
    with pytest.raises(ValueError, match="outside its configured origin"):
        _open(
            "https://jenkins.example/job/a/artifact/update.img",
            responses=[_Stream(302, {"Location": "http://169.254.169.254/latest/meta-data"})],
        )


def test_redirect_reported_as_http_error_is_followed_with_auth():
    response, calls = _open(
        "https://jenkins.example/job/a/alias",
        responses=[_http_error(302, "/job/a/artifact/update.img"), _Stream(200, {"Content-Length": "4"}, b"data")],
    )

    assert [call["request"].full_url for call in calls] == [
        "https://jenkins.example/job/a/alias",
        "https://jenkins.example/job/a/artifact/update.img",
    ]
    assert calls[1]["request"].get_header("Authorization") == "Basic dXNlcjp0b2tlbg=="
    assert b"".join(response.iter_content(chunk_size=2)) == b"data"
    response.close()


def test_redirect_without_location_is_rejected():
    with pytest.raises(ValueError, match="missing a location"):
        _open(
            "https://jenkins.example/job/a/alias",
            responses=[_Stream(302, {})],
        )


def test_redirect_chain_is_bounded():
    responses = [_Stream(302, {"Location": "/job/a/alias"}) for _ in range(10)]

    with pytest.raises(ValueError, match="redirect limit exceeded"):
        _open("https://jenkins.example/job/a/alias", responses=responses)


def test_transport_error_status_is_reported_by_raise_for_status():
    response, _calls = _open(
        "https://jenkins.example/job/a/artifact/update.img",
        responses=[_Stream(500)],
    )

    assert response.status_code == 500
    with pytest.raises(ValueError, match="HTTP 500"):
        response.raise_for_status()
    response.close()


def test_configured_jenkins_host_is_authorized_and_timeouts_are_split():
    response, calls = _open(
        "https://jenkins.example/job/a/artifact/update.img",
        responses=[_Stream(200, {"Content-Length": "4"}, b"data")],
    )

    assert calls[0]["connect_timeout"] == 20
    assert calls[0]["timeout"] == 3600
    assert response.status_code == 200
    response.close()


@pytest.mark.parametrize("url", [
    "https://other.example/jenkins/artifact/update.img",
    "https://user:pass@jenkins.example/jenkins/artifact/update.img",
    "http://jenkins.example/jenkins/artifact/update.img",
    "https://jenkins.example/other/artifact/update.img",
    "https://jenkins.example/jenkins/%2e%2e/other/update.img",
])
def test_initial_artifact_url_is_validated_before_credentials_are_sent(url):
    with (
        patch("features.automation.artifacts.resolve_outbound_target") as resolve,
        patch("features.automation.artifacts.open_outbound") as opener,
        pytest.raises(ValueError, match="outside"),
    ):
        open_jenkins_artifact(url, configured_url="https://jenkins.example/jenkins",
                              auth=("user", "token"), verify=True)
    resolve.assert_not_called()
    opener.assert_not_called()


def test_redirect_cannot_leave_configured_jenkins_context():
    with pytest.raises(ValueError, match="configured Jenkins path"):
        _open(
            "https://jenkins.example/jenkins/alias",
            configured_url="https://jenkins.example/jenkins",
            responses=[_Stream(302, {"Location": "/other/update.img"})],
        )


@pytest.fixture
def download_run(tmp_path):
    store = AutomationStore(tmp_path / "automation.sqlite3")
    request = AutomationRunCreateRequest(test_plan={"flash": {"firmware_share_id": "share-1"}})
    store.create_run(request.to_run_dict("ats_download"))
    orchestrator = AutomationOrchestrator(store, StubAutomationExecutor())
    assert orchestrator.advance_run("ats_download")["status"] == "artifact_fetching"
    return store, orchestrator


def counters(done):
    return {"downloaded_bytes": done, "total_bytes": 100, "bytes_per_second": 10, "elapsed_seconds": done / 10}


def test_download_stage_and_final_counters_survive_transition_and_list_projection(download_run):
    store, orchestrator = download_run

    def resolve(run, *, on_progress):
        assert store.get_run(run["id"])["current_stage"] == "artifact_fetching"
        on_progress(counters(0))
        on_progress(counters(100))
        live = run_progress(store.get_run(run["id"]), SimpleNamespace())
        assert live["available"] and live["artifact_download"]["percent"] == 100
        return {"success": True, "artifact_path": "/staged/update.img", "firmware_sha256": "digest"}

    orchestrator.executor.resolve_firmware_share = resolve
    result = orchestrator.advance_run("ats_download")
    assert result["status"] == "waiting_device"
    assert artifact_download_progress(result)["downloaded_bytes"] == 100
    assert json.loads(result["result_json"])["firmware_sha256"] == "digest"
    item = store.list_run_page()["items"][0]
    assert item["artifact_download"]["percent"] == 100
    assert "result_json" not in item and "artifact_progress_json" not in item


def test_callback_throttles_intermediate_writes_but_flushes_completion(download_run, monkeypatch):
    store, _orchestrator = download_run
    store.claim_run("ats_download", issue_fence)
    clock = iter([0, 0.1, 2.1, 2.2])
    # Replace only this module’s clock; patching time.monotonic itself also
    # changes the shared SQLite deadline and every other clock in the process.
    monkeypatch.setattr("features.automation.artifacts.time", SimpleNamespace(monotonic=lambda: next(clock)))
    report = artifact_progress_callback(store, "ats_download", store.get_run("ats_download")["lease_owner"])
    report(counters(0))
    report(counters(10))
    assert artifact_download_progress(store.get_run("ats_download"))["downloaded_bytes"] == 0
    report(counters(20))
    assert artifact_download_progress(store.get_run("ats_download"))["downloaded_bytes"] == 20
    report(counters(100))
    assert artifact_download_progress(store.get_run("ats_download"))["percent"] == 100


@pytest.mark.parametrize("lose_claim", [False, True])
@pytest.mark.parametrize("done", [10, 100])
def test_cancel_or_claim_loss_stops_progress_without_overwriting_new_state(download_run, lose_claim, done, monkeypatch):
    store, orchestrator = download_run
    monkeypatch.setattr("features.automation.artifacts.time", SimpleNamespace(monotonic=lambda: 0.0))

    def resolve(run, *, on_progress):
        on_progress(counters(0))
        if lose_claim:
            claim = run["lease_owner"]
            assert claim
            store.release_claim(run["id"], claim)
            assert store.claim_run(run["id"], issue_fence)
        else:
            store.update_run_if_status(
                run["id"], "artifact_fetching", expected_lease_owner=run["lease_owner"],
                status="cancelled",
            )
        with pytest.raises(RuntimeError, match="cancelled or claim lost"):
            on_progress(counters(done))
        return {"success": False, "error": "cancelled or claim lost"}

    orchestrator.executor.resolve_firmware_share = resolve
    result = orchestrator.advance_run("ats_download")
    assert result["status"] == ("artifact_fetching" if lose_claim else "cancelled")
    assert artifact_download_progress(result)["downloaded_bytes"] == 0


def test_progress_cas_rejects_a_stale_claim(download_run):
    store, _ = download_run
    assert store.claim_run("ats_download", issue_fence)
    _, applied = store.update_run_if_status(
        "ats_download", "artifact_fetching", expected_lease_owner="old-scheduler", result_json='{"stale":true}',
    )
    assert applied is False
    assert "stale" not in store.get_run("ats_download")["result_json"]


@pytest.mark.parametrize("value", [None, [], {"total_bytes": -1}, {
    "total_bytes": 100, "downloaded_bytes": 50, "bytes_per_second": float("nan"),
}])
def test_malformed_progress_is_unavailable(value):
    assert artifact_download_progress({"result_json": json.dumps({"artifact_download": value})}) == {}
