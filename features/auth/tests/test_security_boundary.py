from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from bootstrap.application import create_app
from features.auth import auth_service
from features.system import security_audit_logger
from tests.websocket_fixtures import rejected_websocket_messages


_ED25519_TEST_KEY_PEM: bytes | None = None


def _test_ed25519_key_pem() -> bytes:
    """Production fixtures must supply an agent-package
    signing key now that production validation requires one."""
    global _ED25519_TEST_KEY_PEM
    if _ED25519_TEST_KEY_PEM is None:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
        )

        _ED25519_TEST_KEY_PEM = Ed25519PrivateKey.generate().private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    return _ED25519_TEST_KEY_PEM


class SecurityBoundaryFixtureTests(unittest.TestCase):
    """Production-mode bootstrap fixture shared by boundary test modules.

    Split from the former monolithic SecurityBoundaryTests —
    test_security_boundary.py keeps the browser/session boundary tests while
    service-token tests live in test_service_token_boundary.py.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.original_db_path = auth_service.db_path
        self.original_initialized = auth_service._initialized
        auth_service.db_path = Path(self.tmp.name) / "platform_auth.sqlite3"
        auth_service._initialized = False
        self.original_audit_path = security_audit_logger.log_path
        self.original_audit_lock_path = security_audit_logger.lock_path
        security_audit_logger.log_path = str(
            Path(self.tmp.name) / "security_audit.json"
        )
        security_audit_logger.lock_path = (
            f"{security_audit_logger.log_path}.lock"
        )
        security_audit_logger._head_hash = None
        self.cluster_config_path = Path(self.tmp.name) / "cluster.json"
        self.cluster_config_path.write_text("{}", encoding="utf-8")
        self.tokens_path = Path(self.tmp.name) / "worker_tokens.json"
        self.tokens_path.write_text(
            json.dumps(
                {"worker_tokens": {"ats-worker-controller": "worker-token-for-security-tests-000001"}}
            ),
            encoding="utf-8",
        )
        signing_key_path = Path(self.tmp.name) / "agent_signing_key.pem"
        signing_key_path.write_bytes(_test_ed25519_key_pem())
        self.environment = patch.dict(
            "os.environ",
            {
                "GMS_AUTH_REQUIRED": "true",
                "GMS_ENV": "production",
                "GMS_SECURE_COOKIES": "true",
                "GMS_SECRET_KEY": "MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA=",
                "GMS_AUDIT_HMAC_KEY": "audit-key-for-security-boundary-tests-0001",
                "GMS_METRICS_TOKEN": "metrics-token-for-security-tests-000001",
                "GMS_AUTOMATION_WEBHOOK_TOKEN": "webhook-token-for-security-tests-00001",
                "GMS_AUTOMATION_OWNER_ID": "service-automation",
                "GMS_BOOTSTRAP_TOKEN": "bootstrap-token-for-security-tests-0001",
                "GMS_SKILL_SIGNING_KEY_FILE": str(signing_key_path),
                "GMS_CLUSTER_CONFIG": str(self.cluster_config_path),
                "GMS_WORKER_TOKENS_FILE": str(self.tokens_path),
                "GMS_ALLOWED_ORIGINS": "https://testserver",
                "TRUSTED_HOSTS": "testserver",
            },
        )
        self.environment.start()
        self.client = TestClient(create_app(), base_url="https://testserver")

    def tearDown(self):
        self.client.close()
        self.environment.stop()
        auth_service.db_path = self.original_db_path
        auth_service._initialized = self.original_initialized
        security_audit_logger.log_path = self.original_audit_path
        security_audit_logger.lock_path = self.original_audit_lock_path
        security_audit_logger._head_hash = None
        self.tmp.cleanup()

    def _setup_admin(self):
        return self.client.post(
            "/api/auth/setup",
            headers={
                "Origin": "https://testserver",
                "X-GMS-Bootstrap-Token": "bootstrap-token-for-security-tests-0001",
            },
            json={"username": "admin", "password": "strongpass1"},
        )

    def _pair_grant(self, source_worker_id: str, target_worker_id: str) -> str:
        from features.cluster import api as cluster_api
        from features.devices import create_pair_grant

        return create_pair_grant(
            source_worker_id,
            target_worker_id,
            cluster_api.cluster_service.config.local_worker_id,
        )


class SecurityBoundaryTests(SecurityBoundaryFixtureTests):
    def test_anonymous_access_is_default_deny_with_explicit_public_routes(self):
        client_identity = self.client.get("/api/users/current")
        status = self.client.get("/api/auth/status")
        health = self.client.get("/api/system/health")
        installer = self.client.get("/api/agent/install.sh")

        self.assertEqual(client_identity.status_code, 200)
        self.assertIsNone(client_identity.json()["user"])
        self.assertNotIn("password", client_identity.text.lower())
        self.assertEqual(status.status_code, 200)
        self.assertTrue(status.json()["auth_required"])
        self.assertTrue(status.json()["bootstrap_token_required"])
        self.assertEqual(health.status_code, 200)
        self.assertEqual(installer.status_code, 200)
        # One-line installer bound to this request's base URL: it fetches
        # the gms-agent bootstrap and runs `install --server <base>`; no
        # leftover template placeholders.
        self.assertIn("https://testserver/api/agent/install", installer.text)
        self.assertIn("SERVER='https://testserver'", installer.text)
        self.assertNotIn("__SERVER_URL__", installer.text)

    def test_device_review_login_shells_are_public_but_request_data_and_approval_are_protected(self):
        for kind in ("deployments", "debug-sessions"):
            with self.subTest(kind=kind):
                path = "/api/devices/" + kind + "/" + "a" * 32
                page = self.client.get(path + "/review")
                self.assertEqual(page.status_code, 200)
                self.assertIn('id="review-login-form"', page.text)
                # 公开审批壳不预填平台账号名，只给格式提示占位符。
                self.assertIn('placeholder="平台用户名或 SSH用户@客户端IP"', page.text)
                self.assertNotIn('value="gms"', page.text)
                self.assertNotIn('"sha256":', page.text)
                self.assertEqual(self.client.get(path).status_code, 401)
                self.assertEqual(self.client.post(path + "/approve").status_code, 401)
                self.assertEqual(self.client.post(path + "/review").status_code, 401)
                self.assertEqual(self.client.get("/api/devices/" + kind + "/invalid/review").status_code, 401)
        schema = self.client.app.openapi()
        for route in ("/api/devices/deployments/{request_id}/review",
                      "/api/devices/debug-sessions/{session_id}/review"):
            self.assertEqual(schema["paths"][route]["get"]["security"], [])

    def test_anonymous_firmware_share_download_uses_bearer_link_boundary(self):
        with patch(
            "features.firmware.shares_api._find_record",
            return_value=([], None),
        ):
            public_download = self.client.get(
                "/api/firmware-shares/ffffffffffffffffffffffffffffffff/download"
            )
            existing_format_download = self.client.get(
                "/api/firmware-shares/09b054043429/download"
            )
        protected_check = self.client.get(
            "/api/firmware-shares/ffffffffffffffffffffffffffffffff/check"
        )
        malformed_download = self.client.get(
            "/api/firmware-shares/not-a-share-token/download"
        )

        self.assertEqual(public_download.status_code, 404)
        self.assertEqual(public_download.json()["error"], "固件分享不存在")
        self.assertEqual(existing_format_download.status_code, 404)
        self.assertEqual(
            existing_format_download.json()["error"],
            "固件分享不存在",
        )
        self.assertEqual(protected_check.status_code, 401)
        self.assertEqual(malformed_download.status_code, 401)

    def test_setup_and_authenticated_requests_obey_same_origin_policy(self):
        blocked_setup = self.client.post(
            "/api/auth/setup",
            headers={"Origin": "https://attacker.example"},
            json={"username": "admin", "password": "strongpass1"},
        )
        self.assertEqual(blocked_setup.status_code, 403)

        setup = self._setup_admin()
        self.assertEqual(setup.status_code, 200)
        self.assertEqual(self.client.get("/api/users/current").status_code, 200)

        blocked_write = self.client.post(
            "/api/auth/elevate",
            headers={"Origin": "https://attacker.example"},
            json={"username": "admin", "password": "strongpass1"},
        )
        self.assertEqual(blocked_write.status_code, 403)
        self.assertEqual(blocked_write.json()["error"], "Request origin is not allowed")

    def test_production_setup_requires_bootstrap_token(self):
        """设置了 GMS_BOOTSTRAP_TOKEN 后，缺失/错误 token 的 setup 被拒绝。"""
        self.client.close()
        self.environment.stop()
        with patch.dict(
            "os.environ",
            {"GMS_BOOTSTRAP_TOKEN": "bootstrap-token-for-security-tests-0001"},
        ):
            self.client = TestClient(create_app(), base_url="https://testserver")
            missing = self.client.post(
                "/api/auth/setup",
                headers={"Origin": "https://testserver"},
                json={"username": "admin", "password": "strongpass1"},
            )
            self.assertEqual(missing.status_code, 403)

            wrong = self.client.post(
                "/api/auth/setup",
                headers={
                    "Origin": "https://testserver",
                    "X-GMS-Bootstrap-Token": "wrong-token-value",
                },
                json={"username": "admin", "password": "strongpass1"},
            )
            self.assertEqual(wrong.status_code, 403)

            ok = self.client.post(
                "/api/auth/setup",
                headers={
                    "Origin": "https://testserver",
                    "X-GMS-Bootstrap-Token": "bootstrap-token-for-security-tests-0001",
                },
                json={"username": "admin", "password": "strongpass1"},
            )
            self.assertEqual(ok.status_code, 200)

    def test_default_cors_does_not_reflect_untrusted_origin(self):
        response = self.client.options(
            "/api/auth/status",
            headers={
                "Origin": "https://attacker.example",
                "Access-Control-Request-Method": "GET",
            },
        )

        self.assertNotIn("access-control-allow-origin", response.headers)

    def test_untrusted_host_header_is_rejected(self):
        response = self.client.get(
            "/api/auth/status",
            headers={"Host": "attacker.example"},
        )

        self.assertEqual(response.status_code, 400)

    def test_security_headers_are_applied_to_success_and_denial(self):
        denied = self.client.get("/api/users/current")
        allowed = self.client.get("/api/auth/status")

        for response in (denied, allowed):
            self.assertEqual(response.headers["x-content-type-options"], "nosniff")
            self.assertEqual(response.headers["x-frame-options"], "SAMEORIGIN")
            self.assertEqual(response.headers["referrer-policy"], "same-origin")
            self.assertIn("object-src 'none'", response.headers["content-security-policy"])
            self.assertIn("base-uri 'self'", response.headers["content-security-policy"])
            self.assertTrue(response.headers.get("x-request-id"))

    def test_openapi_declares_default_session_and_service_security(self):
        schema = self.client.app.openapi()

        self.assertEqual(
            schema["components"]["securitySchemes"]["SessionCookie"],
            {
                "type": "apiKey",
                "in": "cookie",
                "name": "gms_session",
                "description": "Authenticated browser session cookie.",
            },
        )
        self.assertEqual(schema["security"], [{"SessionCookie": []}])
        self.assertEqual(schema["paths"]["/api/auth/login"]["post"]["security"], [])
        self.assertEqual(
            schema["paths"]["/api/cluster/workers/register"]["post"]["security"],
            [{"ServiceBearer": []}],
        )
        self.assertEqual(
            schema["paths"][
                "/api/cluster/workers/{worker_id}/adb-proxy/pair-code"
            ]["post"]["security"],
            [{"ServiceBearer": []}],
        )

    def test_production_cookie_is_secure_by_default(self):
        self.client.close()
        with patch.dict("os.environ", {"GMS_SECURE_COOKIES": "true"}):
            self.client = TestClient(create_app(), base_url="https://testserver")
            response = self.client.post(
                "/api/auth/setup",
                headers={
                    "Origin": "https://testserver",
                    "X-GMS-Bootstrap-Token": "bootstrap-token-for-security-tests-0001",
                },
                json={"username": "admin", "password": "strongpass1"},
            )

        self.assertEqual(response.status_code, 200)
        cookie = response.headers["set-cookie"].lower()
        self.assertIn("httponly", cookie)
        self.assertIn("samesite=lax", cookie)
        self.assertIn("secure", cookie)
        self.assertNotIn("max-age=", cookie)

    def test_production_auth_and_secure_cookie_defaults_without_overrides(self):
        """Production defaults must not depend on the test-only auth override."""
        self.client.close()
        with patch.dict("os.environ"):
            os.environ.pop("GMS_AUTH_REQUIRED", None)
            os.environ.pop("GMS_SECURE_COOKIES", None)
            self.client = TestClient(create_app(), base_url="https://testserver")
            self.assertTrue(self.client.app.state.authentication_required)
            status = self.client.get("/api/auth/status")
            self.assertEqual(status.status_code, 200)
            self.assertTrue(status.json()["auth_required"])
            response = self._setup_admin()
            self.assertEqual(response.status_code, 200)
            self.assertIn("secure", response.headers["set-cookie"].lower())

    def test_production_rejects_disabled_authentication_or_secure_cookies(self):
        with (
            patch.dict("os.environ", {"GMS_AUTH_REQUIRED": "false"}),
            self.assertRaisesRegex(RuntimeError, "GMS_AUTH_REQUIRED"),
        ):
            create_app()
        with (
            patch.dict("os.environ", {"GMS_SECURE_COOKIES": "false"}),
            self.assertRaisesRegex(RuntimeError, "GMS_SECURE_COOKIES"),
        ):
            create_app()

    def test_production_rejects_missing_service_tokens(self):
        with (
            patch.dict("os.environ", {"GMS_BOOTSTRAP_TOKEN": ""}),
            self.assertRaisesRegex(RuntimeError, "GMS_BOOTSTRAP_TOKEN"),
        ):
            create_app()
        with (
            patch.dict("os.environ", {"GMS_METRICS_TOKEN": ""}),
            self.assertRaisesRegex(RuntimeError, "GMS_METRICS_TOKEN"),
        ):
            create_app()
        with (
            patch.dict(
                "os.environ",
                {"GMS_WORKER_TOKENS_FILE": "/nonexistent/worker_tokens.json"},
            ),
            self.assertRaisesRegex(RuntimeError, "worker tokens are required"),
        ):
            create_app()

    def test_websocket_and_novnc_reject_anonymous_handshakes(self):
        for path in ("/api/system/websocket/browser", "/websockify"):
            with (
                self.assertRaises(WebSocketDisconnect) as raised,
                self.client.websocket_connect(
                    path,
                    headers={"Origin": "https://testserver"},
                ),
            ):
                pass
            self.assertEqual(raised.exception.code, 4401)

    def test_authenticated_websocket_accepts_same_origin_and_rejects_cross_origin(self):
        self.assertEqual(self._setup_admin().status_code, 200)

        with self.client.websocket_connect(
            "/api/system/websocket/browser",
            headers={
                "Origin": "https://testserver",
                "Cookie": f"gms_session={self.client.cookies.get('gms_session')}",
            },
        ) as websocket:
            websocket.send_json({"type": "ping"})
            self.assertEqual(websocket.receive_json()["type"], "pong")

        with (
            self.assertRaises(WebSocketDisconnect) as raised,
            self.client.websocket_connect(
                "/api/system/websocket/browser",
                headers={"Origin": "https://attacker.example"},
            ),
        ):
            pass
        self.assertEqual(raised.exception.code, 4403)

    def test_regular_user_cannot_open_host_terminal_desktop_or_manage_suites(self):
        self.assertEqual(self._setup_admin().status_code, 200)
        auth_service.create_user("alice", "alicepass1", role="user")
        login = self.client.post(
            "/api/auth/login",
            headers={"Origin": "https://testserver"},
            json={"username": "alice", "password": "alicepass1"},
        )
        self.assertEqual(login.status_code, 200)

        terminal = self.client.get("/api/terminal/open")
        desktop = self.client.get("/api/desktop/vnc/status")
        suite_management = self.client.post(
            "/api/test/suites/add-local",
            headers={"Origin": "https://testserver"},
            json={"path": "/tmp"},
        )

        self.assertEqual(terminal.status_code, 403)
        self.assertEqual(desktop.status_code, 403)
        self.assertEqual(suite_management.status_code, 403)

        for path in ("/api/system/websocket/terminal_browser", "/websockify"):
            self.assertEqual(
                rejected_websocket_messages(self.client, path, origin="https://testserver"),
                [("websocket.close", 4403)],
            )

    def test_regular_user_must_elevate_before_device_burning(self):
        self.assertEqual(self._setup_admin().status_code, 200)
        auth_service.create_user("alice", "alicepass1", role="user")
        login = self.client.post(
            "/api/auth/login",
            headers={"Origin": "https://testserver"},
            json={"username": "alice", "password": "alicepass1"},
        )
        self.assertEqual(login.status_code, 200)

        responses = (
            self.client.post(
                "/api/burn/firmware?devices=ABC",
                headers={"Origin": "https://testserver"},
                files={"firmware_file": ("update.img", b"firmware")},
            ),
            self.client.post(
                "/api/burn/gsi",
                headers={"Origin": "https://testserver"},
                json={
                    "devices": ["ABC"],
                    "script_path": "/tmp/run.sh",
                    "system_img": "/tmp/system.img",
                },
            ),
        )

        for response in responses:
            self.assertEqual(response.status_code, 403)
            self.assertTrue(response.json()["detail"]["elevation_required"])

        for path in (
            "/api/devices/bootloader-lock",
            "/api/devices/bootloader-unlock",
        ):
            response = self.client.post(
                path,
                headers={"Origin": "https://testserver"},
                json={"devices": ["ABC"]},
            )
            self.assertEqual(response.status_code, 403)
            self.assertTrue(response.json()["detail"]["elevation_required"])

        firmware_share = self.client.post(
            "/api/firmware-shares/browse",
            headers={"Origin": "https://testserver"},
            json={"remote": "user@example.test:/firmware"},
        )
        self.assertEqual(firmware_share.status_code, 403)
        self.assertTrue(
            firmware_share.json()["detail"]["elevation_required"]
        )


class CspBoundaryTests(SecurityBoundaryFixtureTests):
    def test_novnc_proxy_pages_get_dedicated_csp(self):
        """noVNC 上游页自带 inline script；代理路径放宽，其余保持严格。"""
        strict = self.client.get("/api/auth/status")
        novnc = self.client.get("/novnc/vnc.html")
        self.assertIn("script-src 'self';", strict.headers["content-security-policy"])
        self.assertIn(
            "script-src 'self' 'unsafe-inline';",
            novnc.headers["content-security-policy"],
        )

    def test_inline_suite_html_uses_opaque_sandbox(self):
        from features.test_execution import suites_api

        class LocalConfigManager:
            def __init__(self, suites_path):
                self.suites_path = suites_path

            def load_config(self):
                return {"suites_path": self.suites_path, "ubuntu_user": "tester"}

            def get_ubuntu_user(self, _config):
                return "tester"

            def is_config_host_local(self, _config):
                return True

        self.assertEqual(self._setup_admin().status_code, 200)
        root = Path(self.tmp.name) / "GMS-Suite"
        tools = root / "android-cts" / "tools"
        report = root / "android-cts" / "results" / "run" / "report.html"
        report.parent.mkdir(parents=True)
        report.write_text("<script>document.title='report'</script>", encoding="utf-8")
        manager = LocalConfigManager(str(root))

        with patch.object(suites_api.runtime.get_runtime(), "config_manager", manager):
            preview = self.client.get(
                "/api/test/suites/download",
                params={
                    "suite_path": str(tools),
                    "path": "results/run/report.html",
                    "inline": "true",
                },
            )
            download = self.client.get(
                "/api/test/suites/download",
                params={
                    "suite_path": str(tools),
                    "path": "results/run/report.html",
                },
            )

        preview_csp = preview.headers["content-security-policy"]
        self.assertEqual(preview.status_code, 200)
        self.assertIn("sandbox allow-scripts", preview_csp)
        self.assertNotIn("allow-same-origin", preview_csp)
        self.assertIn("connect-src 'none'", preview_csp)
        self.assertEqual(preview.headers["referrer-policy"], "no-referrer")
        self.assertIn("no-store", preview.headers["cache-control"])
        self.assertIn("script-src 'self'", download.headers["content-security-policy"])
        self.assertNotIn("sandbox", download.headers["content-security-policy"])


if __name__ == "__main__":
    unittest.main()
