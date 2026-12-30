from __future__ import annotations

import hashlib
import hmac
import ipaddress
import secrets
import sqlite3
import threading
import time
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from typing import Any

from foundation.auth import seen_recently
from foundation.auth.approval_tokens import ApprovalTokenServiceMixin
from foundation.auth.constants import CurrentUser
from foundation.auth.rate_limit import AuthRateLimitMixin
from foundation.config import settings
from foundation.config.runtime_env import env_get
from foundation.net.websocket_registry import websocket_registry
from foundation.observability.timestamps import utc_iso_stored, utc_now
from foundation.storage.database import connect_readonly
from foundation.storage.sqlite_store import SqliteStore

from .agent_enrollment import AgentTokenEnrollmentMixin
from .agent_tokens import AgentTokenServiceMixin
from .schema import apply_auth_schema, initialize_auth_schema


AUTH_COOKIE_NAME = "gms_session"
PASSWORD_ALGORITHM = "pbkdf2_sha256"
PASSWORD_ITERATIONS = 260_000


def is_client_form_username(username: str) -> bool:
    """Return whether a username uses the ``SSH_USER@CLIENT_IP`` client form.

    Client principals authenticate with their host-scoped SSH credential. A
    local PBKDF2 password must never answer for a client-form username,
    otherwise any password that once landed in the local table (admin reset,
    legacy row) would silently bypass the SSH credential verifier.
    """
    cleaned = (username or "").strip()
    if "@" not in cleaned:
        return False
    _, host = cleaned.rsplit("@", 1)
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True
# Fixed dummy hash for the unknown-username login branch —
# precomputed once at import (format matches _verify_password's parser) so
# that branch runs exactly one PBKDF2 like the known-user branch.
_UNKNOWN_USER_DUMMY_HASH = "$".join((
    PASSWORD_ALGORITHM,
    str(PASSWORD_ITERATIONS),
    "30313233343536373839616263646566",
    "0000000000000000000000000000000000000000000000000000000000000000",
))
def _positive_env_int(name: str, default: int) -> int:
    raw = env_get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


# Cookie expiry is also bounded on the server, even while polling keeps it active.
DEFAULT_SESSION_ABSOLUTE_HOURS = 24
SESSION_ABSOLUTE_HOURS = _positive_env_int(
    "GMS_SESSION_ABSOLUTE_HOURS", DEFAULT_SESSION_ABSOLUTE_HOURS
)
SESSION_IDLE_HOURS = _positive_env_int("GMS_SESSION_IDLE_HOURS", 12)
# 管理员二次认证（提权）使用固定时长，不做滑动续期：普通会话的轮询
# 会不断刷新 idle 超时，若提权跟随会话生命周期，会在整个工作日内保持。
ELEVATION_MINUTES = _positive_env_int("GMS_ADMIN_ELEVATION_MINUTES", 30)
MAX_SESSIONS_PER_USER = _positive_env_int("GMS_AUTH_MAX_SESSIONS_PER_USER", 20)
SESSION_CACHE_TTL_SECONDS = _positive_env_int("GMS_AUTH_SESSION_CACHE_TTL_SECONDS", 5)
SESSION_CACHE_MAX_ENTRIES = 1024
# 二次认证状态绑定当前会话，并随会话失效或重新登录清除。


class _AuthSqliteStore(SqliteStore):
    _REQUIRED_TABLES = frozenset({"platform_users", "platform_sessions", "platform_auth_attempts"})

    def _apply_schema(self, conn: sqlite3.Connection) -> None:
        apply_auth_schema(conn)


