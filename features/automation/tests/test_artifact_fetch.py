"""Jenkins artifact downloads stay on the configured origin and stay pinned."""

from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlparse

import pytest

from features.automation.artifacts import open_jenkins_artifact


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
