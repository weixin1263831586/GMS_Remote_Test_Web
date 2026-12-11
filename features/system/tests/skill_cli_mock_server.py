"""Shared mock API server for skill CLI tests.

Serves the minimal endpoints exercised by ``gms-remote-test.sh`` so tests can
run the CLI as a real subprocess against a loopback server.
"""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler


class ApiHandler(BaseHTTPRequestHandler):
    requests: list[tuple[str, dict]] = []

    def _write_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path in {
            "/api/devices/aoa/profiles", "/api/devices/aoa/profiles/profile-1",
            "/api/devices/aoa/certifications", "/api/knowledge/spaces",
            "/api/knowledge/docs?space_id=&limit=100",
            "/api/knowledge/docs/doc-1?revision=",
            "/api/knowledge/docs/doc-1/versions?limit=100",
            "/api/firmware-shares", "/api/reports/diagnosis/diag-1",
            "/api/cluster/suites/files?worker_id=worker-a&suite_path=suite&path=",
            "/api/cluster/suites/search?worker_id=worker-a&suite_path=suite&query=apk&limit=30",
            "/api/gerrit-dashboard/changes?query=status%3Aopen",
            "/api/gerrit-dashboard/review-queue?owner=",
        }:
            self._write_json(200, {"success": True, "data": {}})
            return
        if self.path == "/api/cluster/commands/cmd-partial":
            self._write_json(200, {"success": True, "command": {
                "id": "cmd-partial", "status": "completed",
                "result": {"summary": {"failed": 1}, "results": [{"success": False}]},
            }})
            return
        if self.path == "/api/cluster/commands/cmd-1":
            self._write_json(200, {"success": True, "command": {"id": "cmd-1", "status": "completed"}})
            return
        if self.path == "/api/cluster/commands/cmd-1/events?after=-1&limit=500":
            self._write_json(200, {"success": True, "events": []})
            return
        if self.path == "/api/test/logs/list":
            self._write_json(200, {"success": True, "logs": []})
            return
        if self.path == "/api/auth/status":
            self._write_json(
                200,
                {
                    "authenticated": True,
                    "auth_required": True,
                    "setup_required": False,
                    "elevated": True,
                    "user": {"username": "agent", "role": "admin"},
                },
            )
            return
        if self.path == "/api/auth/agent-tokens":
            self._write_json(
                200,
                {
                    "success": True,
                    "tokens": [
                        {
                            "id": "agt_deadbeef",
                            "name": "codex-build01",
                            "owner_user_id": "usr-1",
                            "scopes": ["devices.read", "tests.execute"],
                            "allowed_workers": "w1,w2",
                            "allowed_devices": "*",
                            "created_at": "2026-09-08T00:00:00+00:00",
                            "expires_at": "2026-12-07T00:00:00+00:00",
                            "revoked_at": None,
                            "last_used_at": None,
                        }
                    ],
                },
            )
            return
        if self.path == "/api/devices/list?force_refresh=true":
            self._write_json(
                200,
                [
                    {
                        "device_id": "SERIAL-1",
                        "status": "online",
                        "protocol": "adb",
                        "locked": False,
                    }
                ],
            )
            return
        if self.path == "/api/devices/list":
            self._write_json(
                403,
                {
                    "detail": {
                        "message": "Permission denied",
                        "elevation_required": True,
                    }
                },
            )
            return
        if self.path == "/api/devices/console/ports":
            self._write_json(
                200,
                {
                    "success": True,
                    "data": {
                        "count": 1,
                        "ports": [
                            {
                                "port_key": "usb-FTDI_TEST-if00-port0",
                                "devname": "/dev/ttyUSB0",
                                "online": True,
                                "error": "",
                                "binding": {"label": "RK3562GMS3", "baudrate": 1500000},
                            }
                        ],
                    },
                },
            )
            return
        if self.path == "/api/devices/console/availability/DEVICE-1?worker_id=worker-a":
            self._write_json(
                200,
                {
                    "success": True,
                    "data": {
                        "device_id": "DEVICE-1",
                        "worker_id": "worker-a",
                        "available": True,
                        "state": "active",
                        "confidence": "output_verified",
                        "reason": "串口已绑定且当前可用。",
                        "ports": [{"port_key": "usb-FTDI_TEST-if00-port0"}],
                    },
                },
            )
            return
        if self.path == "/api/devices/console/ports/usb-FTDI_TEST-if00-port0/logs?tail=200&date=20260910":
            self._write_json(
                200,
                {
                    "success": True,
                    "data": {
                        "date": "20260910",
                        "content": "U-Boot ready\n",
                        "lines": 1,
                        "available_dates": ["20260910"],
                    },
                },
            )
            return
        if self.path == "/api/system/health":
            self._write_json(200, {"success": True, "status": "healthy"})
            return
        if self.path == "/api/adb-forward/status":
            self._write_json(
                200,
                {
                    "success": True,
                    "connected": False,
                    "hosts": [],
                    "assignments": [],
                },
            )
            return
        if self.path == "/api/test/suites":
            self._write_json(
                200,
                {
                    "success": True,
                    "count": 1,
                    "suites": [
                        {
                            "test_type": "CTS",
                            "version": "test",
                            "tools_path": "/srv/android-cts/tools",
                        }
                    ],
                },
            )
            return
        if self.path == "/api/config-explorer/packages-with-path?device_id=SERIAL-1&package=com.example":
            self._write_json(200, {"success": True, "data": {"package": "com.example", "version_code": 42}})
            return
        if self.path == "/api/cluster/jobs?limit=100":
            self._write_json(
                200,
                {
                    "success": True,
                    "jobs": [{"id": "job-complete", "status": "completed"}],
                },
            )
            return
        if self.path == "/api/cluster/jobs/job-complete":
            self._write_json(
                200,
                {
                    "success": True,
                    "job": {"id": "job-complete", "status": "completed"},
                },
            )
            return
        if self.path in {"/api/cluster/jobs/job-follow", "/api/cluster/jobs/job-follow-denied"}:
            self._write_json(200, {
                "success": True, "job": {"id": self.path.rsplit("/", 1)[-1],
                "status": "completed", "current_attempt_id": "attempt-1"},
            })
            return
        if self.path == "/api/cluster/jobs/job-follow/events?after=-1&limit=100":
            self._write_json(200, {"success": True, "events": [{"sequence": 3}]})
            return
        if self.path == "/api/cluster/jobs/job-follow-denied/events?after=-1&limit=100":
            self._write_json(403, {"detail": "Forbidden"})
            return
        if self.path == "/api/reports/list?cluster_job_id=job-follow&attempt_id=attempt-1&limit=2":
            self._write_json(200, {"has_more": False, "reports": [{
                "report_id": "report-1", "cluster_job_id": "job-follow", "attempt_id": "attempt-1",
            }]})
            return
        if self.path == "/api/reports/failure-summary?report_id=report-1":
            self._write_json(200, {"success": True, "failed": 1, "cases": [{"name": "testCase"}]})
            return
        if self.path == "/api/cluster/jobs/job-failed":
            self._write_json(
                200,
                {
                    "success": True,
                    "job": {
                        "id": "job-failed",
                        "status": "failed",
                        "error": "tradefed failed",
                    },
                },
            )
            return
        if self.path == "/api/cluster/jobs/job-complete/events?after=-1&limit=500":
            self._write_json(
                200,
                {
                    "success": True,
                    "events": [{"sequence": 0, "message": "done"}],
                },
            )
            return
        self._write_json(404, {"detail": "Not found"})

    def do_POST(self) -> None:
        content_length = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(content_length) if content_length else b""
        try:
            parsed_body = json.loads(raw_body) if raw_body else {}
        except json.JSONDecodeError:
            parsed_body = {}
        self.__class__.requests.append((self.path, parsed_body))
        if self.path == "/api/cluster/suite-library/a.zip/fingerprint":
            self._write_json(200, {"success": True, "data": {"sha256": "a" * 64}})
            return
        if self.path in {"/api/cluster/suites/download", "/api/cluster/suites/extract"}:
            self._write_json(200, {"success": True, "accepted": True, "command_id": "cmd-1"})
            return
        if self.path == "/api/config/update":
            self._write_json(409, {"detail": "Configuration is busy"})
            return
        if self.path == "/api/vpn/connect":
            self._write_json(200, {"success": False, "error": "VPN failed"})
            return
        if self.path == "/api/auth/elevate":
            self._write_json(
                200,
                {
                    "success": True,
                    "elevated": True,
                    "admin_verified": True,
                },
            )
            return
        if self.path == "/api/auth/agent-enrollment-codes":
            self._write_json(
                200,
                {
                    "success": True,
                    "enrollment": {
                        "code": "7K3M-FG9A-WX21",
                        "name": parsed_body.get("name") or "agent",
                        "expires_at": "2026-09-08T00:05:00+00:00",
                        "ttl_minutes": 5,
                    },
                },
            )
            return
        if self.path in {"/api/adb-forward/start", "/api/adb-forward/stop"}:
            self._write_json(200, {"success": True})
            return
        if self.path in {
            "/api/devices/factory-reset",
            "/api/devices/reboot",
            "/api/devices/wake-screen",
            "/api/cluster/devices/actions",
            "/api/devices/bootloader-lock",
            "/api/devices/bootloader-unlock",
            "/api/devices/bootloader-status",
            "/api/devices/info",
            "/api/devices/remount",
            "/api/devices/scrcpy",
        }:
            devices = parsed_body.get("devices") or []
            self._write_json(
                200,
                {
                    "success": True,
                    "data": {
                        "summary": {
                            "total": len(devices),
                            "success": len(devices),
                            "failed": 0,
                        },
                        "results": [
                            {
                                "device": device,
                                "success": True,
                                "locked": False,
                                "overlayfs_enabled": True,
                                "needs_reboot": False,
                            }
                            for device in devices
                        ],
                    },
                },
            )
            return
        if self.path == "/api/test/parse-args":
            params = parsed_body.get("params") or []
            if "parse-denied" in params:
                self._write_json(403, {"detail": "Forbidden"})
                return
            self._write_json(
                200,
                {
                    "success": True,
                    "device": params[0],
                    "test_type": params[1],
                    "test_module": params[2],
                    "test_suite": params[-1],
                },
            )
            return
        if self.path == "/api/test/start":
            response = {"success": True}
            if parsed_body.get("test_module") != "missing-job-id":
                response["data"] = {"cluster_job_id": "job-complete"}
            self._write_json(200, response)
            return
        if self.path == "/api/cluster/jobs/job-complete/cancel":
            self._write_json(
                200,
                {
                    "success": True,
                    "already_terminal": True,
                    "job": {"id": "job-complete", "status": "completed"},
                },
            )
            return
        if self.path == "/api/test/stop?job_id=job-complete":
            self._write_json(200, {"success": True, "job_id": "job-complete"})
            return
        if self.path == "/api/burn/gsi":
            self._write_json(
                200,
                {
                    "success": True,
                    "results": [
                        {
                            "device": "SERIAL-1",
                            "success": True,
                            "output": "done",
                        }
                    ],
                },
            )
            return
        self._write_json(404, {"detail": "Not found"})

    def do_DELETE(self) -> None:
        self.__class__.requests.append((self.path, {}))
        if self.path.startswith("/api/reports/delete?timestamp="):
            self._write_json(200, {"success": True, "deleted": True})
            return
        if self.path == "/api/auth/agent-tokens/agt_deadbeef":
            self._write_json(200, {"success": True, "revoked": "agt_deadbeef"})
            return
        self._write_json(404, {"detail": "Not found"})

    def log_message(self, _format: str, *_args: object) -> None:
        return
