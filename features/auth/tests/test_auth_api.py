import shutil
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from features.auth import auth_service
from features.auth.api import _request_source_ip
from features.auth.tests._auth_fixture import AuthApiMixin
from foundation.config import config_manager


class AuthApiTests(AuthApiMixin, unittest.TestCase):
    def test_current_user_supports_anonymous_client_identity_in_development(self):
        response = self.client.get("/api/users/current")

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["user"])
        self.assertTrue(response.json()["client_id"])

    def test_anonymous_user_cannot_modify_or_list_sensitive_config(self):
        self.assertEqual(
            self.client.post('/api/config/update', json={'local_server': 'x@y'}).status_code,
            401,
        )
        self.assertEqual(
            self.client.get('/api/config/client-ssh-credentials').status_code,
            401,
        )
        self.assertEqual(
            self.client.post(
                '/api/config/client-ssh-credentials',
                json={'device_host': 'user@192.0.2.1', 'password': 'secret'},
            ).status_code,
            401,
        )

    def test_setup_creates_admin_session_and_header_cannot_spoof_identity(self):
        setup = self.client.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "strongpass1", "display_name": "Admin"},
        )
        self.assertEqual(setup.status_code, 200)
        setup_payload = setup.json()
        self.assertEqual(setup_payload["user"]["role"], "admin")

        response = self.client.get(
            "/api/users/current",
            headers={"X-Client-Username": "attacker"},
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["client_id"], setup_payload["user"]["id"])
        self.assertNotEqual(payload["client_id"], "attacker")
        # Host metadata is separate from the authenticated platform account.
        self.assertNotEqual(payload["username"], "attacker")
        self.assertEqual(payload["user"]["username"], "admin")
        self.assertEqual(payload["user"]["id"], setup_payload["user"]["id"])
        self.assertEqual(payload["user"]["role"], "admin")

    def test_login_after_setup(self):
        self.client.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "strongpass1"},
        )
        self.client.post("/api/auth/logout")

        login = self.client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "strongpass1"},
        )

        self.assertEqual(login.status_code, 200)
        self.assertTrue(login.json()["authenticated"])

    def test_client_login_uses_host_scoped_ssh_credential_as_user_identity(self):
        with patch.object(
            config_manager,
            "find_device_host_password",
            return_value="windows-lock-password",
        ), patch(
            "features.auth.api._request_source_ip",
            return_value="172.16.14.66",
        ):
            login = self.client.post(
                "/api/auth/login",
                json={
                    "username": "hcq@172.16.14.66",
                    "password": "windows-lock-password",
                },
            )

        self.assertEqual(login.status_code, 200)
        self.assertEqual(login.json()["user"]["username"], "hcq@172.16.14.66")
        self.assertEqual(login.json()["user"]["role"], "user")
        account = login.json()["user"]
        self.assertRegex(account["id"], r"^usr_[0-9a-f]{32}$")
        self.assertEqual(account["resource_owner_id"], account["id"])

    def test_client_ssh_login_target_must_match_request_source_ip(self):
        """登录的 SSH 目标只能是请求来源 IP，不能探测任意内网地址。"""
        with patch.object(
            config_manager,
            "find_device_host_password",
            return_value=None,
        ), patch(
            "features.auth.api._request_source_ip",
            return_value="10.1.1.5",
        ), patch(
            "features.auth.api._client_ssh_authenticator",
            return_value=(True, "user", None),
        ) as detect:
            same_host = self.client.post(
                "/api/auth/login",
                json={"username": "user@10.1.1.5", "password": "pw"},
            )
            self.assertEqual(same_host.status_code, 200)
            detect.assert_called_once_with("10.1.1.5", "user", "pw")

    def test_client_ssh_login_rejects_empty_password_even_with_saved_mapping(self):
        """空密码不得借 detect_username 的已存映射回退（无凭据校验）通过登录。"""
        with patch.object(
            config_manager,
            "find_device_host_password",
            return_value=None,
        ), patch(
            "features.auth.api._request_source_ip",
            return_value="10.1.1.5",
        ), patch(
            "features.auth.api._client_ssh_authenticator",
            return_value=(True, "user", None),
        ) as detect:
            login = self.client.post(
                "/api/auth/login",
                json={"username": "user@10.1.1.5", "password": ""},
            )

        self.assertEqual(login.status_code, 401)
        # 空密码根本不应到达认证器（真实接线是 detect_username，其
        # 已存映射回退对空密码直接返回成功）。
        detect.assert_not_called()

    def test_client_ssh_login_rejects_foreign_target_ip(self):
        with patch.object(
            config_manager,
            "find_device_host_password",
            return_value=None,
        ), patch(
            "features.auth.api._request_source_ip",
            return_value="10.1.1.5",
        ), patch(
            "features.auth.api._client_ssh_authenticator",
        ) as detect:
            other_host = self.client.post(
                "/api/auth/login",
                json={"username": "user@10.1.1.6", "password": "pw"},
            )
            loopback = self.client.post(
                "/api/auth/login",
                json={"username": "root@127.0.0.1", "password": "pw"},
            )

        self.assertEqual(other_host.status_code, 401)
        self.assertEqual(loopback.status_code, 401)
        # 任意目标与回环地址都不允许触发 Controller 发起 SSH 连接。
        detect.assert_not_called()

    def test_ip_only_client_login_is_rejected_even_with_known_host_mapping(self):
        with patch.object(
            config_manager,
            "load_config",
            return_value={"client_hosts": {"172.16.14.65": "cp2-share"}},
        ), patch.object(
            config_manager,
            "find_device_host_password",
            return_value=None,
        ), patch(
            "features.auth.api._client_ssh_authenticator",
            return_value=(True, "cp2-share", None),
        ) as detect:
            login = self.client.post(
                "/api/auth/login",
                json={
                    "username": "172.16.14.65",
                    "password": "windows-lock-password",
                },
            )

        self.assertEqual(login.status_code, 401)
        self.assertIn(
            "SSH用户名@客户端IP",
            login.json()["error"],
        )
        detect.assert_not_called()

    def test_admin_user_list_reports_real_accounts_and_active_sessions(self):
        setup = self.client.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "strongpass1"},
        )
        self.assertEqual(setup.status_code, 200)
        auth_service.create_user("alice", "alicepass1", role="user")

        response = self.client.get("/api/auth/users")

        self.assertEqual(response.status_code, 200)
        users = {item["username"]: item for item in response.json()["users"]}
        self.assertEqual(set(users), {"admin", "alice"})
        self.assertGreaterEqual(users["admin"]["active_session_count"], 1)
        self.assertEqual(users["alice"]["active_session_count"], 0)

    def test_auth_status_recreates_schema_after_data_directory_is_deleted(self):
        setup = self.client.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "strongpass1"},
        )
        self.assertEqual(setup.status_code, 200)

        shutil.rmtree(self.tmp.name)

        status = self.client.get("/api/auth/status")

        self.assertEqual(status.status_code, 200)
        self.assertFalse(status.json()["authenticated"])
        self.assertTrue(status.json()["setup_required"])
        self.assertFalse(status.json()["bootstrap_token_required"])
        with sqlite3.connect(auth_service.db_path) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
        self.assertTrue(auth_service._REQUIRED_TABLES.issubset(tables))

    def test_admin_account_management_uses_role_authority_and_revokes_sessions(self):
        setup = self.client.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "strongpass1"},
        )
        self.assertEqual(setup.status_code, 200)
        self.assertTrue(setup.json()["elevated"])
        self.assertIsNotNone(setup.json()["elevated_until"])
        created = self.client.post(
            "/api/auth/users",
            json={
                "username": "operator",
                "password": "operator-pass",
                "role": "device_operator",
            },
        )
        self.assertEqual(created.status_code, 200)
        operator_id = created.json()["user"]["id"]
        self.assertIn("devices.lease", created.json()["user"]["permissions"])

        self.client.post("/api/auth/logout")
        login = self.client.post(
            "/api/auth/login",
            json={"username": "operator", "password": "operator-pass"},
        )
        self.assertEqual(login.status_code, 200)
        operator_cookie = self.client.cookies.get("gms_session")

        self.client.cookies.clear()
        self.client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "strongpass1"},
        )
        self.client.post(
            "/api/auth/elevate",
            json={"username": "admin", "password": "strongpass1"},
        )
        disabled = self.client.patch(
            f"/api/auth/users/{operator_id}",
            json={"disabled": True},
        )
        self.assertEqual(disabled.status_code, 200)

        self.client.cookies.clear()
        self.client.cookies.set("gms_session", operator_cookie)
        status = self.client.get("/api/auth/status")
        self.assertFalse(status.json()["authenticated"])

    def test_last_active_admin_cannot_be_disabled(self):
        setup = self.client.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "strongpass1"},
        )
        admin_id = setup.json()["user"]["id"]
        self.client.post(
            "/api/auth/elevate",
            json={"username": "admin", "password": "strongpass1"},
        )

        response = self.client.patch(
            f"/api/auth/users/{admin_id}",
            json={"disabled": True},
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("最后一个管理员", response.json()["error"])

    def _setup_admin_and_user(self):
        """Create an admin (via setup) + a normal user, return session cookies."""
        self.client.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "strongpass1"},
        )
        auth_service.create_user("alice", "alicepass1", role="user")
        admin_cookie = self.client.cookies.get("gms_session")
        self.client.post("/api/auth/logout")
        self.client.post("/api/auth/login", json={"username": "alice", "password": "alicepass1"})
        user_cookie = self.client.cookies.get("gms_session")
        return admin_cookie, user_cookie

    def _set_session(self, cookie_value):
        # Avoid a second hostless cookie alongside TestClient's domain cookie.
        self.client.cookies.clear()
        if cookie_value:
            self.client.cookies.set("gms_session", cookie_value)

    def test_admin_has_authority_immediately_after_setup_and_login(self):
        setup = self.client.post(
            "/api/auth/setup", json={"username": "admin", "password": "strongpass1"},
        )
        self.assertTrue(setup.json()["elevated"])
        self.assertIsNotNone(setup.json()["elevated_until"])
        self.assertEqual(self.client.get("/api/auth/roles").status_code, 200)
        self.client.post("/api/auth/logout")
        login = self.client.post(
            "/api/auth/login", json={"username": "admin", "password": "strongpass1"},
        )
        self.assertTrue(login.json()["elevated"])
        status = self.client.get("/api/auth/status").json()
        self.assertTrue(status["elevated"])
        self.assertIsNotNone(status["elevated_until"])
        self.assertEqual(self.client.get("/api/auth/roles").status_code, 200)

    def test_user_temporary_elevation_expires_and_clears_on_new_session(self):
        _admin_cookie, user_cookie = self._setup_admin_and_user()
        self._set_session(user_cookie)
        elevated = self.client.post(
            "/api/auth/elevate", json={"username": "admin", "password": "strongpass1"},
        )
        self.assertEqual(elevated.status_code, 200)
        status = self.client.get("/api/auth/status").json()
        self.assertTrue(status["elevated"])
        elevated_until = datetime.fromisoformat(status["elevated_until"])
        now = datetime.now(timezone.utc)
        self.assertGreater(elevated_until, now)
        self.assertLessEqual(elevated_until, now + timedelta(minutes=30))
        self.client.post("/api/auth/logout")
        self.client.post("/api/auth/login", json={"username": "alice", "password": "alicepass1"})
        self.assertFalse(self.client.get("/api/auth/status").json()["elevated"])

    def test_explicit_elevation_reset_clears_sudo_and_temporary_grants(self):
        admin_cookie, user_cookie = self._setup_admin_and_user()
        self._set_session(user_cookie)
        self.assertEqual(self.client.post(
            "/api/auth/elevate", json={"username": "admin", "password": "strongpass1"},
        ).status_code, 200)
        reset = self.client.post("/api/auth/elevation/reset")
        self.assertFalse(reset.json()["elevated"])
        status = self.client.get("/api/auth/status").json()
        self.assertTrue(status["authenticated"])
        self.assertFalse(status["elevated"])
        self._set_session(admin_cookie)
        # The original admin cookie was revoked by logout; log in again.
        self.client.post("/api/auth/login", json={"username": "admin", "password": "strongpass1"})
        # Under Admin Sudo Mode, explicit reset drops the admin's active Sudo window
        # while preserving their admin role (and allowing re-elevation).
        self.assertFalse(self.client.post("/api/auth/elevation/reset").json()["elevated"])
        self.assertFalse(self.client.get("/api/auth/status").json()["elevated"])
        self.assertEqual(self.client.get("/api/auth/roles").status_code, 200)
        re_elev = self.client.post(
            "/api/auth/elevate", json={"username": "admin", "password": "strongpass1"},
        )
        self.assertEqual(re_elev.status_code, 200)
        self.assertTrue(re_elev.json()["elevated"])
        self.assertIsNotNone(re_elev.json()["elevated_until"])

    def test_elevate_rotates_session_token_and_revokes_old_cookie(self):
        _admin_cookie, user_cookie = self._setup_admin_and_user()
        self._set_session(user_cookie)
        elev = self.client.post(
            "/api/auth/elevate", json={"username": "admin", "password": "strongpass1"},
        )
        self.assertEqual(elev.status_code, 200)
        new_cookie = elev.cookies.get("gms_session")
        self.assertTrue(new_cookie)
        self.assertNotEqual(new_cookie, user_cookie)
        # Old pre-elevation cookie must be invalidated immediately.
        self._set_session(user_cookie)
        self.assertFalse(self.client.get("/api/auth/status").json()["authenticated"])
        # Rotated cookie must carry the active elevation grant.
        self._set_session(new_cookie)
        status = self.client.get("/api/auth/status").json()
        self.assertTrue(status["authenticated"])
        self.assertTrue(status["elevated"])

    def test_require_account_admin_rejects_non_admin_without_elevation_loop(self):
        _admin_cookie, user_cookie = self._setup_admin_and_user()
        self._set_session(user_cookie)
        resp = self.client.post(
            "/api/auth/users",
            json={"username": "bob", "password": "bobpass123", "role": "user"},
        )
        self.assertEqual(resp.status_code, 403)
        detail = resp.json()["detail"]
        self.assertEqual(detail.get("message"), "Account administrator required")
        self.assertNotIn("elevation_required", detail)

    def test_normal_user_not_elevated_and_blocked_from_sensitive_endpoint(self):
        _admin_cookie, user_cookie = self._setup_admin_and_user()
        self._set_session(user_cookie)

        self.assertFalse(self.client.get("/api/auth/status").json()["elevated"])
        resp = self.client.request("DELETE", "/api/users/remove", json={"ip": "1.2.3.4"})
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(resp.json()["detail"]["elevation_required"])

    def test_elevation_rejects_non_admin(self):
        _admin_cookie, user_cookie = self._setup_admin_and_user()
        self._set_session(user_cookie)
        # A normal user cannot elevate even with their own correct password.
        elev = self.client.post(
            "/api/auth/elevate",
            json={"username": "alice", "password": "alicepass1"},
        )
        self.assertEqual(elev.status_code, 403)
        self.assertFalse(elev.json().get("elevated", False))

    def test_client_session_can_be_elevated_by_admin_without_changing_client_role(self):
        _admin_cookie, user_cookie = self._setup_admin_and_user()
        self._set_session(user_cookie)

        elev = self.client.post(
            "/api/auth/elevate",
            json={"username": "admin", "password": "strongpass1"},
        )

        self.assertEqual(elev.status_code, 200)
        self.assertTrue(elev.json()["elevated"])
        self.assertTrue(elev.json()["admin_verified"])
        self.assertEqual(elev.json()["user"]["username"], "alice")
        self.assertEqual(elev.json()["user"]["role"], "user")
        self.assertEqual(elev.json()["user"]["resource_owner_id"], elev.json()["user"]["id"])
        rotated_cookie = elev.cookies.get("gms_session")
        self.assertTrue(rotated_cookie)
        self.assertNotEqual(rotated_cookie, user_cookie)
        self._set_session(rotated_cookie)
        self.assertEqual(self.client.get("/api/auth/status").json()["user"]["role"], "user")
        self.assertIsNone(auth_service.get_elevation_grant(user_cookie))
        grant = auth_service.get_elevation_grant(rotated_cookie)
        self.assertIsNotNone(grant)
        self.assertEqual(grant["elevated_by_user_id"], auth_service.get_enabled_user("admin").id)

    def test_disabling_authorizing_admin_revokes_existing_grants(self):
        _admin_cookie, user_cookie = self._setup_admin_and_user()
        auth_service.create_user("backup-admin", "backup-pass-2026", role="admin")
        self._set_session(user_cookie)
        elevated = self.client.post(
            "/api/auth/elevate", json={"username": "admin", "password": "strongpass1"},
        )
        self.assertEqual(elevated.status_code, 200)
        admin_id = auth_service.get_enabled_user("admin").id
        auth_service.update_user(admin_id, disabled=True)
        self.assertFalse(self.client.get("/api/auth/status").json()["elevated"])
        auth_service.update_user(admin_id, disabled=False)
        status = self.client.get("/api/auth/status").json()
        self.assertFalse(status["elevated"])
        self.assertEqual(status["user"]["username"], "alice")

    def test_anonymous_development_step_up_creates_admin_session(self):
        self.client.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "strongpass1"},
        )
        self.client.post("/api/auth/logout")

        elev = self.client.post(
            "/api/auth/elevate",
            json={"username": "admin", "password": "strongpass1"},
        )

        self.assertEqual(elev.status_code, 200)
        self.assertTrue(elev.json()["elevated"])
        self.assertEqual(elev.json()["user"]["role"], "admin")
        status = self.client.get("/api/auth/status").json()
        self.assertTrue(status["authenticated"])
        self.assertTrue(status["elevated"])

    def test_login_failures_are_rate_limited_persistently(self):
        self.client.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "strongpass1"},
        )
        self.client.post("/api/auth/logout")

        with patch("foundation.auth.rate_limit.AUTH_MAX_ACCOUNT_IP_FAILURES", 2):
            first = self.client.post(
                "/api/auth/login",
                json={"username": "admin", "password": "wrong-password"},
            )
            blocked = self.client.post(
                "/api/auth/login",
                json={"username": "admin", "password": "wrong-password"},
            )
            still_blocked = self.client.post(
                "/api/auth/login",
                json={"username": "admin", "password": "strongpass1"},
            )

        self.assertEqual(first.status_code, 401)
        self.assertEqual(blocked.status_code, 429)
        self.assertTrue(int(blocked.headers["Retry-After"]) > 0)
        self.assertEqual(still_blocked.status_code, 429)

    def test_client_ssh_unreachable_login_returns_install_guide(self):
        with patch.object(
            config_manager,
            "find_device_host_password",
            return_value=None,
        ), patch(
            "features.auth.api._request_source_ip",
            return_value="172.16.14.188",
        ), patch(
            "features.auth.api._client_ssh_authenticator",
            return_value=(
                False,
                "",
                "SSH 连接被拒绝：172.16.14.188 未开启 SSH 服务（端口 22）",
            ),
        ):
            login = self.client.post(
                "/api/auth/login",
                json={
                    "username": "hjf@172.16.14.188",
                    "password": "whatever",
                },
            )

        self.assertEqual(login.status_code, 401)
        body = login.json()
        self.assertEqual(body["error_code"], "client_ssh_unavailable")
        self.assertIn("未开启 SSH 服务", body["error"])
        self.assertIn("Add-WindowsCapability", body["install_guide"])

    def test_client_ssh_host_key_mismatch_surfaces_trust_error(self):
        """主机密钥不匹配（客户端重装系统）不是密码错误，须透出信任类错误。"""
        with patch.object(
            config_manager,
            "find_device_host_password",
            return_value=None,
        ), patch(
            "features.auth.api._request_source_ip",
            return_value="172.16.14.94",
        ), patch(
            "features.auth.api._client_ssh_authenticator",
            return_value=(
                False,
                "",
                "客户端 SSH 主机密钥校验失败：客户端可能重装过系统或更换了"
                " SSH 服务端，请管理员核对客户端主机密钥指纹并更新"
                " known_hosts 信任记录",
            ),
        ):
            login = self.client.post(
                "/api/auth/login",
                json={
                    "username": "qiujian@172.16.14.94",
                    "password": "whatever",
                },
            )

        self.assertEqual(login.status_code, 401)
        body = login.json()
        self.assertEqual(body["error_code"], "client_host_key_changed")
        self.assertIn("主机密钥", body["error"])
        self.assertNotIn("install_guide", body)
        self.assertNotEqual(body["error"], "用户名或密码错误")

    def test_client_ssh_wrong_password_keeps_generic_login_error(self):
        with patch.object(
            config_manager,
            "find_device_host_password",
            return_value=None,
        ), patch(
            "features.auth.api._request_source_ip",
            return_value="172.16.14.188",
        ), patch(
            "features.auth.api._client_ssh_authenticator",
            return_value=(False, "", "SSH 认证失败：请检查用户名和密码是否正确"),
        ):
            login = self.client.post(
                "/api/auth/login",
                json={
                    "username": "hjf@172.16.14.188",
                    "password": "wrong",
                },
            )

        self.assertEqual(login.status_code, 401)
        body = login.json()
        self.assertNotIn("error_code", body)
        self.assertNotIn("install_guide", body)
        self.assertEqual(body["error"], "用户名或密码错误")

    def test_client_ssh_status_is_public_and_warns_when_unreachable(self):
        with patch("socket.create_connection", side_effect=OSError("connection refused")):
            response = self.client.get("/api/auth/client-ssh-status")

        # 未登录也能访问（公开路径），且附带回连失败提示与安装指南。
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertFalse(body["ssh_reachable"])
        self.assertIn("OpenSSH Server", body["hint"])
        self.assertIn("Add-WindowsCapability", body["install_guide"])

    def test_client_ssh_status_reachable_omits_guide(self):
        class _Conn:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with patch("socket.create_connection", return_value=_Conn()):
            response = self.client.get("/api/auth/client-ssh-status")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["ssh_reachable"])
        self.assertNotIn("install_guide", body)
        self.assertNotIn("hint", body)

    def test_client_ssh_status_reuses_short_lived_source_probe(self):
        with patch("socket.create_connection", side_effect=OSError("connection refused")) as connect:
            first = self.client.get("/api/auth/client-ssh-status")
            second = self.client.get("/api/auth/client-ssh-status")

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertFalse(first.json()["ssh_reachable"])
        self.assertFalse(second.json()["ssh_reachable"])
        connect.assert_called_once()


