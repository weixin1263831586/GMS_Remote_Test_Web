from __future__ import annotations

import asyncio
import json
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from starlette.requests import Request

from features.system.security_audit_utils import summarize_audit_request
from foundation.security.audit import SecurityAuditLogger


class SecurityAuditIntegrityTests(unittest.TestCase):
    def test_embedded_credentials_are_redacted_from_freeform_values(self):
        audit = SecurityAuditLogger.__new__(SecurityAuditLogger)
        raw = (
            'password=hunter2 Bearer bearer-token '
            'https://operator:url-secret@example.test '
            'api_key="service-key" sk-model-secret'
        )

        sanitized = audit.sanitize_value('error', raw)

        for secret in (
            'hunter2',
            'bearer-token',
            'operator:url-secret',
            'service-key',
            'sk-model-secret',
        ):
            self.assertNotIn(secret, sanitized)
        self.assertIn('***REDACTED***', sanitized)

    def test_malformed_json_preview_is_redacted(self):
        audit = SecurityAuditLogger.__new__(SecurityAuditLogger)

        summary = audit.summarize_json_body(
            b'{"password":"customer-secret", "broken":'
        )

        self.assertNotIn('customer-secret', summary['preview'])
        self.assertIn('***REDACTED***', summary['preview'])

    def test_deep_query_cannot_drop_a_signed_audit_event(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            "os.environ",
            {"GMS_AUDIT_HMAC_KEY": "a" * 64, "GMS_ENV": "production"},
        ):
            path = Path(tmp) / "audit.jsonl"
            audit = SecurityAuditLogger(str(path))
            for nested in ("[" * 1500, '{"nested":' * 1100):
                query = {"q": "response: " + nested, "access_token": "private-value"}
                request = Request({
                    "type": "http", "method": "GET", "path": "/api/devices",
                    "headers": [], "query_string": urlencode(query).encode(),
                })
                with patch("features.system.security_audit_utils.security_audit_logger", audit):
                    summary = asyncio.run(summarize_audit_request(request, True))
                audit.log_event({
                    "operation": "device.read",
                    "query": query, "request_summary": summary,
                    "status_code": 200,
                })
            records = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual(len(records), 2)
            self.assertTrue(all(row["operation"] == "device.read" for row in records))
            self.assertTrue(all(row["status_code"] == 200 for row in records))
            self.assertNotIn("private-value", path.read_text())
            self.assertTrue(audit.verify_chain()["valid"])

    def test_signed_chain_detects_record_tampering(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            "os.environ",
            {"GMS_AUDIT_HMAC_KEY": "a" * 64, "GMS_ENV": "production"},
        ):
            path = Path(tmp) / "audit.jsonl"
            audit = SecurityAuditLogger(str(path))
            first = audit.log_event({"operation": "lease.acquire", "status_code": 200})
            second = audit.log_event({"operation": "lease.release", "status_code": 200})

            verified = audit.verify_chain()
            self.assertTrue(verified["valid"])
            self.assertEqual(verified["signed_records"], 2)
            self.assertEqual(second["previous_hash"], first["record_hash"])
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

            lines = path.read_text(encoding="utf-8").splitlines()
            altered = json.loads(lines[0])
            altered["operation"] = "lease.force-release"
            lines[0] = json.dumps(altered, ensure_ascii=False, separators=(",", ":"))
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")

            invalid = audit.verify_chain()
            self.assertFalse(invalid["valid"])
            self.assertEqual(invalid["line"], 1)

    def test_append_rejects_a_different_active_key_without_changing_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "audit.jsonl"
            audit = SecurityAuditLogger(str(path))
            with patch.dict(
                "os.environ",
                {"GMS_AUDIT_HMAC_KEY": "a" * 64, "GMS_ENV": "production"},
            ):
                audit.log_event({"operation": "production-event"})
                original = path.read_bytes()

            with patch.dict(
                "os.environ",
                {"GMS_AUDIT_HMAC_KEY": "b" * 64, "GMS_ENV": "production"},
            ), self.assertRaisesRegex(
                RuntimeError,
                "active audit key does not match",
            ):
                audit.log_event({"operation": "foreign-key-event"})

            self.assertEqual(path.read_bytes(), original)
            with patch.dict(
                "os.environ",
                {"GMS_AUDIT_HMAC_KEY": "a" * 64, "GMS_ENV": "production"},
            ):
                self.assertTrue(audit.verify_chain()["valid"])

    def test_unsigned_legacy_prefix_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            "os.environ",
            {"GMS_AUDIT_HMAC_KEY": "a" * 64, "GMS_ENV": "production"},
        ):
            path = Path(tmp) / "audit.jsonl"
            path.write_text(
                json.dumps({"operation": "legacy-event"}) + "\n",
                encoding="utf-8",
            )
            audit = SecurityAuditLogger(str(path))

            result = audit.verify_chain()

            self.assertFalse(result["valid"])
            self.assertEqual(result["line"], 1)
            self.assertEqual(result["error"], "unsigned audit record")

    def test_device_claim_fencing_fields_are_not_redacted(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            "os.environ",
            {"GMS_AUDIT_HMAC_KEY": "a" * 64, "GMS_ENV": "production"},
        ):
            audit = SecurityAuditLogger(str(Path(tmp) / "audit.jsonl"))

            record = audit.log_event({
                "operation": "device.reboot",
                "device_claims": [{
                    "lease_id": "claim-1",
                    "generation": 7,
                    "owner_id": "owner-1",
                }],
            })

            self.assertEqual(
                record["device_claims"][0],
                {
                    "lease_id": "claim-1",
                    "generation": 7,
                    "owner_id": "owner-1",
                },
            )

    def test_recent_event_reads_are_bounded_to_tail_limit(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            "os.environ",
            {"GMS_AUDIT_HMAC_KEY": "a" * 64, "GMS_ENV": "production"},
        ):
            audit = SecurityAuditLogger(
                str(Path(tmp) / "audit.jsonl"),
                max_read_lines=3,
            )
            for index in range(8):
                audit.log_event({"operation": f"事件-{index}", "status_code": 200})

            result = audit.read_events(limit=10)

            self.assertEqual(
                [record["operation"] for record in result["records"]],
                ["事件-7", "事件-6", "事件-5"],
            )
            self.assertEqual(result["stats"]["total"], 3)

    def test_log_rotates_and_preserves_chain_when_size_cap_exceeded(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            "os.environ",
            {"GMS_AUDIT_HMAC_KEY": "a" * 64, "GMS_ENV": "production"},
        ):
            path = Path(tmp) / "audit.jsonl"
            audit = SecurityAuditLogger(str(path))
            # Drive the cap down so we can exercise rotation quickly.
            audit.MAX_LOG_BYTES = 4 * 1024
            audit.ROTATE_KEEP_BYTES = 1 * 1024
            for index in range(200):
                audit.log_event({
                    "operation": f"event-{index}",
                    "status_code": 200,
                    "padding": "x" * 80,
                })

            # File must be back under the cap after rotation.
            self.assertLess(path.stat().st_size, audit.MAX_LOG_BYTES + 1024)
            # A rotated backup of the pre-truncation file must exist.
            rotated = list(Path(tmp).glob("audit.jsonl.rotated*"))
            self.assertEqual(len(rotated), 1)
            # The post-rotation log must still verify as one signed chain.
            verified = audit.verify_chain()
            self.assertTrue(verified["valid"])
            self.assertGreater(verified["signed_records"], 0)
            # New events can still be appended onto the rotated chain.
            tail = audit.log_event({"operation": "post-rotate", "status_code": 200})
            self.assertEqual(tail["previous_hash"], verified["head_hash"])
            again = audit.verify_chain()
            self.assertTrue(again["valid"])


    def test_rotation_refuses_tampered_history_even_with_valid_head(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            "os.environ", {"GMS_AUDIT_HMAC_KEY": "a" * 64},
        ):
            path = Path(tmp) / "audit.jsonl"
            audit = SecurityAuditLogger(str(path))
            audit.log_event({"operation": "first"})
            audit.log_event({"operation": "second"})
            lines = path.read_text().splitlines()
            record = json.loads(lines[0])
            record["operation"] = "tampered"
            lines[0] = json.dumps(record)
            path.write_text("\n".join(lines) + "\n")
            original = path.read_bytes()
            audit.MAX_LOG_BYTES = 1
            with self.assertRaisesRegex(RuntimeError, "cannot rotate invalid audit chain"):
                audit.log_event({"operation": "third"})
            self.assertEqual(path.read_bytes(), original)
            self.assertFalse(audit.verify_chain()["valid"])

    def test_verify_reports_non_object_or_invalid_utf8(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "audit.jsonl"
            audit = SecurityAuditLogger(str(path))
            for payload in (b"[]\n", b"\xff\n"):
                path.write_bytes(payload)
                result = audit.verify_chain()
                self.assertFalse(result["valid"])
                self.assertEqual(result["line"], 1)

    def test_exact_page_boundary_does_not_report_more(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            "os.environ", {"GMS_AUDIT_HMAC_KEY": "a" * 64},
        ):
            audit = SecurityAuditLogger(str(Path(tmp) / "audit.jsonl"))
            for index in range(4):
                audit.log_event({"operation": f"event-{index}"})
            self.assertTrue(audit.read_events(limit=2)["has_more"])
            self.assertFalse(audit.read_events(limit=2, offset=2)["has_more"])


class AuditNoisePathTests(unittest.TestCase):
    def test_public_firmware_share_token_is_redacted_from_audit_path(self):
        from features.system.security_audit_utils import sanitize_audit_path

        token = "09b054043429"
        sanitized = sanitize_audit_path(
            f"/api/firmware-shares/{token}/download"
        )

        self.assertNotIn(token, sanitized)
        self.assertEqual(
            sanitized,
            "/api/firmware-shares/***REDACTED***/download",
        )

    def test_high_frequency_readonly_polling_is_not_audited(self):
        """浏览器侧任务/命令高频只读轮询不进常规审计（失败仍记录）。"""
        from features.system.security_audit_utils import should_audit_request

        for path in (
            "/api/cluster/jobs/job-abc123",
            "/api/cluster/jobs/job-abc123/events",
            "/api/cluster/commands/cmd-abc123",
            "/api/ops/status",
            "/api/automation/runs",
            "/api/automation/runs/ats_1321221dc91f",
            "/api/automation/runs/ats_1321221dc91f/events",
            "/api/automation/runs/ats_1321221dc91f/trace",
            "/api/automation/runs/ats_1321221dc91f/progress",
            "/api/build/jobs/bld-123/logs",
        ):
            self.assertFalse(
                should_audit_request(path, "web", "GET"),
                f"polling path should be skipped: {path}",
            )

    def test_automation_agent_readonly_polling_helper(self):
        from types import SimpleNamespace

        from features.system.security_audit_utils import is_automation_readonly_poll

        auto_user = SimpleNamespace(authority_type="agent_token", actor_id="automation:ats_123")
        human_user = SimpleNamespace(authority_type="user", actor_id="usr_123")
        self.assertTrue(
            is_automation_readonly_poll("/api/cluster/jobs/job-abc123", "GET", auto_user)
        )
        self.assertFalse(
            is_automation_readonly_poll("/api/cluster/jobs/job-abc123", "POST", auto_user)
        )
        self.assertFalse(
            is_automation_readonly_poll("/api/test/start", "POST", auto_user)
        )
        self.assertFalse(
            is_automation_readonly_poll("/api/cluster/jobs/job-abc123", "GET", human_user)
        )

    def test_write_and_non_web_sources_still_audited(self):
        from features.system.security_audit_utils import should_audit_request

        # 写操作仍需审计
        self.assertTrue(
            should_audit_request("/api/cluster/jobs/job-abc123", "web", "DELETE")
        )
        # 非 web 来源（如 Worker）仍需审计
        self.assertTrue(
            should_audit_request("/api/cluster/jobs/job-abc123", "worker", "GET")
        )
        # 相似但不同的路径不受影响
        self.assertTrue(
            should_audit_request("/api/cluster/jobs/job-abc123/artifacts", "web", "GET")
        )


if __name__ == "__main__":
    unittest.main()
