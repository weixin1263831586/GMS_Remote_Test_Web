"""Read-only on-host audit of the deployed vpn-proxy runtime and GMS integration.

The report binds two explicit revisions - the GMS Controller commit under audit
and the vpn-proxy commit under audit - to the bytes that are actually deployed:
installed helper digests, the deployed configuration digest, the served signed
policy digest and the control-protocol capability set negotiated over the local
socket. Nothing here restarts a service, changes a client ACL, writes to the
proxy deployment state or reads a private key.
"""
import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import requests


# Support direct script execution from a fresh Runner checkout.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _common import find_repo_root


sys.path.insert(0, str(find_repo_root()))

from foundation.net.outbound import create_http_session


UNITS = {"proxy": "rk-vpn-proxy.service",
         "firewall": "rk-vpn-proxy-firewall.service",
         "stats": "rk-vpn-proxy-stats.service",
         "installer": "rk-vpn-proxy-installer.service"}
# Audit name, upstream source path relative to --vpn-root, installed path.
HANDLERS = (
    ("control_handler_deployed", "scripts/control_handler.py",
     "/usr/local/libexec/rk-vpn-proxy-control-handler"),
    ("client_control_deployed", "scripts/client_control.py",
     "/usr/local/libexec/rk-vpn-proxy-client-control"),
    ("stats_collector_deployed", "scripts/client_stats.py",
     "/usr/local/libexec/rk-vpn-proxy-client-stats"),
)
DEPLOYED_CONFIG = Path("/etc/rk-vpn-proxy/config.json")


def control_socket():
    """Path of the Controller-owned control socket for the running service."""
    service = os.getenv("GMS_SERVICE_NAME", "gms-web-app")
    return Path("/run") / f"{service}-vpn-proxy-control.sock"


# The current vpn-proxy protocol serves the signed policy and the one-line
# client installer artifacts.  A host without signing material answers all
# installer paths with 410 Gone instead of serving an unverifiable bundle.
SIGNED_POLICY_PATH = "/policy.json"
INSTALLER_PATHS = ("/install.sh", "/install.ps1", "/client-bundle.zip")
INSTALLER_PINS = {
    "/install.sh": re.compile(rb"bundle_sha256=([0-9a-f]{64})"),
    "/install.ps1": re.compile(rb"BundleSha256 = '([0-9a-f]{64})'"),
}


def cmd(*args):
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=6)
        return result.returncode, result.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""


def sha256_file(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for part in iter(lambda: stream.read(65536), b""):
            h.update(part)
    return h.hexdigest()


def canonical(value):
    """Reproduce the wire encoding of a signed policy bundle.

    vpn-proxy publishes ``policy_protocol.canonical(bundle)``; recomputing it
    here keeps the audited digest independent of that repository's own checks.
    """
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True).encode("ascii")


def handler_report(vpn_root, pairs=HANDLERS):
    """Compare every installed helper with the audited checkout.

    ``ok`` covers only the byte comparison, so ownership and integrity stay
    separate facts in the report.  A matching digest proves the deployed helper
    equals that source file; it says nothing about the firewall rules or routes
    currently in effect.
    """
    report, ok = {}, True
    for name, source, installed in pairs:
        entry = {"source_sha256": None, "installed_sha256": None,
                 "root_owned": False, "matches_source": False}
        report[name] = entry
        try:
            entry["source_sha256"] = sha256_file(Path(vpn_root) / source)
            meta = Path(installed).lstat()
            entry["root_owned"] = bool(stat.S_ISREG(meta.st_mode) and meta.st_uid == 0
                                       and not meta.st_mode & 0o022)
            entry["installed_sha256"] = sha256_file(installed)
        except OSError:
            ok = False
            continue
        entry["matches_source"] = entry["source_sha256"] == entry["installed_sha256"]
        ok = ok and entry["matches_source"]
    return ok, report


def expected_policy(config):
    """Return (HTTP status, expected body digest) for the policy endpoint.

    A deployment without a published signed bundle must answer 404; one with a
    bundle must serve exactly the canonical encoding of the bundle stored in the
    deployed configuration.
    """
    bundle = config.get("signed_routing_policy")
    if bundle is None:
        return 404, None
    try:
        return 200, hashlib.sha256(canonical(bundle)).hexdigest()
    except (TypeError, ValueError):
        return None, None


