"""One-shot approval token storage (ADR 0006).

Split out of agent_tokens.py after the burn approval gained
server-side operation derivation, pushing the module past its reviewable
line limit. ApprovalTokenServiceMixin is mixed into AuthService and reuses
its _connect/_lock/hash_token helpers.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import timedelta
from typing import Any

from foundation.timestamps import parse_utc, utc_iso_stored, utc_now

from .constants import APPROVAL_TOKEN_TTL_SECONDS, CurrentUser


class ApprovalTokenServiceMixin:
    """One-shot approval token storage; mixed into AuthService."""

    # ------------------------------------------------------------------
    # One-shot Approval Tokens (ADR 0006)
    # ------------------------------------------------------------------

    @staticmethod
    def command_hash(command: str) -> str:
        return hashlib.sha256(str(command or "").encode("utf-8")).hexdigest()

    # 精确绑定：烧录审批不再绑定 "burn_firmware:<devices>" 这种
    # 宽泛串，而是绑定完整的 operation：规范化设备列表 + 固件 SHA256 +
    # wipe_data + burn_mode。命令串只由服务端从这些字段派生，审批创建与
    # 消费两端使用同一函数，调用方无法用为 A 固件签发的令牌烧 B 固件。
    BURN_TOOL = "gms_rt_burn_firmware"

    @staticmethod
    def normalize_burn_devices(value: str) -> str:
        """Canonicalize a burn device spec into a sorted, deduped CSV.

        Splitting on "," only (never on ":") keeps TCP serials such as
        ``192.168.1.5:5555`` intact while allowing "A,B" multi-device
        burns; the result matches the canonical device string the burn
        endpoint derives from its sanitized device list.
        """
        parts = {part.strip() for part in str(value or "").split(",")}
        parts.discard("")
        return ",".join(sorted(parts))

    @classmethod
    def derive_burn_command(
        cls,
        *,
        device: str,
        firmware_sha256: str,
        wipe_data: bool,
        burn_mode: str,
    ) -> str:
        devices = cls.normalize_burn_devices(device)
        digest = str(firmware_sha256 or "").strip().lower()
        if not digest:
            raise ValueError("firmware_sha256 必填")
        wipe = "true" if wipe_data else "false"
        mode = str(burn_mode or "auto").strip().lower()
        if mode not in {"auto", "uf"}:
            raise ValueError("burn_mode 必须是 auto 或 uf")
        return f"burn_firmware:{devices}:{digest}:wipe={wipe}:mode={mode}"

    def create_approval_token(
        self,
        *,
        user: CurrentUser,
        tool: str,
        device: str,
        command: str = "",
        firmware_sha256: str = "",
        wipe_data: bool = True,
        burn_mode: str = "auto",
        ttl_seconds: int = APPROVAL_TOKEN_TTL_SECONDS,
    ) -> dict[str, Any]:
        """Issue a single-use approval bound to tool+device+SHA256(command).

        For the burn tool the command string is DERIVED server-side from the
        full operation (devices + firmware SHA256 + wipe_data + burn_mode);
        any client-supplied command is ignored so an approval minted for one
        firmware can never be consumed for another (精确绑定).
        """
        tool_name = str(tool or "").strip()
        device_name = str(device or "").strip()
        if not tool_name or not device_name:
            raise ValueError("tool 和 device 必填")
        if tool_name == self.BURN_TOOL:
            command = self.derive_burn_command(
                device=device_name,
                firmware_sha256=firmware_sha256,
                wipe_data=wipe_data,
                burn_mode=burn_mode,
            )
            # Bind the token to the canonical device list, not the command
            # prefix: a TCP serial "ip:port" contains a colon that the
            # prefix split would truncate, so the consumer's device match
            # would fail even though derive_burn_command kept it intact.
            device_name = self.normalize_burn_devices(device_name)
            if not device_name:
                raise ValueError("device 必须包含至少一个有效设备序列号")
        ttl = max(30, min(600, int(ttl_seconds or APPROVAL_TOKEN_TTL_SECONDS)))
        token = secrets.token_urlsafe(32)
        now = utc_now()
        expires_at = now + timedelta(seconds=ttl)
        with self._lock, self._connect() as conn:
            # Bound the table: drop fully consumed/expired approvals.
            conn.execute(
                "DELETE FROM platform_approval_tokens WHERE expires_at <= ? OR used_at IS NOT NULL",
                (utc_iso_stored(now),),
            )
            conn.execute(
                """
                INSERT INTO platform_approval_tokens (
                    token_hash, user_id, tool, device, command_hash,
                    created_at, expires_at, used_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    self.hash_token(token),
                    user.id,
                    tool_name,
                    device_name,
                    self.command_hash(command),
                    utc_iso_stored(now),
                    utc_iso_stored(expires_at),
                ),
            )
            conn.commit()
        return {
            "token": token,
            "tool": tool_name,
            "device": device_name,
            "expires_at": utc_iso_stored(expires_at),
            "ttl_seconds": ttl,
        }

    # 令牌校验的可区分结果：调用方要能告诉操作者是「换一个参数」还是
    # 「重新签发 token」，合并成一句 403 会让人误以为设备或固件不匹配。
    APPROVAL_OK = "ok"

    def approval_token_state(
        self, token: str, *, tool: str, device: str, command: str
    ) -> str:
        """Non-consuming approval check that names why a token was refused.

        Returns ``ok``, ``missing``, ``unknown``, ``used``, ``expired`` or
        ``mismatch``. Only the holder of the token learns its own state; the
        caller must not reflect other accounts' tokens.
        """
        if not token:
            return "missing"
        token_hash = self.hash_token(token)
        now = utc_now()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT command_hash, expires_at, used_at
                FROM platform_approval_tokens
                WHERE token_hash = ? AND tool = ? AND device = ?
                """,
                (token_hash, str(tool or "").strip(), str(device or "").strip()),
            ).fetchone()
        if not row:
            return "unknown"
        if row["used_at"]:
            return "used"
        try:
            if parse_utc(row["expires_at"]) <= now:
                return "expired"
        except ValueError:
            return "expired"
        if not hmac.compare_digest(
            str(row["command_hash"]), self.command_hash(command)
        ):
            return "mismatch"
        return self.APPROVAL_OK

    def validate_approval_token(
        self, token: str, *, tool: str, device: str, command: str
    ) -> bool:
        """Check a one-shot approval WITHOUT consuming it.

        Same binding rules as ``consume_approval_token`` (tool + canonical
        device list + TTL + command hash), but never sets ``used_at``. Used
        for preflight rejection (e.g. before an agent burn starts any remote
        write); the single consuming check still happens at the destructive
        action.
        """
        return self.approval_token_state(
            token, tool=tool, device=device, command=command
        ) == self.APPROVAL_OK

    def consume_approval_token(
        self, token: str, *, tool: str, device: str, command: str
    ) -> bool:
        """Atomically consume a matching one-shot approval token."""
        if not token:
            return False
        token_hash = self.hash_token(token)
        now = utc_now()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT command_hash, expires_at, used_at
                FROM platform_approval_tokens
                WHERE token_hash = ? AND tool = ? AND device = ?
                """,
                (token_hash, str(tool or "").strip(), str(device or "").strip()),
            ).fetchone()
            if not row or row["used_at"]:
                return False
            try:
                if parse_utc(row["expires_at"]) <= now:
                    return False
            except ValueError:
                return False
            if not hmac.compare_digest(
                str(row["command_hash"]), self.command_hash(command)
            ):
                return False
            # Single use: only the first consume wins; a racing caller's
            # UPDATE matches zero rows because used_at is now set.
            cursor = conn.execute(
                "UPDATE platform_approval_tokens SET used_at = ? "
                "WHERE token_hash = ? AND used_at IS NULL",
                (utc_iso_stored(now), token_hash),
            )
            conn.commit()
            return cursor.rowcount == 1
