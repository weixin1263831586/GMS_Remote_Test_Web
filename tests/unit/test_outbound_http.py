import socket
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import pytest

from foundation.net.outbound import (
    ResolvedOutboundTarget,
    UnsafeOutboundURL,
    open_outbound,
    same_http_origin,
    validate_outbound_url,
)


def test_pinned_transport_uses_validated_ip_and_preserves_host(monkeypatch):
    hosts = []
    connects = []
    create_connection = socket.create_connection

    def track_connection(address, timeout, source_address):
        connected = create_connection(address, timeout, source_address)
        connects.append((address, timeout, connected))
        return connected

    monkeypatch.setattr(socket, "create_connection", track_connection)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hosts.append(self.headers["Host"])
            self.send_response(302 if self.path == "/redirect" else 200)
            self.send_header("Location", "http://127.0.0.1:1/escape")
            self.end_headers()
            self.wfile.write(b"pinned")

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f"http://unresolvable.invalid:{server.server_port}"
    target = ResolvedOutboundTarget(origin, "unresolvable.invalid", server.server_port, ("127.0.0.1",))
    try:
        with open_outbound(
            urllib.request.Request(origin + "/"), target, timeout=3, connect_timeout=1,
        ) as response:
            assert response.read() == b"pinned"
            [(address, connect_timeout, connected)] = connects
            assert address == ("127.0.0.1", server.server_port)
            assert connect_timeout == 1
            assert connected.gettimeout() == 3
        with pytest.raises(urllib.error.HTTPError) as error:
            open_outbound(urllib.request.Request(origin + "/redirect"), target)
        with error.value:
            assert error.value.code == 302
        assert hosts == [f"unresolvable.invalid:{server.server_port}"] * 2
        with pytest.raises(UnsafeOutboundURL):
            open_outbound(urllib.request.Request("http://other.invalid/"), target)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_outbound_url_rejects_private_resolution():
    with patch(
        "foundation.net.outbound.socket.getaddrinfo",
        return_value=[(2, 1, 6, "", ("127.0.0.1", 80))],
    ), pytest.raises(UnsafeOutboundURL):
        validate_outbound_url("http://attacker.example/report.zip")


def test_outbound_url_allows_exact_configured_private_host():
    assert validate_outbound_url(
        "https://redmine.internal:8443/attachments/1",
        allowed_private_hosts={"redmine.internal"},
    ).startswith("https://redmine.internal:8443/")


def test_same_origin_rejects_suffix_and_port_confusion():
    assert not same_http_origin(
        "https://redmine.example.com.attacker.invalid/file",
        "https://redmine.example.com",
    )
    assert not same_http_origin(
        "https://redmine.example.com:444/file",
        "https://redmine.example.com",
    )
    assert same_http_origin(
        "https://REDMINE.example.com/issues/1",
        "https://redmine.example.com",
    )