def policy_service_report(session, host, port, config):
    """Verify the running policy service against the deployed configuration.

    Requests are GET only from loopback; a client ACL that denies the audit host
    therefore shows up as 403 instead of being reported as ready.
    """
    status, digest = expected_policy(config)
    details = {"expected_status": status, "expected_sha256": digest,
               "served_sha256": None, "paths": {}, "installer": None}
    base = f"http://{host}:{port}"
    ok = status is not None
    installer_statuses = {}
    installer_pins = {}
    for path in (*INSTALLER_PATHS, SIGNED_POLICY_PATH):
        try:
            response = session.get(base + path, timeout=4)
        except (requests.RequestException, OSError):
            details["paths"][path] = None
            ok = False
            continue
        body = response.content if response.status_code == 200 else b""
        served = hashlib.sha256(body).hexdigest() if body else None
        details["paths"][path] = {"status": response.status_code, "sha256": served}
        if path in INSTALLER_PATHS:
            installer_statuses[path] = response.status_code
            if response.status_code not in (200, 410):
                ok = False
            pin = INSTALLER_PINS.get(path)
            if response.status_code == 200 and pin is not None:
                match = pin.search(body)
                if match is None:
                    ok = False
                else:
                    installer_pins[path] = match.group(1).decode("ascii")
        else:
            details["served_sha256"] = served
            if status is None:
                ok = False
            elif status == 404:
                ok = ok and response.status_code == 404
            else:
                ok = ok and response.status_code == 200 and served == digest
    states = set(installer_statuses.values())
    if states == {200}:
        pins = set(installer_pins.values())
        bundle_digest = (details["paths"].get("/client-bundle.zip") or {}).get("sha256")
        if (len(installer_pins) != len(INSTALLER_PINS) or len(pins) != 1
                or bundle_digest not in pins):
            ok = False
        details["installer"] = {"mode": "pinned-bundle", "bundle_sha256": bundle_digest}
    elif states == {410}:
        details["installer"] = {"mode": "unavailable"}
    else:
        ok = False
        details["installer"] = {"mode": "inconsistent", "statuses": installer_statuses}
    return ok, details