class AuthStatusFieldTests(AuthApiMixin, unittest.TestCase):
    def test_auth_status_reports_principal_type_and_credential_mode(self):
        """status 需要直接暴露 principal_type/credential_mode。"""
        self.client.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "strongpass1"},
        )
        self.client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "strongpass1"},
        )
        status = self.client.get("/api/auth/status").json()
        self.assertTrue(status["authenticated"])
        self.assertEqual(status["principal_type"], "user")
        self.assertEqual(status["credential_mode"], "session_cookie")
        # authenticated=true 时不应再要求出示凭据；needs_authentication
        # 是 auth_required（部署策略）与登录态的派生，避免两字段同 true 误读。
        self.assertFalse(status["needs_authentication"])


@pytest.mark.parametrize('peer,forwarded,expected', [
    ('127.0.0.1', '192.0.2.2', '192.0.2.2'),
    ('127.0.0.1', '192.0.2.3', '192.0.2.3'),
    ('198.51.100.9', '192.0.2.2', '198.51.100.9'),
])
def test_login_ip_binding_and_rate_limits_share_trusted_proxy_resolution(peer, forwarded, expected):
    request = SimpleNamespace(client=SimpleNamespace(host=peer), headers={'X-Forwarded-For': forwarded})
    with patch('foundation.net.networking._load_trusted_proxies_config', return_value=['127.0.0.1/32']):
        assert _request_source_ip(request) == expected


if __name__ == "__main__":
    unittest.main()
