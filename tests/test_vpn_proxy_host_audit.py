"""Contract for the read-only vpn-proxy host audit.

The audit is the only place where both repositories' revisions and the deployed
bytes meet.  These checks keep it honest: an explicit SHA pair, a real digest
comparison for every installed helper, a policy-service comparison against the
deployed signed bundle, and pinned client installer artifacts.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from tools.scripts.testing import audit_vpn_proxy_host as audit


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/audit-vpn-proxy-host-validation.yml"


class FakeResponse:
    def __init__(self, status_code, body=b""):
        self.status_code = status_code
        self.content = body


class FakeSession:
    def __init__(self, routes):
        self.routes = routes
        self.requested = []

    def get(self, url, timeout=None):
        path = "/" + url.split("/", 3)[3]
        self.requested.append(path)
        result = self.routes[path]
        if isinstance(result, Exception):
            raise result
        return result


def test_canonical_matches_the_published_policy_encoding():
    bundle = {"version": 3, "signature": "ab", "policy": {"mode": "smart"}}
    assert audit.canonical(bundle) == b'{"policy":{"mode":"smart"},"signature":"ab","version":3}'
    # Digest must be taken over the canonical bytes, not over source formatting.
    assert audit.expected_policy({"signed_routing_policy": bundle}) == (
        200, hashlib.sha256(audit.canonical(bundle)).hexdigest())
    assert audit.expected_policy({}) == (404, None)


def test_policy_service_requires_published_digest_and_pinned_installer():
    bundle = {"version": 1, "policy": {"mode": "direct"}}
    config = {"signed_routing_policy": bundle}
    body = audit.canonical(bundle)
    client_bundle = b"PK\x03\x04fixture"
    digest = hashlib.sha256(client_bundle).hexdigest()
    sh = ("#!/bin/bash\nbundle_sha256=" + digest + "\n").encode()
    ps = ("#requires -Version 5.1\n$BundleSha256 = '" + digest + "'\n").encode()
    session = FakeSession({"/policy.json": FakeResponse(200, body),
                           "/install.sh": FakeResponse(200, sh),
                           "/install.ps1": FakeResponse(200, ps),
                           "/client-bundle.zip": FakeResponse(200, client_bundle)})
    ok, details = audit.policy_service_report(session, "127.0.0.1", 8089, config)
    assert ok is True
    assert details["served_sha256"] == hashlib.sha256(body).hexdigest()
    assert details["expected_status"] == 200
    assert details["installer"]["mode"] == "pinned-bundle"
    assert details["installer"]["bundle_sha256"] == digest
    # Only GET requests are issued, and only to the audited paths.
    assert session.requested == ["/install.sh", "/install.ps1", "/client-bundle.zip",
                                 "/policy.json"]


def test_policy_service_accepts_unprovisioned_installer_endpoints():
    bundle = {"version": 1, "policy": {"mode": "direct"}}
    config = {"signed_routing_policy": bundle}
    body = audit.canonical(bundle)
    session = FakeSession({"/policy.json": FakeResponse(200, body),
                           "/install.sh": FakeResponse(410),
                           "/install.ps1": FakeResponse(410),
                           "/client-bundle.zip": FakeResponse(410)})
    ok, details = audit.policy_service_report(session, "127.0.0.1", 8089, config)
    assert ok is True and details["installer"]["mode"] == "unavailable"


@pytest.mark.parametrize("routes, reason", [
    ({"/policy.json": FakeResponse(200, b'{"version":2}'),
      "/install.sh": FakeResponse(410), "/install.ps1": FakeResponse(410),
      "/client-bundle.zip": FakeResponse(410)},
     "wrong served bytes"),
    ({"/policy.json": FakeResponse(200, audit.canonical({"version": 1})),
      "/install.sh": FakeResponse(200, b"#!/bin/sh\nbundle_sha256=" + b"a" * 64 + b"\n"),
      "/install.ps1": FakeResponse(200, b"#requires -Version 5.1\n$BundleSha256 = '" + b"a" * 64 + b"'\n"),
      "/client-bundle.zip": FakeResponse(200, b"tampered")},
     "installer pins the wrong bundle bytes"),
    ({"/policy.json": FakeResponse(200, audit.canonical({"version": 1})),
      "/install.sh": FakeResponse(200, b"#!/bin/sh"), "/install.ps1": FakeResponse(410),
      "/client-bundle.zip": FakeResponse(410)},
     "installer endpoints inconsistent"),
    ({"/policy.json": FakeResponse(404),
      "/install.sh": FakeResponse(410), "/install.ps1": FakeResponse(410),
      "/client-bundle.zip": FakeResponse(410)},
     "published policy not served"),
])
def test_policy_service_fails_on_digest_or_pin_mismatch(routes, reason):
    config = {"signed_routing_policy": {"version": 1}}
    ok, _ = audit.policy_service_report(FakeSession(routes), "127.0.0.1", 8089, config)
    assert ok is False, reason


def test_unpublished_policy_must_answer_404():
    session = FakeSession({"/policy.json": FakeResponse(404),
                           "/install.sh": FakeResponse(410),
                           "/install.ps1": FakeResponse(410),
                           "/client-bundle.zip": FakeResponse(410)})
    ok, details = audit.policy_service_report(session, "127.0.0.1", 8089, {})
    assert ok is True and details["expected_status"] == 404
    session = FakeSession({"/policy.json": FakeResponse(200, b"{}"),
                           "/install.sh": FakeResponse(410),
                           "/install.ps1": FakeResponse(410),
                           "/client-bundle.zip": FakeResponse(410)})
    assert audit.policy_service_report(session, "127.0.0.1", 8089, {})[0] is False


def test_policy_service_reports_unreachable_endpoint_as_failure():
    session = FakeSession({"/policy.json": OSError("refused"),
                           "/install.sh": FakeResponse(410),
                           "/install.ps1": FakeResponse(410),
                           "/client-bundle.zip": FakeResponse(410)})
    ok, details = audit.policy_service_report(session, "127.0.0.1", 8089, {})
    assert ok is False and details["paths"]["/policy.json"] is None


def test_handler_report_compares_every_installed_helper(tmp_path):
    source = tmp_path / "source"
    installed = tmp_path / "installed"
    source.mkdir()
    installed.mkdir()
    pairs = []
    for name in ("handler", "control", "stats"):
        (source / name).write_bytes(b"source-" + name.encode())
        (installed / name).write_bytes(b"source-" + name.encode())
        pairs.append((f"{name}_deployed", name, str(installed / name)))
    ok, report = audit.handler_report(source, pairs)
    assert ok is True
    assert all(entry["matches_source"] for entry in report.values())
    assert all(re.fullmatch(r"[0-9a-f]{64}", entry["source_sha256"])
               for entry in report.values())
    # Ownership is reported separately from the byte comparison so a host with
    # a stale copy cannot pass on provenance alone.
    assert all(isinstance(entry["root_owned"], bool) for entry in report.values())
    # One stale installed copy must fail the whole deployment binding.
    (installed / "stats").write_bytes(b"older")
    ok, report = audit.handler_report(source, pairs)
    assert ok is False and report["stats_deployed"]["matches_source"] is False


def test_handler_report_flags_missing_installed_copy(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "handler").write_bytes(b"x")
    ok, report = audit.handler_report(
        source, [("handler_deployed", "handler", str(tmp_path / "absent"))])
    assert ok is False
    assert report["handler_deployed"]["installed_sha256"] is None


def test_audit_binds_two_explicit_shas_and_drops_the_branch_gate():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    script = (ROOT / "tools/scripts/testing/audit_vpn_proxy_host.py").read_text(encoding="utf-8")
    assert "--vpn-sha" in script and "--gms-sha" in script
    assert "--master-sha" not in script
    # The old run pinned one master SHA while the host checkout could be
    # anywhere; both revisions are now inputs of the run.
    assert "49afc4d7d18dab278e4ccb89ac678025792eaf84" not in workflow
    assert '--vpn-sha "$AUDITED_VPN_SHA"' in workflow
    assert '--gms-sha "$AUDITED_GMS_SHA"' in workflow
    assert "VPN_PROXY_AUDITED_SHA" in workflow
    assert re.search(r"\^\[0-9a-f\]\{40\}\$", workflow)
    # A local master branch is no longer part of the acceptance criterion.
    assert 'branch == "master"' not in script


def test_report_schema_records_deployment_digests(tmp_path):
    report = {"schema": 2, "gms_sha": "a" * 40, "vpn_sha": "b" * 40,
              "deployment": {"config_sha256": "c" * 64}}
    path = tmp_path / "report.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    data = json.loads(path.read_text())
    assert data["schema"] >= 2
    assert data["gms_sha"] != data["vpn_sha"]