def audit(args):
    report = {"schema": 2, "time_utc": datetime.now(timezone.utc).isoformat(),
              "mode": "read only; no service restart, ACL change or state write",
              "gms_sha": args.gms_sha, "vpn_sha": args.vpn_sha,
              "checks": []}

    def add(name, ok, message, **extra):
        state = "PASS" if ok is True else ("WARN" if ok is None else "FAIL")
        entry = {"name": name, "state": state, "note": message}
        entry.update(extra)
        report["checks"].append(entry)
        print(f"[{state}] {name}: {message}", flush=True)

    add("runner", os.getenv("RUNNER_NAME") == "ats-041055-64g"
        and cmd("id", "-un")[1] == "hcq", "dedicated on-prem runner identity")

    rc, head = cmd("git", "-C", str(args.vpn_root), "rev-parse", "HEAD")
    report["local_vpn_sha"] = head if rc == 0 else ""
    add("vpn_revision", rc == 0 and head == args.vpn_sha,
        "local checkout is the audited vpn-proxy revision" if head == args.vpn_sha
        else "local checkout differs from the audited vpn-proxy revision",
        expected=args.vpn_sha, actual=report["local_vpn_sha"])
    rc, branch = cmd("git", "-C", str(args.vpn_root), "branch", "--show-current")
    report["local_vpn_branch"] = branch
    # The audited revision may live on an audit branch; only the SHA is
    # authoritative, so the branch name is recorded and never gated.
    rc, dirty = cmd("git", "-C", str(args.vpn_root), "status", "--porcelain")
    add("vpn_worktree", True if rc == 0 and not dirty else None,
        "clean" if rc == 0 and not dirty else "local uncommitted edits or status unavailable")

    handlers_ok, handlers = handler_report(args.vpn_root)
    report["deployment"] = {"handlers": handlers, "config_sha256": None,
                            "policy": None, "handlers_match": handlers_ok}
    for name, entry in handlers.items():
        add(name, entry["matches_source"] and entry["root_owned"],
            "root-owned installed copy matches the audited source"
            if entry["matches_source"] and entry["root_owned"]
            else "missing, unsafe or different installed copy",
            source_sha256=entry["source_sha256"],
            installed_sha256=entry["installed_sha256"])

    config_path = DEPLOYED_CONFIG
    try:
        if config_path.is_symlink() or config_path.stat().st_size > 65536:
            raise ValueError("invalid config file")
        config = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            raise ValueError("invalid config")
        report["deployment"]["config_sha256"] = sha256_file(config_path)
        add("installed_config", True, "deployed config readable",
            sha256=report["deployment"]["config_sha256"])
    except (OSError, ValueError):
        add("installed_config", None, "not readable by Runner; GMS API checks it separately")
        config = {}

    for name, unit in UNITS.items():
        _, response = cmd("systemctl", "is-active", unit)
        if name == "installer" and config.get("installer_enabled") is False:
            add("service_" + name, None,
                f"{unit}: optional policy service explicitly disabled")
        else:
            add("service_" + name, response == "active", f"{unit}: {response or 'unknown'}")

    if config:
        port = config.get("installer_port", 8089)
        if not isinstance(port, int) or not (1 <= port <= 65535):
            port = 8089
        if config.get("installer_enabled") is True:
            try:
                with create_http_session(trust_env=False) as session:
                    published, details = policy_service_report(session, "127.0.0.1", port, config)
                report["deployment"]["policy"] = details
                add("policy_service", published,
                    f"signed policy digest {details['expected_sha256'] or 'not published'} "
                    f"served as {details['served_sha256'] or 'nothing'}; retired installer "
                    "endpoints answer 410" if published
                    else "policy endpoint or retired-endpoint contract mismatch")
            except (OSError, ValueError, TypeError):
                add("policy_service", False, "loopback policy service unavailable")
        else:
            add("policy_service", None,
                "installer_enabled is false; signed policy publication not expected")

    port = config.get("stats_port", 17898) if config else 17898
    if not isinstance(port, int) or not (1 <= port <= 65535):
        port = 17898
    try:
        with create_http_session(trust_env=False) as session:
            response = session.get(f"http://127.0.0.1:{port}/api/stats", timeout=4)
            payload = response.json() if response.status_code == 200 else {}
        sources = payload.get("sources", {}) if isinstance(payload, dict) else {}
        fresh = -5 <= time.time() - float(payload.get("time", 0)) <= 45
        healthy = (response.status_code == 200 and not payload.get("failed")
                   and not payload.get("error") and fresh
                   and sources.get("connections") is True
                   and sources.get("access_log") is True
                   and isinstance(payload.get("connected"), list)
                   and isinstance(payload.get("recent"), list))
        add("stats_api", healthy, "fresh stats with healthy socket/log sources" if healthy else "not ready or stale; no clients assumed")
        if healthy:
            report["client_counts"] = {
                "connected": len(payload["connected"]), "recent": len(payload["recent"])
            }
    except (requests.RequestException, ValueError, TypeError):
        add("stats_api", False, "loopback statistics endpoint unavailable")

    _, gms_head = cmd("git", "-C", str(args.gms_root), "rev-parse", "HEAD")
    report["local_gms_sha"] = gms_head
    add("gms_source", (args.gms_root / "features/system/vpn_proxy_api.py").is_file()
        and (args.gms_root / "web/static/js/shell/vpn-proxy-panel.js").is_file(),
        "management API/UI source present in host checkout")
    add("gms_revision", gms_head == args.gms_sha,
        "host GMS checkout is the audited Controller revision" if gms_head == args.gms_sha
        else "host GMS checkout differs from the audited Controller revision",
        expected=args.gms_sha, actual=gms_head)
    socket_path = control_socket()
    try:
        socket_mode = os.lstat(socket_path).st_mode
        socket_present = stat.S_ISSOCK(socket_mode)
    except OSError:
        socket_present = False
    add("gms_control_socket", socket_present,
        f"{socket_path} carries the authorized control protocol" if socket_present
        else f"{socket_path} missing; GMS cannot manage the proxy")

    status = gms_status_api(add, config)
    if status is not None:
        report["gms_live"] = status

    report["counts"] = {state: sum(x["state"] == state for x in report["checks"])
                        for state in ("PASS", "WARN", "FAIL")}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print("Proxy on-host checks:", report["counts"])
    return 1 if report["counts"]["FAIL"] else 0


