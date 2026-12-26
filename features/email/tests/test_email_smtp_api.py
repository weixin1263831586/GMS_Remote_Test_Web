"""SMTP 管理 API 测试：脱敏回显、admin 门控、密码加密落盘。"""

from __future__ import annotations

import unittest
from unittest import mock

from cryptography.fernet import Fernet

from features.auth import CurrentUser
from features.email.api import (
    SmtpConfigRequest,
    _masked_email_view,
    get_smtp_config,
    save_smtp_config,
    test_smtp_config,
)


ADMIN = CurrentUser(id="u1", username="admin", role="admin")


class SmtpApiTests(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(
            "os.environ",
            {"GMS_SECRET_KEY": Fernet.generate_key().decode("ascii")},
        )
        env.start()
        self.addCleanup(env.stop)

    def _masked(self, response):
        """JSONResponse -> dict（测试断言用）。"""
        import json

        return json.loads(response.body.decode("utf-8"))

    def test_save_then_get_masks_password(self):
        saved: dict = {}

        def fake_update(updates):
            saved.update(updates)
            return True

        with mock.patch(
            "foundation.config.config_manager.load_config", return_value={}
        ), mock.patch(
            "foundation.config.config_manager.update_runtime_config",
            side_effect=fake_update,
        ):
            result = self._masked(save_smtp_config(
                SmtpConfigRequest(
                    smtp_host="smtp.x.com", smtp_port=465,
                    username="ops@x.com", password="plain-secret",
                ),
                admin=ADMIN,
            ))
        self.assertTrue(result["success"])
        self.assertTrue(result["data"]["password_set"])
        email = saved["smtp"]
        self.assertNotIn("password", email)  # 明文永不落盘
        self.assertIn("encrypted_password", email)

    def test_use_ssl_follows_submitted_value_not_port(self):
        # use_ssl 必须按提交值保存，不能只按端口 465 推断。
        saved: dict = {}

        def fake_update(updates):
            saved.update(updates)
            return True

        with mock.patch(
            "foundation.config.config_manager.load_config", return_value={}
        ), mock.patch(
            "foundation.config.config_manager.update_runtime_config",
            side_effect=fake_update,
        ):
            # 非 465 端口 + 显式 SSL。
            self._masked(save_smtp_config(
                SmtpConfigRequest(
                    smtp_host="smtp.x.com", smtp_port=938,
                    username="ops@x.com", use_ssl=True,
                ),
                admin=ADMIN,
            ))
        email = saved["smtp"]
        self.assertTrue(email["use_ssl"])
        self.assertNotIn("use_tls", email)

        with mock.patch(
            "foundation.config.config_manager.load_config", return_value={}
        ), mock.patch(
            "foundation.config.config_manager.update_runtime_config",
            side_effect=fake_update,
        ):
            # 465 端口 + 显式关 SSL（自签/代理场景）→ 记 use_tls。
            self._masked(save_smtp_config(
                SmtpConfigRequest(
                    smtp_host="smtp.x.com", smtp_port=465,
                    username="ops@x.com", use_ssl=False,
                ),
                admin=ADMIN,
            ))
        email = saved["smtp"]
        self.assertFalse(email["use_ssl"])
        self.assertTrue(email["use_tls"])

    def test_mask_keeps_existing_password(self):
        existing = {"redmine_dashboard": {"email": {
            "smtp_host": "old.x.com",
            "encrypted_password": "gAAAA",
        }}}

        with mock.patch(
            "foundation.config.config_manager.load_config",
            side_effect=[existing, existing],
        ), mock.patch(
            "foundation.config.config_manager.update_runtime_config",
            return_value=True,
        ):
            result = self._masked(save_smtp_config(
                SmtpConfigRequest(smtp_host="new.x.com", password="***"),
                admin=ADMIN,
            ))
        self.assertTrue(result["success"])
        self.assertTrue(result["data"]["password_set"])

    def test_get_requires_authentication(self):
        with mock.patch(
            "features.email.api.require_authenticated_user",
            side_effect=PermissionError("unauthenticated"),
        ), self.assertRaises(PermissionError):
            get_smtp_config(mock.MagicMock())

    def test_save_failure_is_unavailable(self):
        with mock.patch(
            "foundation.config.config_manager.load_config", return_value={}
        ), mock.patch(
            "foundation.config.config_manager.update_runtime_config",
            return_value=False,
        ):
            response = save_smtp_config(
                SmtpConfigRequest(smtp_host="smtp.x.com", username="ops@x.com"),
                admin=ADMIN,
            )
        self.assertEqual(response.status_code, 503)
        self.assertFalse(self._masked(response)["success"])

    def test_invalid_username_rejected(self):
        with mock.patch(
            "foundation.config.config_manager.load_config", return_value={}
        ):
            result = self._masked(save_smtp_config(
                SmtpConfigRequest(smtp_host="h", username="not-an-email"),
                admin=ADMIN,
            ))
        self.assertFalse(result["success"])

    def test_enabled_toggle_persists_and_defaults_to_true(self):
        saved: dict = {}

        def fake_update(updates):
            saved.update(updates)
            return True

        with mock.patch(
            "foundation.config.config_manager.load_config", return_value={}
        ), mock.patch(
            "foundation.config.config_manager.update_runtime_config",
            side_effect=fake_update,
        ):
            result = self._masked(save_smtp_config(
                SmtpConfigRequest(
                    smtp_host="smtp.x.com", username="ops@x.com", enabled=False,
                ),
                admin=ADMIN,
            ))
        self.assertTrue(result["success"])
        self.assertFalse(result["data"]["enabled"])
        self.assertFalse(saved["smtp"]["enabled"])

        # None = 不修改现有值；回读走 resolve 语义（缺省视为开启）。
        with mock.patch(
            "foundation.config.config_manager.load_config", return_value={}
        ), mock.patch(
            "foundation.config.config_manager.update_runtime_config",
            side_effect=fake_update,
        ):
            result = self._masked(save_smtp_config(
                SmtpConfigRequest(smtp_host="smtp.x.com", username="ops@x.com"),
                admin=ADMIN,
            ))
        self.assertTrue(result["data"]["enabled"])
        self.assertNotIn("enabled", saved["smtp"])

    def test_save_global_smtp_is_visible_to_background_resolve_email_config(self):
        """端到端防回归：POST /api/email/smtp 保存后，后台 manager=None 立即生效且停发开关有效。"""
        from features.email.config import resolve_email_config

        runtime_store: dict = {}

        def fake_update(updates):
            runtime_store.update(updates)
            return True

        with mock.patch(
            "foundation.config.config_manager.load_config",
            side_effect=lambda: dict(runtime_store),
        ), mock.patch(
            "foundation.config.config_manager.update_runtime_config",
            side_effect=fake_update,
        ):
            self._masked(save_smtp_config(
                SmtpConfigRequest(
                    smtp_host="smtp.global.test",
                    smtp_port=465,
                    username="ops@global.test",
                    password="secret-code",
                    enabled=False,
                ),
                admin=ADMIN,
            ))
            resolved = resolve_email_config(None)

        self.assertEqual(resolved["smtp_host"], "smtp.global.test")
        self.assertEqual(resolved["username"], "ops@global.test")
        self.assertFalse(resolved["enabled"])
        self.assertTrue(resolved.get("encrypted_password"))

    def test_legacy_plaintext_password_does_not_report_password_set(self):
        view = _masked_email_view({"smtp_host": "smtp.x.com", "password": "legacy-plain"})
        self.assertFalse(view["password_set"])

    def test_probe_smtp_endpoint_success_and_auth_failure(self):
        import asyncio
        import smtplib

        stored = {
            "smtp": {
                "smtp_host": "smtp.x.com",
                "smtp_port": 465,
                "username": "ops@x.com",
                "from_addr": "ops@x.com",
                "use_ssl": True,
            }
        }
        with mock.patch(
            "foundation.config.config_manager.load_config", return_value=stored
        ), mock.patch("features.email.transport.smtplib.SMTP_SSL") as smtp_cls:
            smtp = smtp_cls.return_value.__enter__.return_value
            res = self._masked(asyncio.run(test_smtp_config(None, admin=ADMIN)))
            self.assertTrue(res["success"])
            smtp.ehlo.assert_called_once()
            smtp.noop.assert_called_once()
            smtp.sendmail.assert_not_called()

        with mock.patch(
            "foundation.config.config_manager.load_config", return_value=stored
        ), mock.patch("features.email.transport.smtplib.SMTP_SSL") as smtp_cls:
            smtp = smtp_cls.return_value.__enter__.return_value
            smtp.login.side_effect = smtplib.SMTPAuthenticationError(535, b"bad auth")
            resp = asyncio.run(
                test_smtp_config(
                    SmtpConfigRequest(
                        smtp_host="smtp.x.com",
                        smtp_port=465,
                        username="ops@x.com",
                        password="wrong",
                    ),
                    admin=ADMIN,
                )
            )
            self.assertEqual(resp.status_code, 503)
            body = self._masked(resp)
            self.assertFalse(body["success"])
            self.assertIn("SMTP认证失败", body["error"])


if __name__ == "__main__":
    unittest.main()
