"""Agent Service Token / Approval Token / Enrollment unit tests.

Covers:
- agent token create/list/revoke + principal resolution with scopes
- one-shot approval token binding (tool+device+command hash, TTL, single use)
- enrollment code redeem (one-shot, TTL) and worker/device ACL checks
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from features.auth.service import AuthService
from foundation.auth.constants import (
    AGENT_ROLE,
    APPROVAL_TOKEN_TTL_SECONDS,
)


class AgentTokenServiceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.service = AuthService(db_path=Path(self._tmp.name) / "auth.sqlite3")
        self.service.initialize()
        # Token ownership JOINs platform_users, so the owner must be a real row.
        self.admin = self.service.create_user(
            "admin", "password123", role="admin"
        )
        record = self.service.create_agent_token(
            name="codex-build01",
            owner=self.admin,
            scopes=["devices.read", "devices.read", "tests.execute"],
            allowed_workers=["w1", "w2"],
        )
        token = record["token"]
        self.assertTrue(token)
        # Only the SHA-256 hash is persisted; the raw token never lands in DB.
        import sqlite3

        with sqlite3.connect(self.service.db_path) as conn:
            rows = conn.execute(
                "SELECT token_hash FROM platform_agent_tokens"
            ).fetchall()
        self.assertNotIn(token, {row[0] for row in rows})
        self.assertNotIn(token, str(self.service.list_agent_tokens()))
        principal, agent_record = self.service.get_agent_token_principal(token)
        self.assertIsNotNone(principal)
        self.assertEqual(principal.role, AGENT_ROLE)
        self.assertTrue(principal.has_permission("tests.execute"))
        self.assertFalse(principal.has_permission("firmware.burn"))
        self.assertFalse(principal.has_permission("*"))
        self.assertTrue(
            self.service.agent_acl_allows(agent_record, "workers", "w1")
        )
        self.assertFalse(
            self.service.agent_acl_allows(agent_record, "workers", "w3")
        )
        self.assertTrue(
            self.service.agent_acl_allows(agent_record, "devices", "any")
        )
        # Actor vs resource owner (ADR 0010): the acting principal is the
        # synthetic agent id; the resource owner is the enrolling account.
        self.assertEqual(principal.actor_id, principal.id)
        self.assertTrue(principal.id.startswith("agent:"))
        self.assertEqual(principal.resource_owner_id, self.admin.id)

    def test_human_principal_owner_is_self(self):
        """人类 principal 的 actor 与 resource owner 同一账号，行为不变。"""
        self.assertEqual(self.admin.actor_id, self.admin.id)
        self.assertEqual(self.admin.resource_owner_id, self.admin.id)

    def test_resource_owner_survives_token_rotation(self):
        """token 轮换后资源归属仍是登记账号。"""
        first = self.service.create_agent_token(
            name="rotate-a", owner=self.admin, scopes=["build.execute"]
        )
        principal_a, _ = self.service.get_agent_token_principal(first["token"])
        self.assertEqual(principal_a.resource_owner_id, self.admin.id)

        # 模拟轮换：吊销 A，签发 B（不同 token_id）。
        self.assertTrue(self.service.revoke_agent_token(first["id"]))
        second = self.service.create_agent_token(
            name="rotate-b", owner=self.admin, scopes=["build.execute"]
        )
        principal_b, _ = self.service.get_agent_token_principal(second["token"])
        self.assertNotEqual(principal_a.id, principal_b.id)
        # 归属身份一致：B 可以访问 A 期间创建的（账号归属）资源。
        self.assertEqual(principal_b.resource_owner_id, principal_a.resource_owner_id)
        self.assertEqual(principal_b.resource_owner_id, self.admin.id)

    def test_unknown_and_revoked_tokens_fail_closed(self):
        record = self.service.create_agent_token(
            name="kimi-build02", owner=self.admin, scopes=["devices.read"]
        )
        self.assertIsNone(self.service.get_agent_token_principal("bogus")[0])
        self.assertTrue(self.service.revoke_agent_token(record["id"]))
        principal, _ = self.service.get_agent_token_principal(record["token"])
        self.assertIsNone(principal)
        # Revoked token again: still None, and a second revoke reports False.
        principal2, _ = self.service.get_agent_token_principal(record["token"])
        self.assertIsNone(principal2)
        self.assertFalse(self.service.revoke_agent_token(record["id"]))

    def test_scopes_are_whitelisted(self):
        with self.assertRaises(ValueError):
            self.service.create_agent_token(
                name="bad", owner=self.admin, scopes=["firmware.burn"]
            )

    def test_expired_token_fails(self):
        record = self.service.create_agent_token(
            name="shortlived", owner=self.admin, scopes=["devices.read"],
            expires_days=1,
        )
        # Force expiry by rewriting the row.
        import sqlite3

        with sqlite3.connect(self.service.db_path) as conn:
            conn.execute(
                "UPDATE platform_agent_tokens SET expires_at = ? WHERE id = ?",
                ("2000-01-01T00:00:00+00:00", record["id"]),
            )
        principal, _ = self.service.get_agent_token_principal(record["token"])
        self.assertIsNone(principal)


class ApprovalTokenServiceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.service = AuthService(db_path=Path(self._tmp.name) / "auth.sqlite3")
        self.service.initialize()
        # approval tokens reference platform_users(id) and foreign keys are
        # enforced, so the requester must be a stored account.
        self.user = self.service.create_user(
            "hcq@1.2.3.4", "password123", role="user", allow_client_form=True,
        )

    def test_single_use_correct_binding(self):
        record = self.service.create_approval_token(
            user=self.user,
            tool="gms_rt_shell_exec",
            device="RK3572",
            command="settings put global wifi_on 1",
        )
        token = record["token"]
        ok = self.service.consume_approval_token(
            token,
            tool="gms_rt_shell_exec",
            device="RK3572",
            command="settings put global wifi_on 1",
        )
        self.assertTrue(ok)
        # Single use: second consume fails even with the same binding.
        ok2 = self.service.consume_approval_token(
            token,
            tool="gms_rt_shell_exec",
            device="RK3572",
            command="settings put global wifi_on 1",
        )
        self.assertFalse(ok2)

    def test_command_swap_detected(self):
        record = self.service.create_approval_token(
            user=self.user,
            tool="gms_rt_shell_exec",
            device="RK3572",
            command="settings put global wifi_on 1",
        )
        ok = self.service.consume_approval_token(
            record["token"],
            tool="gms_rt_shell_exec",
            device="RK3572",
            command="rm -rf /data",
        )
        self.assertFalse(ok)

    def test_device_and_tool_mismatch_detected(self):
        record = self.service.create_approval_token(
            user=self.user,
            tool="gms_rt_shell_exec",
            device="RK3572",
            command="reboot",
        )
        ok = self.service.consume_approval_token(
            record["token"], tool="gms_rt_shell_exec", device="OTHER", command="reboot"
        )
        self.assertFalse(ok)
        ok2 = self.service.consume_approval_token(
            record["token"], tool="gms_rt_burn_firmware", device="RK3572", command="reboot"
        )
        self.assertFalse(ok2)

    def test_ttl_enforced(self):
        self.assertLessEqual(APPROVAL_TOKEN_TTL_SECONDS, 600)
        record = self.service.create_approval_token(
            user=self.user, tool="gms_rt_shell_exec", device="D1", command="ls",
            ttl_seconds=30,
        )
        # Force expiry.
        import sqlite3

        with sqlite3.connect(self.service.db_path) as conn:
            conn.execute(
                "UPDATE platform_approval_tokens SET expires_at = ?",
                ("2000-01-01T00:00:00+00:00",),
            )
        ok = self.service.consume_approval_token(
            record["token"], tool="gms_rt_shell_exec", device="D1", command="ls"
        )
        self.assertFalse(ok)

    def test_refusal_state_names_the_remedy(self):
        """Each refusal names why, so callers re-mint instead of guessing."""
        record = self.service.create_approval_token(
            user=self.user, tool="gms_rt_shell_exec", device="D1", command="ls",
        )
        token = record["token"]
        binding = {"tool": "gms_rt_shell_exec", "device": "D1"}

        self.assertEqual(
            self.service.approval_token_state(token, command="ls", **binding),
            "ok",
        )
        self.assertEqual(
            self.service.approval_token_state(token, command="reboot", **binding),
            "mismatch",
        )
        self.assertEqual(
            self.service.approval_token_state(
                token, tool="gms_rt_burn_firmware", command="ls", device="D1",
            ),
            "unknown",
        )
        self.assertEqual(
            self.service.approval_token_state("", command="ls", **binding),
            "missing",
        )
        # A non-consuming check never spends the token, and the state is still
        # available after the single successful consume.
        self.assertTrue(
            self.service.consume_approval_token(token, command="ls", **binding)
        )
        self.assertEqual(
            self.service.approval_token_state(token, command="ls", **binding),
            "used",
        )

    def test_refusal_state_reports_expired(self):
        record = self.service.create_approval_token(
            user=self.user, tool="gms_rt_shell_exec", device="D1", command="ls",
            ttl_seconds=30,
        )
        import sqlite3

        with sqlite3.connect(self.service.db_path) as conn:
            conn.execute(
                "UPDATE platform_approval_tokens SET expires_at = ?",
                ("2000-01-01T00:00:00+00:00",),
            )
        self.assertEqual(
            self.service.approval_token_state(
                record["token"],
                tool="gms_rt_shell_exec", device="D1", command="ls",
            ),
            "expired",
        )


class EnrollmentServiceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.service = AuthService(db_path=Path(self._tmp.name) / "auth.sqlite3")
        self.service.initialize()
        self.admin = self.service.create_user(
            "admin", "password123", role="admin"
        )

    def test_enroll_redeems_once_and_carries_scopes(self):
        enrollment = self.service.create_agent_enrollment(
            name="codex-build01",
            creator=self.admin,
            scopes=["devices.read", "tests.execute"],
            allowed_workers="w1",
        )
        code = enrollment["code"]
        self.assertLessEqual(enrollment["ttl_minutes"], 5)
        record, failure = self.service.redeem_agent_enrollment(code)
        self.assertIsNotNone(record)
        self.assertEqual(failure, {})
        self.assertIn("tests.execute", record["scopes"])
        self.assertEqual(record["allowed_workers"], "w1")
        principal, agent_record = self.service.get_agent_token_principal(
            record["token"]
        )
        self.assertIsNotNone(principal)
        self.assertTrue(
            self.service.agent_acl_allows(agent_record, "workers", "w1")
        )
        # One shot: the same code can never redeem again (distinguishable
        # reason).
        record2, failure2 = self.service.redeem_agent_enrollment(code)
        self.assertIsNone(record2)
        self.assertEqual(failure2["reason"], "used")
        self.assertIn("used_at", failure2)
        record3, failure3 = self.service.redeem_agent_enrollment(code.lower())
        self.assertIsNone(record3)
        self.assertEqual(failure3["reason"], "used")

    def test_bogus_code_rejected(self):
        record, failure = self.service.redeem_agent_enrollment("AAAA-BBBB-CCCC")
        self.assertIsNone(record)
        self.assertEqual(failure["reason"], "invalid")
        record, failure = self.service.redeem_agent_enrollment("")
        self.assertIsNone(record)
        self.assertEqual(failure["reason"], "invalid")

    def test_expired_code_reports_expiry(self):
        enrollment = self.service.create_agent_enrollment(
            name="expired-agent",
            creator=self.admin,
            scopes=["tests.execute"],
        )
        code = enrollment["code"]
        # 直接把过期时间改到过去，模拟 TTL 流逝。
        from datetime import datetime, timedelta, timezone

        # naive-UTC:与 _from_iso 的库内时间约定一致(避免弃用的 utcnow())。
        past = (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=1)).strftime(
            "%Y-%m-%dT%H:%M:%S.%f"
        )
        with self.service._lock, self.service._connect() as conn:
            conn.execute(
                "UPDATE platform_agent_enrollments SET expires_at = ? WHERE code_hash = ?",
                (past, self.service.hash_token(code)),
            )
            conn.commit()
        record, failure = self.service.redeem_agent_enrollment(code)
        self.assertIsNone(record)
        self.assertEqual(failure["reason"], "expired")
        self.assertTrue(failure.get("expires_at"))

    def test_custom_ttl_minutes(self):
        enrollment = self.service.create_agent_enrollment(
            name="ttl-agent",
            creator=self.admin,
            scopes=["tests.execute"],
            ttl_minutes=15,
        )
        self.assertEqual(enrollment["ttl_minutes"], 15)
        with self.assertRaises(ValueError):
            self.service.create_agent_enrollment(
                name="ttl-bad",
                creator=self.admin,
                scopes=["tests.execute"],
                ttl_minutes=45,
            )


class TokenLifetimeClampTests(unittest.TestCase):
    """expires_days/ttl_minutes 必须是有限且有界的数值。

    ``int(float('inf'))`` 抛 OverflowError、超大整数让 timedelta 溢出——
    两者都不是 ValueError，异常会穿透路由层的 (ValueError, TypeError)
    捕获变成 500。服务层必须统一拒绝为 ValueError（路由映射 400）。
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.service = AuthService(db_path=Path(self._tmp.name) / "auth.sqlite3")
        self.service.initialize()
        self.admin = self.service.create_user("admin", "password123", role="admin")

    def test_create_agent_token_rejects_non_finite_days(self):
        for bad in (float("inf"), float("-inf"), float("nan")):
            with self.assertRaises(ValueError):
                self.service.create_agent_token(
                    name=f"token-{bad!r}",
                    owner=self.admin,
                    scopes=["devices.read"],
                    expires_days=bad,
                )

    def test_create_agent_token_rejects_out_of_range_days(self):
        for bad in (0, -5, 3651, 10**12, "10**12"):
            with self.assertRaises(ValueError):
                self.service.create_agent_token(
                    name="token-range",
                    owner=self.admin,
                    scopes=["devices.read"],
                    expires_days=bad,
                )

    def test_create_agent_token_accepts_bounded_days(self):
        record = self.service.create_agent_token(
            name="token-3650",
            owner=self.admin,
            scopes=["devices.read"],
            expires_days=3650,
        )
        self.assertTrue(record["expires_at"])

    def test_enrollment_rejects_non_finite_values(self):
        for bad_ttl in (float("inf"), float("nan")):
            with self.assertRaises(ValueError):
                self.service.create_agent_enrollment(
                    name="enroll-inf",
                    creator=self.admin,
                    scopes=["devices.read"],
                    ttl_minutes=bad_ttl,
                )
        for bad_days in (float("inf"), float("nan"), 10**12):
            with self.assertRaises(ValueError):
                self.service.create_agent_enrollment(
                    name="enroll-inf-days",
                    creator=self.admin,
                    scopes=["devices.read"],
                    expires_days=bad_days,
                )


if __name__ == "__main__":
    unittest.main()