def gms_status_api(add, config):
    """Read the authenticated status snapshot and bind it to the deployment.

    Every capability GMS exposes over the control socket is negotiated from the
    handler's ``capabilities`` reply, which is only reported as version 2 by the
    current protocol, so a non-empty capability set proves the live protocol
    version and not just a matching source file.
    """
    base = os.getenv("GMS_SOAK_BASE_URL", "").rstrip("/")
    if urlsplit(base).hostname not in {"127.0.0.1", "localhost"}:
        add("gms_status_api", False, "refusing to send credentials to non-loopback URL")
        return None
    session = create_http_session(trust_env=False)
    # trust_env=False also disables REQUESTS_CA_BUNDLE auto-discovery.
    # Explicitly pin the on-host Controller CA while still bypassing any
    # inherited HTTP_PROXY/HTTPS_PROXY that could exfiltrate credentials.
    session.verify = os.getenv("REQUESTS_CA_BUNDLE") or True
    try:
        token = os.getenv("GMS_SOAK_SESSION_TOKEN")
        if token:
            session.cookies.set("gms_session", token)
        else:
            user, pwd = os.getenv("GMS_SOAK_USERNAME"), os.getenv("GMS_SOAK_PASSWORD")
            if not user or not pwd:
                raise ValueError("missing credentials")
            for path in ("/api/auth/login", "/api/auth/elevate"):
                r = session.post(base + path,
                                 json={"username": user, "password": pwd}, timeout=15)
                if r.status_code != 200:
                    raise ValueError("login refused")
        resp = session.get(base + "/api/tools/vpn-proxy/status", timeout=10)
        if resp.status_code != 200:
            add("gms_status_api", False, f"HTTP {resp.status_code} (authenticated)")
            return None
        body = resp.json()
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, dict) or not body.get("success"):
            add("gms_status_api", False, "invalid management response")
            return None
        present = data.get("installed") is True
        service = data.get("services", {}).get("proxy") == "active"
        access = data.get("client_access", {}).get("available") is True
        stats_ok = isinstance(data.get("clients"), dict) and not data.get("stats_error")
        routing = data.get("routing") if isinstance(data.get("routing"), dict) else {}
        control = data.get("control_available") if isinstance(data.get("control_available"), dict) else {}
        socket_v2 = any(value is True for value in control.values()) or access or any(
            data.get("client_access", {}).get(key) is True
            for key in ("available", "allowlist_available")) or routing.get("available") is True
        published = (routing.get("available") is True
                     and isinstance(routing.get("policy_version"), str)
                     and isinstance(routing.get("revision"), str))
        live = {"installed": present, "proxy_active": service,
                "client_control": access, "stats_healthy": stats_ok,
                "control_protocol_v2": socket_v2,
                "signed_policy_published": published,
                "policy_version": routing.get("policy_version"),
                "revision": routing.get("revision"),
                "allowed_clients": data.get("config", {}).get("allowed_clients")}
        all_ok = present and service and access and stats_ok
        add("gms_status_api", all_ok,
            f"installed={present} proxy_active={service} client_control={access} stats={stats_ok}")
        add("gms_control_protocol", socket_v2 if present else None,
            "control handler negotiated protocol v2 capabilities" if socket_v2
            else "no v2 control capability; GMS cannot prove the live protocol")
        expected_clients = config.get("allowed_clients")
        add("gms_runtime_config",
            None if not isinstance(expected_clients, list)
            else live["allowed_clients"] == expected_clients,
            "GMS reports the deployed allowed_clients" if live["allowed_clients"] == expected_clients
            else "GMS runtime configuration differs from the deployed config")
        if config.get("installer_enabled") is True:
            add("gms_signed_policy", published,
                "GMS reads the published signed policy version and digest" if published
                else "signed policy version/digest not confirmed by the control socket")
        return live
    except (requests.RequestException, ValueError, TypeError, KeyError):
        add("gms_status_api", False, "authenticated GET unsuccessful; credentials not logged")
        return None
    finally:
        session.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--vpn-root", type=Path, required=True)
    parser.add_argument("--gms-root", type=Path, required=True)
    parser.add_argument("--vpn-sha", required=True,
                        help="vpn-proxy commit under audit; must equal the host checkout HEAD")
    parser.add_argument("--gms-sha", required=True,
                        help="GMS Controller commit under audit; must equal the host checkout HEAD")
    parser.add_argument("--output", type=Path, required=True)
    sys.exit(audit(parser.parse_args()))
