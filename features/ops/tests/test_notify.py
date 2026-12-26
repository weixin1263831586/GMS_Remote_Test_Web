"""Notification transport tests (phase 2): formats, signature, dispatch."""

import hashlib
import hmac
import unittest
from unittest import mock
from urllib.error import HTTPError

from features.ops.notify import (
    _webhook_payload,
    load_ops_alerts_config,
    notify_incident,
    send_webhook,
)


class FormatTests(unittest.TestCase):
    def test_generic_payload_wraps_incident(self):
        payload = _webhook_payload({"kind": "disk_pressure"}, "generic")
        self.assertEqual(payload["source"], "gms-ats-ops")
        self.assertEqual(payload["incident"]["kind"], "disk_pressure")

    def test_wecom_dingtalk_feishu_envelopes(self):
        self.assertEqual(_webhook_payload({}, "wecom")["msgtype"], "markdown")
        dingtalk = _webhook_payload({}, "dingtalk")
        self.assertEqual(dingtalk["msgtype"], "markdown")
        self.assertIn("text", dingtalk["markdown"])
        self.assertEqual(_webhook_payload({}, "feishu")["msg_type"], "text")


class WebhookTests(unittest.TestCase):
    def setUp(self):
        dns = mock.patch(
            "foundation.net.outbound.socket.getaddrinfo",
            return_value=[(0, 0, 0, "", ("93.184.215.14", 443))],
        )
        dns.start()
        self.addCleanup(dns.stop)
        outbound = mock.patch("features.ops.notify.open_outbound")
        self.open = outbound.start()
        self.addCleanup(outbound.stop)
        self.open.return_value.__enter__.return_value.status = 200

    def test_unsigned_request_uses_pinned_target(self):
        result = send_webhook({"kind": "k"}, {"webhook_url": "https://example/hook"})
        request, target = self.open.call_args.args
        self.assertTrue(result["sent"])
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.full_url, target.url)
        self.assertEqual(target.addresses, ("93.184.215.14",))
        self.assertIsNone(request.get_header("X-gms-ops-signature"))
        self.open.return_value.__exit__.assert_called_once()

    def test_signature_present_with_token_file(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            token_path = Path(tmp) / "token"
            token_path.write_bytes(b"sekret")
            result = send_webhook(
                {"kind": "k"},
                {"webhook_url": "https://example/hook", "webhook_token_file": str(token_path)},
            )
        self.assertTrue(result["sent"])
        request = self.open.call_args.args[0]
        expected = hmac.new(b"sekret", request.data, hashlib.sha256).hexdigest()
        self.assertEqual(request.get_header("X-gms-ops-signature"), f"sha256={expected}")

    def test_missing_url_is_skipped(self):
        self.assertEqual(
            send_webhook({}, {"webhook_url": ""})["reason"], "no webhook_url"
        )
        self.open.assert_not_called()

    def test_http_errors_and_redirects_are_reported_as_unsent(self):
        url = "https://example/hook"
        for code in (302, 500):
            with self.subTest(code=code):
                body = mock.Mock()
                self.open.side_effect = HTTPError(url, code, "", {}, body)
                result = send_webhook({}, {"webhook_url": url})
                self.assertFalse(result["sent"])
                self.assertEqual(result["status_code"], code)
                body.close.assert_called_once()

    def test_private_https_and_non_loopback_localhost_are_blocked(self):
        for address, url in (
            ("192.168.1.4", "https://example/hook"),
            ("93.184.215.14", "http://localhost:9000/hook"),
        ):
            with self.subTest(url=url), mock.patch(
                "foundation.net.outbound.socket.getaddrinfo",
                return_value=[(0, 0, 0, "", (address, 0))],
            ):
                self.assertFalse(send_webhook({}, {"webhook_url": url})["sent"])
        self.open.assert_not_called()


class DispatchTests(unittest.TestCase):
    def test_disabled_config_sends_nothing(self):
        result = notify_incident({"kind": "k"}, cfg={"enabled": False})
        self.assertFalse(result["ok"])
        self.assertEqual(result["sent"], [])
        self.assertEqual(result["reason"], "ops alerts disabled")

    def test_enabled_config_calls_webhook(self):
        with mock.patch(
            "features.ops.notify.send_webhook", return_value={"sent": True}
        ) as hook:
            result = notify_incident(
                {"kind": "k"},
                cfg={"enabled": True, "webhook_url": "https://x", "email_to": ""},
            )
        self.assertTrue(result["ok"])
        hook.assert_called_once()

    def test_env_overrides(self):
        with mock.patch.dict("os.environ", {
            "GMS_OPS_ALERTS_ENABLED": "1",
            "GMS_OPS_ALERTS_MIN_FREE_GB": "42.5",
            "GMS_OPS_ALERTS_CONSECUTIVE_FAILURES": "5",
        }), mock.patch(
            "foundation.config.config_manager",
        ) as config_manager:
            config_manager.load_config.return_value = {}
            cfg = load_ops_alerts_config()
        self.assertTrue(cfg["enabled"])
        self.assertEqual(cfg["min_free_gb"], 42.5)
        self.assertEqual(cfg["consecutive_failure_threshold"], 5)


class WebhookUrlGuardTests(unittest.TestCase):
    """webhook 出站 URL 基础校验（scheme/host/禁重定向）。"""

    def test_plain_http_remote_rejected(self):
        result = send_webhook(
            {"kind": "k"},
            {"webhook_url": "http://10.0.0.5/hook", "webhook_format": "generic",
             "webhook_token_file": ""},
        )
        self.assertFalse(result["sent"])
        self.assertIn("plain http", result["reason"])

    def test_ftp_and_missing_host_rejected(self):
        for url in ("ftp://example/hook", "https:///hook"):
            result = send_webhook(
                {"kind": "k"},
                {"webhook_url": url, "webhook_format": "generic",
                 "webhook_token_file": ""},
            )
            self.assertFalse(result["sent"], url)

    def test_localhost_http_allowed(self):
        with mock.patch("features.ops.notify.open_outbound") as opener:
            opener.return_value.__enter__.return_value.status = 200
            result = send_webhook({"kind": "k"}, {"webhook_url": "http://127.0.0.1:9000/hook"})
        self.assertTrue(result["sent"])
        self.assertEqual(opener.call_args.args[1].addresses, ("127.0.0.1",))
        self.assertEqual(opener.call_args.args[1].port, 9000)

    def test_bad_numeric_config_falls_back_to_defaults(self):
        with mock.patch.dict("os.environ", {
            "GMS_OPS_ALERTS_SUPPRESS_MINUTES": "not-a-number",
            "GMS_OPS_ALERTS_MIN_FREE_GB": "",
            "GMS_OPS_ALERTS_CONSECUTIVE_FAILURES": "abc",
        }), mock.patch(
            "foundation.config.config_manager",
        ) as config_manager:
            config_manager.load_config.return_value = {}
            cfg = load_ops_alerts_config()
        self.assertEqual(cfg["suppress_minutes"], 60)
        self.assertEqual(cfg["min_free_gb"], 20.0)
        self.assertEqual(cfg["consecutive_failure_threshold"], 3)


if __name__ == "__main__":
    unittest.main()