class AuthService(
    AgentTokenServiceMixin, AgentTokenEnrollmentMixin, ApprovalTokenServiceMixin, AuthRateLimitMixin
):
    _REQUIRED_TABLES = _AuthSqliteStore._REQUIRED_TABLES

    def __init__(self, db_path: Path | None = None):
        self.db_path = db_path or (settings.data_root / "platform_auth.sqlite3")
        self._lock = threading.RLock()
        self._initialized = False
        self._store: _AuthSqliteStore | None = None
        self._session_cache: dict[str, tuple[CurrentUser, float, tuple, str]] = {}
        self._session_cache_lock = threading.Lock()

    def _auth_db_stamp(self) -> tuple:
        stamps = []
        for candidate in (self.db_path, Path(f"{self.db_path}-wal")):
            try:
                st = candidate.stat()
                stamps.append((st.st_mtime_ns, st.st_size))
            except OSError:
                stamps.append((0, 0))
        return (str(self.db_path), tuple(stamps))

    def _invalidate_session_cache(self, token_hashes: tuple[str, ...] | list[str] | None = None) -> None:
        with self._session_cache_lock:
            if token_hashes is None:
                self._session_cache.clear()
                return
            for key in token_hashes:
                self._session_cache.pop(key, None)

    def _get_store(self) -> _AuthSqliteStore:
        with self._lock:
            if self._store is None or self._store.db_path != self.db_path:
                self._store = _AuthSqliteStore(self.db_path)
                self._initialized = True
            return self._store

    def initialize(self) -> None:
        with self._lock:
            initialize_auth_schema(self.db_path)
            self._initialized = True
            if self._store is not None and self._store.db_path == self.db_path:
                self._store._verified_schema_identity = None

    def _ensure_initialized(self) -> None:
        if not self._initialized:
            self.initialize()

    def _connect(self) -> sqlite3.Connection:
        self._ensure_initialized()
        return self._get_store()._connect()

    def users_exist(self) -> bool:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT 1 FROM platform_users LIMIT 1").fetchone()
            return row is not None

    def setup_required(self) -> bool:
        return not self.users_exist()

    def _hash_password(self, password: str, salt: str | None = None) -> str:
        salt = salt or secrets.token_hex(16)
        digest = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt.encode("ascii"),
            PASSWORD_ITERATIONS,
        ).hex()
        return f"{PASSWORD_ALGORITHM}${PASSWORD_ITERATIONS}${salt}${digest}"

    def _verify_password(self, password: str, stored: str) -> bool:
        try:
            algorithm, iterations_raw, salt, digest = stored.split("$", 3)
            if algorithm != PASSWORD_ALGORITHM or not iterations_raw.isdigit():
                return False
            iterations = int(iterations_raw)
            # 存储串里的迭代数属于持久化数据：行被篡改成超大值会把每次
            # 登录变成 CPU 放大攻击。钳制到合法窗口（兼容历史部署较低的
            # 迭代数，上限为当前值的 8 倍）。
            if not (1 <= iterations <= PASSWORD_ITERATIONS * 8):
                return False
            candidate = hashlib.pbkdf2_hmac(
                "sha256",
                password.encode("utf-8"),
                salt.encode("ascii"),
                iterations,
            ).hex()
            return hmac.compare_digest(candidate, digest)
        except Exception:
            return False

    def _row_to_user(self, row: sqlite3.Row | None) -> CurrentUser | None:
        if not row:
            return None
        return CurrentUser(
            id=str(row["id"]),
            username=str(row["username"]),
            role=str(row["role"]),
            display_name=str(row["display_name"] or ""),
        )

    def _validate_username(self, username: str) -> str:
        cleaned = (username or "").strip()
        if not cleaned:
            raise ValueError("用户名不能为空")
        if len(cleaned) > 64:
            raise ValueError("用户名不能超过 64 个字符")
        if any(ch.isspace() for ch in cleaned):
            raise ValueError("用户名不能包含空白字符")
        return cleaned

    def _validate_password(self, password: str) -> None:
        if not password or len(password) < 8:
            raise ValueError("密码至少需要 8 位")

    def create_user(
        self,
        username: str,
        password: str,
        *,
        role: str = "user",
        display_name: str = "",
        allow_client_form: bool = False,
    ) -> CurrentUser:
        username = self._validate_username(username)
        if is_client_form_username(username) and not allow_client_form:
            # client 形态账号的凭据语义是 SSH 凭据；浏览器可登录的本地
            # 密码只属于 admin / device_operator 等平台账号。
            raise ValueError("客户端账号使用 SSH 凭据登录，不能设置本地密码")
        self._validate_password(password)
        if role not in {"admin", "device_operator", "user"}:
            raise ValueError("角色必须是 admin、device_operator 或 user")
        now = utc_iso_stored(utc_now())
        # Account identity is immutable and unrelated to login/SSH names.
        user_id = "usr_" + secrets.token_hex(16)
        with self._lock, closing(self._connect()) as conn, conn:
            try:
                conn.execute(
                    """
                    INSERT INTO platform_users (
                        id, username, password_hash, role, display_name,
                        disabled, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 0, ?, ?)
                    """,
                    (
                        user_id,
                        username,
                        self._hash_password(password),
                        role,
                        display_name.strip(),
                        now,
                        now,
                    ),
                )
                conn.commit()
            except sqlite3.IntegrityError as exc:
                raise ValueError("用户名已存在") from exc
        return CurrentUser(user_id, username, role, display_name.strip())

    def create_initial_admin(self, username: str, password: str, display_name: str = "") -> CurrentUser:
        username = self._validate_username(username)
        self._validate_password(password)
        cleaned_display_name = display_name.strip()
        now = utc_iso_stored(utc_now())
        user_id = "usr_" + secrets.token_hex(16)
        with self._lock, closing(self._connect()) as conn, conn:
            # Serialize the emptiness check with the insert across processes.
            conn.execute('BEGIN IMMEDIATE')
            if conn.execute('SELECT 1 FROM platform_users LIMIT 1').fetchone():
                raise ValueError("系统已经完成初始化")
            conn.execute(
                """
                INSERT INTO platform_users (
                    id, username, password_hash, role, display_name,
                    disabled, created_at, updated_at
                ) VALUES (?, ?, ?, 'admin', ?, 0, ?, ?)
                """,
                (
                    user_id,
                    username,
                    self._hash_password(password),
                    cleaned_display_name,
                    now,
                    now,
                ),
            )
            conn.commit()
        return CurrentUser(user_id, username, 'admin', cleaned_display_name)

    def authenticate(self, username: str, password: str) -> CurrentUser | None:
        if is_client_form_username(username):
            # 凭据语义硬边界：client 形态账号的密码是 SSH 凭据，绝不走本地
            # PBKDF2 表——否则一旦本地表里存在可校验的密码（管理员重置、
            # 历史遗留行），它就会绕过 SSH credential verifier。保留哑哈希
            # 校验以维持与未知用户分支一致的时序特征。
            self._verify_password(password or "", _UNKNOWN_USER_DUMMY_HASH)
            return None
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM platform_users WHERE username = ? AND disabled = 0",
                ((username or "").strip(),),
            ).fetchone()
        if not row:
            # Run ONE fixed-salt dummy PBKDF2 verify for unknown
            # users so the response time matches the known-user path and the
            # endpoint stops leaking username existence through timing. The
            # hash is precomputed at import: verifying (1 PBKDF2) mirrors the
            # known-user branch exactly — hashing here instead would double
            # the work and merely INVERT the timing signal.
            self._verify_password(password or "", _UNKNOWN_USER_DUMMY_HASH)
            return None
        if not self._verify_password(password or "", row["password_hash"]):
            return None
        return self._row_to_user(row)

    def get_enabled_user(self, username: str) -> CurrentUser | None:
        """Look up an enabled platform account without checking its password."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM platform_users WHERE username = ? AND disabled = 0",
                ((username or "").strip(),),
            ).fetchone()
        return self._row_to_user(row)

    def get_enabled_account(self, account_id: str) -> CurrentUser | None:
        """Resolve a background task owner by stable platform account ID."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM platform_users WHERE id = ? AND disabled = 0",
                (account_id.strip(),),
            ).fetchone()
        return self._row_to_user(row)

    def user_exists(self, username: str) -> bool:
        with closing(self._connect()) as conn:
            return conn.execute(
                "SELECT 1 FROM platform_users WHERE username = ?",
                ((username or "").strip(),),
            ).fetchone() is not None

    def create_client_user(self, username: str) -> CurrentUser:
        """Create the session identity for an SSH-authenticated client.

        The client password remains the host-scoped SSH credential. A random
        internal password is stored only to satisfy the session table's user
        model; it is never accepted as a browser credential.
        """
        existing = self.get_enabled_user(username)
        if existing:
            return existing
        try:
            return self.create_user(
                username,
                secrets.token_urlsafe(32),
                role="user",
                display_name=username,
                allow_client_form=True,
            )
        except ValueError:
            existing = self.get_enabled_user(username)
            if existing:
                return existing
            raise

    def create_session(
        self,
        user_id: str,
        *,
        replace_token: str | None = None,
        initial_elevation_admin_id: str | None = None,
    ) -> str:
        token = secrets.token_urlsafe(32)
        token_hash = self.hash_token(token)
        now = utc_now()
        expires_at = now + timedelta(hours=SESSION_ABSOLUTE_HOURS)
        idle_expires_at = now + timedelta(hours=SESSION_IDLE_HOURS)
        elevated_until = (
            min(expires_at, now + timedelta(minutes=max(1, ELEVATION_MINUTES)))
            if initial_elevation_admin_id
            else None
        )
        with closing(self._connect()) as conn, conn:
            # Rotate only the browser's previous session, not other devices.
            # The revocation and new session are committed atomically.
            if replace_token:
                conn.execute("UPDATE platform_sessions SET revoked_at=? WHERE token_hash=?",
                             (utc_iso_stored(now), self.hash_token(replace_token)))
            # Sessions are otherwise append-only. Opportunistic cleanup on
            # login bounds the table without requiring a scheduler.
            conn.execute(
                """
                DELETE FROM platform_sessions
                WHERE revoked_at IS NOT NULL
                   OR expires_at <= ?
                   OR idle_expires_at <= ?
                """,
                (utc_iso_stored(now), utc_iso_stored(now)),
            )
            conn.execute(
                """
                INSERT INTO platform_sessions (
                    token_hash, user_id, created_at, last_seen_at,
                    expires_at, idle_expires_at, revoked_at,
                    elevated_until, elevated_by_user_id
                ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (
                    token_hash,
                    user_id,
                    utc_iso_stored(now),
                    utc_iso_stored(now),
                    utc_iso_stored(expires_at),
                    utc_iso_stored(idle_expires_at),
                    utc_iso_stored(elevated_until) if elevated_until else None,
                    initial_elevation_admin_id,
                ),
            )
            evicted_rows = conn.execute(
                """
                SELECT token_hash
                FROM platform_sessions
                WHERE user_id = ?
                  AND revoked_at IS NULL
                ORDER BY created_at DESC, rowid DESC
                LIMIT -1 OFFSET ?
                """,
                (user_id, MAX_SESSIONS_PER_USER),
            ).fetchall()
            evicted_keys = [str(row["token_hash"]) for row in evicted_rows]
            if evicted_keys:
                placeholders = ",".join("?" for _ in evicted_keys)
                conn.execute(
                    f"UPDATE platform_sessions SET revoked_at = ? WHERE token_hash IN ({placeholders})",
                    [utc_iso_stored(now), *evicted_keys],
                )
            conn.commit()
        revoked_keys = list(evicted_keys)
        if replace_token:
            revoked_keys.append(self.hash_token(replace_token))
        if revoked_keys:
            self._invalidate_session_cache(revoked_keys)
            websocket_registry.revoke_sessions(revoked_keys)
        return token

    def hash_token(self, token: str) -> str:
        return hashlib.sha256((token or "").encode("utf-8")).hexdigest()

    def revoke_session(self, token: str) -> None:
        token_hash = self.hash_token(token)
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE platform_sessions SET revoked_at = ? WHERE token_hash = ?",
                (utc_iso_stored(utc_now()), token_hash),
            )
            conn.commit()
        self._invalidate_session_cache((token_hash,))
        websocket_registry.revoke_sessions((token_hash,))

    def revoke_user_sessions(self, user_id: str) -> int:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            keys = [row["token_hash"] for row in conn.execute(
                "SELECT token_hash FROM platform_sessions WHERE user_id = ? AND revoked_at IS NULL",
                (user_id,),
            )]
            conn.execute(
                """
                UPDATE platform_sessions
                SET revoked_at = ?
                WHERE user_id = ? AND revoked_at IS NULL
                """,
                (utc_iso_stored(utc_now()), user_id),
            )
            conn.commit()
        self._invalidate_session_cache(keys)
        websocket_registry.revoke_sessions(keys)
        return len(keys)

    def update_user(
        self,
        user_id: str,
        *,
        role: str | None = None,
        display_name: str | None = None,
        disabled: bool | None = None,
    ) -> CurrentUser:
        if role is not None and role not in {"admin", "device_operator", "user"}:
            raise ValueError("角色必须是 admin、device_operator 或 user")
        with self._lock, closing(self._connect()) as conn, conn:
            # BEGIN IMMEDIATE serializes the last-admin check with the
            # UPDATE across processes. self._lock only covers THIS process;
            # with multiple Uvicorn workers (or CLI + web) two concurrent
            # demotions could both observe admin count=2 and land the
            # system with zero active admins . The database
            # invariant must be enforced by the database transaction.
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute(
                "SELECT * FROM platform_users WHERE id = ?",
                (user_id,),
            ).fetchone()
            if row is None:
                raise ValueError("用户不存在")
            removes_admin = row["role"] == "admin" and (
                (role is not None and role != "admin") or disabled is True
            )
            if removes_admin:
                active_admins = conn.execute(
                    """
                    SELECT COUNT(*) FROM platform_users
                    WHERE role = 'admin' AND disabled = 0
                    """
                ).fetchone()[0]
                if int(active_admins) <= 1:
                    raise ValueError("不能停用或降级最后一个管理员")
            next_role = role if role is not None else str(row["role"])
            next_display_name = (
                str(display_name).strip()
                if display_name is not None
                else str(row["display_name"] or "")
            )
            next_disabled = int(bool(disabled)) if disabled is not None else int(row["disabled"])
            conn.execute(
                """
                UPDATE platform_users
                SET role = ?, display_name = ?, disabled = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    next_role,
                    next_display_name,
                    next_disabled,
                    utc_iso_stored(utc_now()),
                    user_id,
                ),
            )
            if removes_admin:
                # Do not allow old grants to revive if this admin is later
                # re-enabled or promoted again.
                conn.execute(
                    """
                    UPDATE platform_sessions
                    SET elevated_until = NULL, elevated_by_user_id = NULL
                    WHERE elevated_by_user_id = ?
                    """,
                    (user_id,),
                )
            updated = conn.execute(
                "SELECT * FROM platform_users WHERE id = ?",
                (user_id,),
            ).fetchone()
            conn.commit()
        if role is not None or disabled is not None:
            self.revoke_user_sessions(user_id)
        user = self._row_to_user(updated)
        if user is None:
            raise ValueError("用户不存在")
        return user

    def set_user_password(self, user_id: str, password: str) -> None:
        self._validate_password(password)
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT username FROM platform_users WHERE id = ?",
                (user_id,),
            ).fetchone()
            if row is not None and is_client_form_username(str(row["username"] or "")):
                # 与 create_user 同一边界：client 账号的凭据只能是其主机的
                # SSH 凭据，绝不能被重置成可用于浏览器登录的本地密码。
                raise ValueError("客户端账号使用 SSH 凭据登录，不能设置本地密码")
            cursor = conn.execute(
                """
                UPDATE platform_users
                SET password_hash = ?, updated_at = ?
                WHERE id = ?
                """,
                (self._hash_password(password), utc_iso_stored(utc_now()), user_id),
            )
            if cursor.rowcount == 0:
                raise ValueError("用户不存在")
            conn.commit()
        self.revoke_user_sessions(user_id)

    def elevate_session(self, token: str, admin_user: CurrentUser, *, minutes: int | None = None) -> bool:
        """Stamp an admin verification onto the current session.

        Called after the caller has re-authenticated with admin credentials
        (verified via :meth:`authenticate`). The caller may be an ordinary
        client: the client keeps its own identity while this session records
        which admin verified it. The grant uses a fixed short TTL
        (``GMS_ADMIN_ELEVATION_MINUTES``, default 30 minutes) and clears when
        the session expires or is revoked; it is never sliding-refreshed.
        """
        if admin_user.role != "admin":
            return False
        token_hash = self.hash_token(token)
        now = utc_now()
        deadline = now + timedelta(minutes=max(1, minutes or ELEVATION_MINUTES))
        with closing(self._connect()) as conn, conn:
            # Recheck both accounts in the same write as the grant. A stale
            # authenticated admin object cannot recreate a revoked grant.
            cur = conn.execute(
                """
                UPDATE platform_sessions
                SET elevated_until = MIN(expires_at, ?), elevated_by_user_id = ?
                WHERE token_hash = ?
                  AND revoked_at IS NULL
                  AND expires_at > ? AND idle_expires_at > ?
                  AND EXISTS (SELECT 1 FROM platform_users WHERE id = platform_sessions.user_id AND disabled = 0)
                  AND EXISTS (SELECT 1 FROM platform_users WHERE id = ? AND role = 'admin' AND disabled = 0)
                """,
                (
                    utc_iso_stored(deadline),
                    admin_user.id,
                    token_hash,
                    utc_iso_stored(now),
                    utc_iso_stored(now),
                    admin_user.id,
                ),
            )
            conn.commit()
            return cur.rowcount > 0

    def elevate_and_rotate_session(
        self,
        token: str,
        admin_user: CurrentUser,
        *,
        minutes: int | None = None,
    ) -> str | None:
        """Atomically stamp an elevation grant AND rotate the session token.

        Prevents session fixation on privilege level change (OWASP ASVS V7.2.4):
        the old token_hash is immediately invalidated while preserving the
        session's original absolute expiry ceiling.
        """
        if admin_user.role != "admin" or not token:
            return None
        old_token_hash = self.hash_token(token)
        new_token = secrets.token_urlsafe(32)
        new_token_hash = self.hash_token(new_token)
        now = utc_now()
        deadline = now + timedelta(minutes=max(1, minutes or ELEVATION_MINUTES))
        with closing(self._connect()) as conn, conn:
            cur = conn.execute(
                """
                UPDATE platform_sessions
                SET token_hash = ?,
                    elevated_until = MIN(expires_at, ?),
                    elevated_by_user_id = ?
                WHERE token_hash = ?
                  AND revoked_at IS NULL
                  AND expires_at > ? AND idle_expires_at > ?
                  AND EXISTS (SELECT 1 FROM platform_users WHERE id = platform_sessions.user_id AND disabled = 0)
                  AND EXISTS (SELECT 1 FROM platform_users WHERE id = ? AND role = 'admin' AND disabled = 0)
                """,
                (
                    new_token_hash,
                    utc_iso_stored(deadline),
                    admin_user.id,
                    old_token_hash,
                    utc_iso_stored(now),
                    utc_iso_stored(now),
                    admin_user.id,
                ),
            )
            conn.commit()
            if cur.rowcount <= 0:
                return None
        self._invalidate_session_cache((old_token_hash,))
        return new_token

    def _connect_readonly(self):
        """Open a fast read-only connection without WAL/schema write-path probes."""
        self._ensure_initialized()
        return connect_readonly(self.db_path)

    def _query_elevation_grant(self, conn: sqlite3.Connection, token: str, now: str):
        return conn.execute(
            """
            SELECT s.elevated_until, s.elevated_by_user_id
            FROM platform_sessions s
            JOIN platform_users actor ON actor.id = s.user_id
            JOIN platform_users authorizer ON authorizer.id = s.elevated_by_user_id
            WHERE s.token_hash = ? AND s.revoked_at IS NULL
              AND s.expires_at > ? AND s.idle_expires_at > ?
              AND s.elevated_until > ?
              AND actor.disabled = 0
              AND authorizer.role = 'admin' AND authorizer.disabled = 0
            """,
            (self.hash_token(token), now, now, now),
        ).fetchone()

    def get_elevation_grant(self, token: str | None) -> dict[str, str] | None:
        """Return a live grant only while its authorizing admin remains enabled."""
        if not token:
            return None
        now = utc_iso_stored(utc_now())
        try:
            with self._connect_readonly() as conn:
                row = self._query_elevation_grant(conn, token, now)
        except sqlite3.OperationalError:
            with closing(self._connect()) as conn:
                row = self._query_elevation_grant(conn, token, now)
        if not row:
            return None
        return {
            "elevated_until": str(row["elevated_until"]),
            "elevated_by_user_id": str(row["elevated_by_user_id"]),
        }

    def get_elevated_until(self, token: str | None) -> str | None:
        """Return the fixed expiration of a currently valid administrator grant."""
        grant = self.get_elevation_grant(token)
        return grant["elevated_until"] if grant else None

    def clear_elevation(self, token: str | None) -> bool:
        """Clear admin verification from one live browser session."""
        if not token:
            return False
        token_hash = self.hash_token(token)
        with closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                """
                UPDATE platform_sessions
                SET elevated_until = NULL, elevated_by_user_id = NULL
                WHERE token_hash = ? AND revoked_at IS NULL
                """,
                (token_hash,),
            )
            conn.commit()
        return cursor.rowcount > 0

    def _query_session_user(self, conn: sqlite3.Connection, token_hash: str, now):
        return conn.execute(
            """
            SELECT u.*, s.last_seen_at AS session_last_seen_at
            FROM platform_sessions s
            JOIN platform_users u ON u.id = s.user_id
            WHERE s.token_hash = ?
              AND s.revoked_at IS NULL
              AND u.disabled = 0
              AND s.expires_at > ?
              AND s.idle_expires_at > ?
              AND s.created_at > ?
            """,
            (token_hash, utc_iso_stored(now), utc_iso_stored(now),
             utc_iso_stored(now - timedelta(hours=SESSION_ABSOLUTE_HOURS))),
        ).fetchone()

    def get_user_for_token(self, token: str | None, *, refresh: bool = True) -> CurrentUser | None:
        if not token:
            return None
        token_hash = self.hash_token(token)
        now = utc_now()
        mono_now = time.monotonic()
        db_stamp = self._auth_db_stamp()
        with self._session_cache_lock:
            cached = self._session_cache.get(token_hash)
            if (
                cached is not None
                and cached[1] > mono_now
                and cached[2] == db_stamp
                and (not refresh or seen_recently(cached[3], now))
            ):
                return cached[0]
        try:
            with self._connect_readonly() as conn:
                row = self._query_session_user(conn, token_hash, now)
        except sqlite3.OperationalError:
            with self._lock, closing(self._connect()) as conn:
                row = self._query_session_user(conn, token_hash, now)
        if not row:
            self._invalidate_session_cache((token_hash,))
            return None
        last_seen_str = str(row["session_last_seen_at"] or "")
        if refresh and not seen_recently(row["session_last_seen_at"], now):
            # 节流：last_seen 距上次刷新不足 60s 时跳过 UPDATE。
            # 轮询类请求（/test/status、/notifications 等）每 1~2s 一次，
            # 每次都写认证库会把读请求全变成 SQLite 写热点。
            idle_deadline = utc_iso_stored(now + timedelta(hours=SESSION_IDLE_HOURS))
            with self._lock, closing(self._connect()) as conn:
                conn.execute(
                    """
                    UPDATE platform_sessions
                    SET last_seen_at = ?, idle_expires_at = ?
                    WHERE token_hash = ?
                      AND last_seen_at < ?
                    """,
                    (
                        utc_iso_stored(now),
                        idle_deadline,
                        token_hash,
                        utc_iso_stored(now - timedelta(seconds=60)),
                    ),
                )
                conn.commit()
            last_seen_str = utc_iso_stored(now)
            db_stamp = self._auth_db_stamp()
        user = self._row_to_user(row)
        if user is not None:
            with self._session_cache_lock:
                if len(self._session_cache) >= SESSION_CACHE_MAX_ENTRIES:
                    self._session_cache.clear()
                self._session_cache[token_hash] = (
                    user,
                    mono_now + SESSION_CACHE_TTL_SECONDS,
                    db_stamp,
                    last_seen_str,
                )
        return user


    def list_users(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT u.id, u.username, u.role, u.display_name, u.disabled,
                       u.created_at, u.updated_at,
                       COUNT(CASE WHEN s.revoked_at IS NULL
                                   AND s.expires_at > ?
                                   AND s.idle_expires_at > ?
                                  THEN 1 END) AS active_session_count,
                       MAX(CASE WHEN s.revoked_at IS NULL
                                THEN s.last_seen_at END) AS last_seen_at
                FROM platform_users u
                LEFT JOIN platform_sessions s ON s.user_id = u.id
                GROUP BY u.id
                ORDER BY username
                """,
                (utc_iso_stored(utc_now()), utc_iso_stored(utc_now())),
            ).fetchall()
        return [dict(row) for row in rows]


auth_service = AuthService()
