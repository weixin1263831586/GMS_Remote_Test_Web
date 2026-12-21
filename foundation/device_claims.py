"""Durable, process-safe device claims shared by every execution mode."""

from __future__ import annotations

import sqlite3
import threading
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

from foundation.database import ensure_schema, open_memory_sqlite, open_write_sqlite
from foundation.timestamps import utc_iso, utc_now


def _expires(ttl_seconds: int) -> str:
    return utc_iso(utc_now() + timedelta(seconds=max(30, int(ttl_seconds))))


EXPIRY_RISK_SAFE_RELEASE = "safe_release"
EXPIRY_RISK_CONFIRM_EXIT = "confirm_exit"
EXPIRY_RISK_UNKNOWN = "unknown"

VALID_EXPIRY_RISKS = frozenset({
    EXPIRY_RISK_SAFE_RELEASE,
    EXPIRY_RISK_CONFIRM_EXIT,
    EXPIRY_RISK_UNKNOWN,
})

# Passive holds may expire back to idle on TTL without leaving remote work
# running on hardware. Side-effecting or unrecognized operations fail closed to
# review_required until an elevated administrator audits device state.
_SAFE_RELEASE_SOURCE_TYPES = frozenset({
    "local",
    "cluster-reservation",
    "read_only",
    "read-only",
})

_CONFIRM_EXIT_SOURCE_TYPES = frozenset({
    "aoa",
    "aoa-stream-start",
    "apk-deploy",
    "cluster-device-action",
    "cluster-device-export",
    "cluster-firmware",
    "cluster-job",
    "cluster-usbip",
    "debug-session",
    "device_action",
    "firmware",
    "gsi",
    "terminal",
    "test",
})


def classify_claim_expiry_risk(
    source_type: str | None,
    expiry_risk: str | None = None,
) -> str:
    """Resolve lease expiry policy from operation risk, failing closed."""
    if expiry_risk is not None:
        candidate = str(expiry_risk).strip().lower()
        if candidate in VALID_EXPIRY_RISKS:
            return candidate
        return EXPIRY_RISK_UNKNOWN
    normalized = str(source_type or "").strip().lower()
    if normalized in _SAFE_RELEASE_SOURCE_TYPES:
        return EXPIRY_RISK_SAFE_RELEASE
    if normalized in _CONFIRM_EXIT_SOURCE_TYPES or normalized.startswith("local-"):
        return EXPIRY_RISK_CONFIRM_EXIT
    return EXPIRY_RISK_UNKNOWN


class DeviceClaimRegistry:
    """Atomic ownership registry for local, cluster, and automation devices."""

    def __init__(self, db_path: str | Path | None):
        self.db_path = Path(db_path) if db_path is not None else None
        self._lock = threading.RLock()
        self._memory_conn: sqlite3.Connection | None = None

    def _connect(self) -> sqlite3.Connection:
        if self.db_path is None:
            if self._memory_conn is None:
                self._memory_conn = open_memory_sqlite()
                self._initialize(self._memory_conn)
            conn = self._memory_conn
            conn.execute("PRAGMA busy_timeout=30000")
            return conn
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = open_write_sqlite(self.db_path)
        # File-backed registries may be opened concurrently by Web, Worker and
        # CLI processes; route first-time initialisation through ensure_schema
        # so it is per-process cached and the DDL below runs under the SQLite
        # write lock instead of racing (repository migration rule).
        ensure_schema(conn, self.db_path, self._initialize)
        return conn

    def _initialize(self, conn: sqlite3.Connection) -> None:
        # Hold BEGIN IMMEDIATE across the DDL so concurrent first-time
        # initialisers serialise; every statement is IF NOT EXISTS, so the
        # process that loses the race is a no-op. user_version stamps the
        # schema generation for ensure_schema's identity check.
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS device_claims (
                    id TEXT PRIMARY KEY,
                    device_key TEXT NOT NULL,
                    worker_id TEXT NOT NULL,
                    serial TEXT NOT NULL,
                    owner_id TEXT NOT NULL,
                    username TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    source_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    expiry_risk TEXT NOT NULL DEFAULT 'unknown',
                    task_id TEXT NOT NULL DEFAULT '',
                    review_actor_id TEXT NOT NULL DEFAULT '',
                    review_reason TEXT NOT NULL DEFAULT '',
                    reviewed_at TEXT NOT NULL DEFAULT '',
                    generation INTEGER NOT NULL,
                    acquired_at TEXT NOT NULL,
                    heartbeat_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    released_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """CREATE UNIQUE INDEX IF NOT EXISTS idx_active_device_claim
                   ON device_claims(device_key) WHERE status='active'"""
            )
            conn.execute(
                """CREATE INDEX IF NOT EXISTS idx_device_claim_source
                   ON device_claims(source_id,status)"""
            )
            conn.execute(
                """CREATE INDEX IF NOT EXISTS idx_device_claim_owner
                   ON device_claims(owner_id,status)"""
            )
            conn.execute(
                """CREATE UNIQUE INDEX IF NOT EXISTS idx_review_device_claim
                   ON device_claims(device_key) WHERE status='review_required'"""
            )
            user_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if user_version < 2:
                cols = {
                    row[1]
                    for row in conn.execute("PRAGMA table_info(device_claims)").fetchall()
                }
                added_risk = "expiry_risk" not in cols
                for col, ddl in (
                    ("expiry_risk", "TEXT NOT NULL DEFAULT 'unknown'"),
                    ("task_id", "TEXT NOT NULL DEFAULT ''"),
                    ("review_actor_id", "TEXT NOT NULL DEFAULT ''"),
                    ("review_reason", "TEXT NOT NULL DEFAULT ''"),
                    ("reviewed_at", "TEXT NOT NULL DEFAULT ''"),
                ):
                    if col not in cols:
                        conn.execute(f"ALTER TABLE device_claims ADD COLUMN {col} {ddl}")
                if added_risk:
                    for row in conn.execute(
                        "SELECT id, source_type FROM device_claims"
                    ).fetchall():
                        conn.execute(
                            "UPDATE device_claims SET expiry_risk=? WHERE id=?",
                            (classify_claim_expiry_risk(row["source_type"]), row["id"]),
                        )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS device_claim_reviews (
                    id TEXT PRIMARY KEY,
                    claim_id TEXT NOT NULL,
                    device_key TEXT NOT NULL,
                    worker_id TEXT NOT NULL,
                    serial TEXT NOT NULL,
                    owner_id TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    source_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    expiry_risk TEXT NOT NULL,
                    reviewer_id TEXT NOT NULL,
                    actor_id TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    reviewed_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """CREATE INDEX IF NOT EXISTS idx_device_claim_reviews_device
                   ON device_claim_reviews(device_key, reviewed_at)"""
            )
            # A group identifies one acquisition, never a reusable owner/source.
            # Legacy firmware AOA sources embed the exact parent claim ID.
            cols = {row[1] for row in conn.execute("PRAGMA table_info(device_claims)")}
            if "claim_group_id" not in cols:
                conn.execute("ALTER TABLE device_claims ADD COLUMN claim_group_id TEXT NOT NULL DEFAULT ''")
                conn.execute("UPDATE device_claims SET claim_group_id=id")
                conn.execute("""
                    UPDATE device_claims AS child SET claim_group_id=(
                        SELECT parent.claim_group_id FROM device_claims AS parent
                        WHERE child.source_id='firmware-aoa:' || parent.id
                          AND parent.owner_id=child.owner_id AND parent.source_type='firmware'
                          AND child.source_type='firmware' AND parent.id!=child.id
                    ) WHERE EXISTS (
                        SELECT 1 FROM device_claims AS parent
                        WHERE child.source_id='firmware-aoa:' || parent.id
                          AND parent.owner_id=child.owner_id AND parent.source_type='firmware'
                          AND child.source_type='firmware' AND parent.id!=child.id
                    )
                """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_device_claim_group ON device_claims(claim_group_id,status)")
            conn.execute("PRAGMA user_version = 3")
        except Exception:
            conn.rollback()
            raise
        conn.commit()

    def _close(self, conn: sqlite3.Connection) -> None:
        if self.db_path is not None:
            conn.close()

    @staticmethod
    def _claim_dict(row: sqlite3.Row) -> dict[str, Any]:
        return dict(row)

    @staticmethod
    def _normalize_devices(devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
        normalized: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in devices:
            key = str(item.get("device_key") or "").strip()
            worker_id = str(item.get("worker_id") or "").strip()
            serial = str(item.get("serial") or "").strip()
            if not key or not worker_id or not serial or key in seen:
                continue
            seen.add(key)
            normalized.append(
                {
                    "device_key": key,
                    "worker_id": worker_id,
                    "serial": serial,
                    "generation_floor": max(
                        1, int(item.get("generation_floor") or 1)
                    ),
                }
            )
        if not normalized:
            raise ValueError("at least one device claim is required")
        return normalized

    def _expire(self, conn: sqlite3.Connection, now: str) -> int:
        isolated = conn.execute(
            """UPDATE device_claims SET status='review_required',
                 review_reason=COALESCE(NULLIF(review_reason,''),'Related dangerous lease expired')
               WHERE status='active' AND claim_group_id IN (
                   SELECT claim_group_id FROM device_claims
                   WHERE status='active' AND expires_at<=? AND expiry_risk != ?
               )""",
            (now, EXPIRY_RISK_SAFE_RELEASE),
        )
        expired = conn.execute(
            """UPDATE device_claims SET status='expired',released_at=?
               WHERE status='active' AND expires_at<=?
                 AND expiry_risk = ?""",
            (now, now, EXPIRY_RISK_SAFE_RELEASE),
        )
        return isolated.rowcount + expired.rowcount

    def acquire(
        self,
        devices: list[dict[str, Any]],
        *,
        owner_id: str,
        username: str,
        source_type: str,
        source_id: str,
        ttl_seconds: int,
        allow_existing_source: bool = True,
        expiry_risk: str | None = None,
        task_id: str = "",
        parent_claim: dict[str, Any] | None = None,
    ) -> tuple[bool, list[dict[str, Any]]]:
        requested = self._normalize_devices(devices)
        owner_id = str(owner_id or "").strip()
        source_id = str(source_id or "").strip()
        if not owner_id or not source_id:
            raise ValueError("device claim owner and source are required")
        resolved_source_type = str(source_type or "unknown").strip() or "unknown"
        resolved_risk = classify_claim_expiry_risk(resolved_source_type, expiry_risk)
        resolved_task_id = str(task_id or source_id).strip()
        now = utc_iso()
        expires_at = _expires(ttl_seconds)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._expire(conn, now)
                group_id = f"group-{uuid.uuid4().hex}"
                if parent_claim is not None:
                    parent = conn.execute(
                        "SELECT * FROM device_claims WHERE id=? AND generation=? AND status='active'",
                        (parent_claim["id"], parent_claim["generation"]),
                    ).fetchone()
                    if (parent is None or parent["owner_id"] != owner_id
                            or parent["device_key"] != parent_claim.get("device_key")
                            or parent["source_id"] != parent_claim.get("source_id")
                            or parent["source_type"] != parent_claim.get("source_type")):
                        conn.commit()
                        return False, []
                    group_id = parent["claim_group_id"]
                conflicts: list[dict[str, Any]] = []
                existing_by_key: dict[str, sqlite3.Row] = {}
                for device in requested:
                    # A historical partial release may leave only its USB
                    # sibling isolated. Inventory loss must not bypass that
                    # persisted relationship when the main key is requested.
                    blocked = conn.execute(
                        """SELECT DISTINCT held.* FROM device_claims AS original
                           JOIN device_claims AS held ON held.claim_group_id=original.claim_group_id
                           WHERE original.device_key=? AND held.status='review_required'""",
                        (device["device_key"],),
                    ).fetchall()
                    if blocked:
                        conflicts.extend(self._claim_dict(item) for item in blocked)
                        continue
                    row = conn.execute(
                        """SELECT * FROM device_claims WHERE device_key=?
                           AND status IN ('active', 'review_required')""",
                        (device["device_key"],),
                    ).fetchone()
                    if row:
                        existing_by_key[device["device_key"]] = row
                        if (
                            row["status"] != "active"
                            or row["owner_id"] != owner_id
                            or row["source_id"] != source_id
                            or not allow_existing_source
                            or (parent_claim is not None and row["claim_group_id"] != group_id)
                        ):
                            conflicts.append(self._claim_dict(row))
                if conflicts:
                    # Expiry transitions are independent of the rejected acquisition.
                    conn.commit()
                    return False, conflicts

                records = []
                for device in requested:
                    existing = existing_by_key.get(device["device_key"])
                    if existing:
                        conn.execute(
                            """UPDATE device_claims SET heartbeat_at=?,expires_at=?
                               WHERE id=? AND status='active'""",
                            (now, expires_at, existing["id"]),
                        )
                        records.append(
                            {
                                **self._claim_dict(existing),
                                "heartbeat_at": now,
                                "expires_at": expires_at,
                            }
                        )
                        continue
                    generation = max(
                        int(device["generation_floor"]),
                        int(
                        conn.execute(
                            """SELECT COALESCE(MAX(generation),0)+1
                               FROM device_claims WHERE device_key=?""",
                            (device["device_key"],),
                        ).fetchone()[0]
                        ),
                    )
                    claim_id = f"claim-{uuid.uuid4().hex}"
                    conn.execute(
                        """INSERT INTO device_claims
                           (id,device_key,worker_id,serial,owner_id,username,
                            source_type,source_id,status,expiry_risk,task_id,
                            review_actor_id,review_reason,reviewed_at,generation,
                            acquired_at,heartbeat_at,expires_at,released_at,claim_group_id)
                           VALUES(?,?,?,?,?,?,?,?,'active',?,?,'','','',?,?,?,?,'',?)""",
                        (
                            claim_id,
                            device["device_key"],
                            device["worker_id"],
                            device["serial"],
                            owner_id,
                            str(username or owner_id),
                            resolved_source_type,
                            source_id,
                            resolved_risk,
                            resolved_task_id,
                            generation,
                            now,
                            now,
                            expires_at,
                            group_id,
                        ),
                    )
                    records.append(
                        dict(
                            id=claim_id,
                            **{
                                key: value for key, value in device.items()
                                if key != "generation_floor"
                            },
                            owner_id=owner_id,
                            username=str(username or owner_id),
                            source_type=resolved_source_type,
                            source_id=source_id,
                            status="active",
                            claim_group_id=group_id,
                            expiry_risk=resolved_risk,
                            task_id=resolved_task_id,
                            review_actor_id="",
                            review_reason="",
                            reviewed_at="",
                            generation=generation,
                            acquired_at=now,
                            heartbeat_at=now,
                            expires_at=expires_at,
                            released_at="",
                        )
                    )
                conn.commit()
                return True, records
            except Exception:
                conn.rollback()
                raise
            finally:
                self._close(conn)

    def held_claim(self, device_key: str) -> dict[str, Any] | None:
        """Active lease or a physical lock isolated for manual review."""
        now = utc_iso()
        with self._lock:
            conn = self._connect()
            try:
                self._expire(conn, now)
                row = conn.execute(
                    """SELECT * FROM device_claims WHERE device_key=?
                       AND status IN ('active', 'review_required')""",
                    (device_key,),
                ).fetchone()
                conn.commit()
                return self._claim_dict(row) if row else None
            finally:
                self._close(conn)

    def claim_is_active(self, lease_id: str, generation: int | None) -> bool:
        """Return True only if ``lease_id`` still holds an active lease at ``generation``."""
        cleaned = str(lease_id or "").strip()
        if not cleaned or generation is None:
            return False
        now = utc_iso()
        with self._lock:
            conn = self._connect()
            try:
                self._expire(conn, now)
                row = conn.execute(
                    """SELECT 1 FROM device_claims
                       WHERE id=? AND generation=? AND status='active' LIMIT 1""",
                    (cleaned, int(generation)),
                ).fetchone()
                conn.commit()
                return row is not None
            finally:
                self._close(conn)

    @staticmethod
    def _review_group_rows(conn: sqlite3.Connection, device_key: str, expected_claim: dict):
        row = conn.execute(
            "SELECT * FROM device_claims WHERE device_key=? AND status='review_required'",
            (device_key,),
        ).fetchone()
        if row is None or any(row[key] != expected_claim.get(key)
                             for key in ("id", "generation", "owner_id", "source_id", "source_type")):
            return None, []
        # Include historical members' keys so an active successor on a formerly
        # released main device cannot be mistaken for part of the old group.
        members = conn.execute(
            "SELECT * FROM device_claims WHERE claim_group_id=? ORDER BY device_key,id",
            (row["claim_group_id"],),
        ).fetchall()
        held = []
        for key in sorted({member["device_key"] for member in members}):
            current = conn.execute(
                "SELECT * FROM device_claims WHERE device_key=? AND status IN ('active','review_required')",
                (key,),
            ).fetchall()
            if any(item["claim_group_id"] != row["claim_group_id"] for item in current):
                return None, []
            held.extend(current)
        return row, held

    def review_group_snapshot(self, device_key: str, *, expected_claim: dict) -> list[dict]:
        """Snapshot the exact currently held members, including active blockers."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._expire(conn, utc_iso())
                row, held = self._review_group_rows(conn, device_key, expected_claim)
                conn.commit()
                return [self._claim_dict(item) for item in held] if row is not None else []
            except Exception:
                conn.rollback()
                raise
            finally:
                self._close(conn)

    def release_review(
        self,
        device_key: str,
        *,
        expected_claim: dict[str, Any],
        reviewer_id: str,
        actor_id: str = "",
        reason: str = "",
        task_id: str = "",
        expected_group: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """Review an exact resource set atomically; never expand a stale confirmation."""
        actor = str(actor_id or reviewer_id or "").strip()
        reviewer = str(reviewer_id or actor or "").strip()
        if not reviewer or not actor:
            raise ValueError("reviewer and actor_id are required")
        cleaned_reason = str(reason or "").strip()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                now = utc_iso()
                self._expire(conn, now)
                row, held = self._review_group_rows(conn, device_key, expected_claim)
                expected = expected_group if expected_group is not None else [expected_claim]
                wanted = {(item.get("id"), item.get("generation")) for item in expected}
                actual = {(item["id"], item["generation"]) for item in held}
                if (row is None or not held or wanted != actual or len(wanted) != len(expected)
                        or any(item["status"] != "review_required" for item in held)):
                    conn.commit()
                    return None
                released_group = []
                for member in held:
                    resolved_task_id = str(member["task_id"] or member["source_id"] or "").strip()
                    if member["id"] == row["id"] and task_id:
                        resolved_task_id = str(task_id).strip()
                    review_id = f"review-{uuid.uuid4().hex}"
                    changed = conn.execute(
                        """UPDATE device_claims SET status='reviewed',released_at=?,
                           review_actor_id=?,review_reason=?,reviewed_at=?
                           WHERE id=? AND generation=? AND status='review_required'""",
                        (now, actor, cleaned_reason, now, member["id"], member["generation"]),
                    ).rowcount
                    if changed != 1:
                        conn.rollback()
                        return None
                    conn.execute(
                        """INSERT INTO device_claim_reviews
                           (id,claim_id,device_key,worker_id,serial,owner_id,
                            source_type,source_id,task_id,generation,expiry_risk,
                            reviewer_id,actor_id,reason,reviewed_at)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (review_id, member["id"], member["device_key"], member["worker_id"],
                         member["serial"], member["owner_id"], member["source_type"],
                         member["source_id"], resolved_task_id, member["generation"],
                         member["expiry_risk"], reviewer, actor, cleaned_reason, now),
                    )
                    released_group.append({
                        **self._claim_dict(member), "status": "reviewed", "released_at": now,
                        "reviewer_id": reviewer, "actor_id": actor, "review_actor_id": actor,
                        "reason": cleaned_reason, "review_reason": cleaned_reason,
                        "task_id": resolved_task_id, "reviewed_at": now, "review_id": review_id,
                    })
                conn.commit()
                primary = next(item for item in released_group if item["id"] == row["id"])
                return {**primary, "released_claims": released_group}
            except Exception:
                conn.rollback()
                raise
            finally:
                self._close(conn)

    def review_release(
        self,
        device_key: str,
        *,
        expected_claim: dict[str, Any],
        reviewer_id: str,
        actor_id: str = "",
        reason: str = "",
        task_id: str = "",
    ) -> dict[str, Any] | None:
        return self.release_review(
            device_key,
            expected_claim=expected_claim,
            reviewer_id=reviewer_id,
            actor_id=actor_id,
            reason=reason,
            task_id=task_id,
        )

    def list_review_events(
        self,
        *,
        device_key: str | None = None,
        source_id: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        values: list[str] = []
        if device_key:
            clauses.append("device_key=?")
            values.append(device_key)
        if source_id:
            clauses.append("source_id=?")
            values.append(source_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    f"SELECT * FROM device_claim_reviews {where} ORDER BY reviewed_at DESC",
                    values,
                ).fetchall()
                return [self._claim_dict(row) for row in rows]
            finally:
                self._close(conn)

    def mark_review_required(
        self,
        source_id: str,
        *,
        reason: str = "",
        device_keys: list[str] | None = None,
        lease_id: str | None = None,
        generation: int | None = None,
    ) -> int:
        """Isolate active claims for review, optionally fencing the exact lease generation."""
        if (lease_id is None) != (generation is None):
            raise ValueError("lease_id and generation must be supplied together")
        cleaned = str(source_id or "").strip()
        if not cleaned:
            return 0
        clauses = ["source_id=?", "status='active'"]
        values: list[Any] = [str(reason or "").strip(), cleaned]
        if lease_id is not None:
            clauses.extend(["id=?", "generation=?"])
            values.extend([lease_id, int(generation)])
        if device_keys:
            placeholders = ",".join("?" for _ in device_keys)
            clauses.append(f"device_key IN ({placeholders})")
            values.extend(device_keys)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cursor = conn.execute(
                    f"""UPDATE device_claims
                        SET status='review_required',
                            review_reason=COALESCE(NULLIF(review_reason, ''), ?)
                        WHERE {' AND '.join(clauses)}""",
                    values,
                )
                conn.commit()
                return int(cursor.rowcount)
            except Exception:
                conn.rollback()
                raise
            finally:
                self._close(conn)

    def isolate_recorded_group(self, leases: list[tuple[str, str, int]], *, reason: str) -> bool:
        """Isolate precisely recorded held leases in a single acquisition group.

        Expired risky leases already in review are accepted; a successor or
        missing group member refuses the transition rather than touching it.
        """
        if not leases or len(set(leases)) != len(leases):
            return False
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._expire(conn, utc_iso())
                rows = []
                for key, lease_id, generation in leases:
                    row = conn.execute(
                        """SELECT * FROM device_claims WHERE device_key=? AND id=? AND generation=?
                           AND status IN ('active','review_required')""",
                        (key, lease_id, generation),
                    ).fetchone()
                    if row is None:
                        conn.commit()
                        return False
                    rows.append(row)
                groups = {row["claim_group_id"] for row in rows}
                if len(groups) != 1:
                    conn.commit()
                    return False
                current = conn.execute(
                    """SELECT id FROM device_claims WHERE claim_group_id=?
                       AND status IN ('active','review_required')""", (next(iter(groups)),),
                ).fetchall()
                if {row["id"] for row in current} != {row["id"] for row in rows}:
                    conn.commit()
                    return False
                conn.executemany(
                    """UPDATE device_claims SET status='review_required',
                       review_reason=COALESCE(NULLIF(review_reason,''),?)
                       WHERE id=? AND generation=? AND status IN ('active','review_required')""",
                    [(reason, row["id"], row["generation"]) for row in rows],
                )
                conn.commit()
                return True
            except Exception:
                conn.rollback()
                raise
            finally:
                self._close(conn)

    def require_exit_confirmation(self, claims: list[dict[str, Any]]) -> bool:
        """Protect live, exact leases that are about to authorize device mutations."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._expire(conn, utc_iso())
                groups = set()
                for claim in claims:
                    changed = conn.execute(
                        """UPDATE device_claims SET expiry_risk=?
                           WHERE device_key=? AND id=? AND generation=? AND source_id=?
                             AND owner_id=? AND status='active'""",
                        (EXPIRY_RISK_CONFIRM_EXIT, claim["device_key"], claim["id"], claim["generation"],
                         claim["source_id"], claim["owner_id"]),
                    )
                    if changed.rowcount != 1:
                        conn.rollback()
                        return False
                    group = conn.execute(
                        "SELECT claim_group_id FROM device_claims WHERE id=?", (claim["id"],),
                    ).fetchone()
                    groups.add((group["claim_group_id"], claim["owner_id"]))
                for group_id, owner_id in groups:
                    members = conn.execute(
                        "SELECT owner_id,status FROM device_claims WHERE claim_group_id=?", (group_id,),
                    ).fetchall()
                    if any(row["status"] != "active" or row["owner_id"] != owner_id for row in members):
                        conn.rollback()
                        return False
                    conn.execute(
                        "UPDATE device_claims SET expiry_risk=? WHERE claim_group_id=? AND owner_id=?",
                        (EXPIRY_RISK_CONFIRM_EXIT, group_id, owner_id),
                    )
                conn.commit()
                return True
            except Exception:
                conn.rollback()
                raise
            finally:
                self._close(conn)

    def active_claim(self, device_key: str) -> dict[str, Any] | None:
        now = utc_iso()
        with self._lock:
            conn = self._connect()
            try:
                self._expire(conn, now)
                row = conn.execute(
                    "SELECT * FROM device_claims WHERE device_key=? AND status='active'",
                    (device_key,),
                ).fetchone()
                conn.commit()
                return self._claim_dict(row) if row else None
            finally:
                self._close(conn)

    def list_active(
        self,
        *,
        worker_id: str | None = None,
        owner_id: str | None = None,
        include_isolated: bool = False,
    ) -> list[dict[str, Any]]:
        now = utc_iso()
        clauses = [
            "status IN ('active', 'review_required')" if include_isolated else "status='active'"
        ]
        values: list[str] = []
        if worker_id:
            clauses.append("worker_id=?")
            values.append(worker_id)
        if owner_id:
            clauses.append("owner_id=?")
            values.append(owner_id)
        with self._lock:
            conn = self._connect()
            try:
                self._expire(conn, now)
                rows = conn.execute(
                    f"SELECT * FROM device_claims WHERE {' AND '.join(clauses)}",
                    values,
                ).fetchall()
                conn.commit()
                return [self._claim_dict(row) for row in rows]
            finally:
                self._close(conn)

    def historical_isolated_claims(self, device_keys: list[str]) -> dict[str, list[dict[str, Any]]]:
        """Find still-isolated original group members without live USB inventory."""
        keys = list(dict.fromkeys(device_keys))
        result = {key: [] for key in keys}
        if not keys:
            return result
        with self._lock:
            conn = self._connect()
            try:
                self._expire(conn, utc_iso())
                # Bound the SQL parameters for large device management pages.
                for start in range(0, len(keys), 500):
                    batch = keys[start:start + 500]
                    placeholders = ",".join("?" for _ in batch)
                    rows = conn.execute(
                        f"""SELECT DISTINCT original.device_key AS original_key, held.*
                            FROM device_claims AS original JOIN device_claims AS held
                              ON held.claim_group_id=original.claim_group_id
                            WHERE original.device_key IN ({placeholders})
                              AND held.status='review_required'
                            ORDER BY original_key,held.device_key,held.id""",
                        batch,
                    ).fetchall()
                    for row in rows:
                        record = self._claim_dict(row)
                        key = record.pop("original_key")
                        result[key].append(record)
                conn.commit()
                return result
            finally:
                self._close(conn)

    def list_by_source(self, source_id: str) -> list[dict[str, Any]]:
        """Active claims currently held under one source_id."""
        now = utc_iso()
        with self._lock:
            conn = self._connect()
            try:
                self._expire(conn, now)
                rows = conn.execute(
                    "SELECT * FROM device_claims WHERE source_id=? AND status='active'",
                    (source_id,),
                ).fetchall()
                conn.commit()
                return [self._claim_dict(row) for row in rows]
            finally:
                self._close(conn)

    def renew_recorded_groups(
        self, anchors: list[tuple[str, str, int]], *, owner_id: str,
        source_id: str, ttl_seconds: int, required_keys: set[str] | None = None,
        unique_task_source: bool = False,
    ) -> bool:
        """Renew persisted acquisition groups, not the current inventory aliases.

        Anchors are original execution fences. All members must still be active;
        an expired, isolated, released or replaced member fails the whole renewal.
        Cross-source extensions belong to the group only after fenced acquisition.
        """
        if not anchors or not owner_id or not source_id or len(set(anchors)) != len(anchors):
            return False
        now = utc_iso()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._expire(conn, now)
                groups = set()
                for key, lease_id, generation in anchors:
                    row = conn.execute(
                        """SELECT * FROM device_claims WHERE device_key=? AND id=? AND generation=?
                           AND owner_id=? AND source_id=? AND status='active'""",
                        (key, lease_id, generation, owner_id, source_id),
                    ).fetchone()
                    if row is None:
                        conn.commit()
                        return False
                    groups.add(row["claim_group_id"])
                members = []
                for group in sorted(groups):
                    members.extend(conn.execute(
                        "SELECT * FROM device_claims WHERE claim_group_id=?", (group,),
                    ).fetchall())
                if unique_task_source:
                    # Job/reservation IDs are durable unique task identities. Include
                    # pre-v3 alias rows whose migration preserved singleton groups.
                    if not source_id.startswith(("job:", "reservation:")):
                        conn.commit()
                        return False
                    source_rows = conn.execute(
                        "SELECT * FROM device_claims WHERE source_id=?", (source_id,),
                    ).fetchall()
                    if len({row["device_key"] for row in source_rows}) != len(source_rows):
                        conn.commit()
                        return False
                    members = list({row["id"]: row for row in (*members, *source_rows)}.values())
                if any(row["owner_id"] != owner_id or row["status"] != "active" for row in members):
                    conn.commit()
                    return False
                if required_keys is not None and not required_keys <= {row["device_key"] for row in members}:
                    conn.commit()
                    return False
                expires_at = _expires(ttl_seconds)
                conn.executemany(
                    "UPDATE device_claims SET heartbeat_at=?,expires_at=? WHERE id=? AND generation=? AND status='active'",
                    [(now, expires_at, row["id"], row["generation"]) for row in members],
                )
                conn.commit()
                return True
            except Exception:
                conn.rollback()
                raise
            finally:
                self._close(conn)

    def renew_task_source(self, source_id: str, *, owner_id: str,
                          required_keys: set[str], ttl_seconds: int) -> bool:
        """Renew a unique persisted reservation without acquiring replacements."""
        if not source_id.startswith("reservation:") or not required_keys:
            return False
        anchors = [
            (row["device_key"], row["id"], row["generation"])
            for row in self.list_by_source(source_id)
            if row["owner_id"] == owner_id and row["device_key"] in required_keys
        ]
        if {key for key, _, _ in anchors} != required_keys:
            return False
        return self.renew_recorded_groups(
            anchors, owner_id=owner_id, source_id=source_id, ttl_seconds=ttl_seconds,
            required_keys=required_keys, unique_task_source=True,
        )

    def isolate_task_anchors(self, anchors: list[tuple[str, str, int]], *,
                             owner_id: str, source_id: str, reason: str) -> int:
        """Quarantine surviving original acquisition groups, including fenced extensions."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                groups = set()
                for key, lease_id, generation in anchors:
                    row = conn.execute(
                        """SELECT claim_group_id FROM device_claims WHERE device_key=?
                           AND id=? AND generation=? AND owner_id=? AND source_id=?""",
                        (key, lease_id, generation, owner_id, source_id),
                    ).fetchone()
                    if row is not None:
                        groups.add(row["claim_group_id"])
                changed = 0
                for group in sorted(groups):
                    changed += conn.execute(
                        """UPDATE device_claims SET status='review_required',review_reason=?
                           WHERE claim_group_id=? AND owner_id=?
                           AND status='active'""",
                        (reason, group, owner_id),
                    ).rowcount
                conn.commit()
                return changed
            except Exception:
                conn.rollback()
                raise
            finally:
                self._close(conn)

    def renew(
        self,
        source_id: str,
        ttl_seconds: int,
        *,
        device_keys: list[str] | None = None,
    ) -> int:
        now = utc_iso()
        clauses = ["source_id=?", "status='active'"]
        values: list[Any] = [source_id]
        if device_keys:
            placeholders = ",".join("?" for _ in device_keys)
            clauses.append(f"device_key IN ({placeholders})")
            values.extend(device_keys)
        with self._lock:
            conn = self._connect()
            try:
                self._expire(conn, now)
                cursor = conn.execute(
                    f"""UPDATE device_claims SET heartbeat_at=?,expires_at=?
                        WHERE {' AND '.join(clauses)}""",
                    [now, _expires(ttl_seconds), *values],
                )
                conn.commit()
                return cursor.rowcount
            finally:
                self._close(conn)

    def transfer(
        self,
        old_source_id: str,
        new_source_id: str,
        *,
        source_type: str,
        ttl_seconds: int,
        owner_id: str | None = None,
        device_keys: list[str] | None = None,
        expiry_risk: str | None = None,
        task_id: str | None = None,
        expected_leases: list[tuple[str, str, int]] | None = None,
    ) -> int:
        resolved_source_type = str(source_type or "unknown").strip() or "unknown"
        resolved_risk = classify_claim_expiry_risk(resolved_source_type, expiry_risk)
        resolved_task_id = str(
            task_id if task_id is not None else new_source_id
        ).strip()
        now = utc_iso()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._expire(conn, now)
                rows = conn.execute(
                    "SELECT * FROM device_claims WHERE source_id=? AND status IN ('active','review_required')",
                    (old_source_id,),
                ).fetchall()
                if not rows:
                    conn.rollback()
                    return 0
                if owner_id and any(row["owner_id"] != owner_id for row in rows):
                    conn.rollback()
                    return 0
                if device_keys and {row["device_key"] for row in rows} != set(device_keys):
                    conn.commit()
                    return 0
                if any(row["status"] != "active" for row in rows):
                    conn.commit()
                    return 0
                if expected_leases is not None and (
                    len(set(expected_leases)) != len(expected_leases)
                    or set(expected_leases) != {(row["device_key"], row["id"], row["generation"]) for row in rows}
                ):
                    conn.commit()
                    return 0
                # Never transfer only the main rows while a related port or
                # proxy member is isolated or belongs to another operation.
                for group in {row["claim_group_id"] for row in rows}:
                    members = conn.execute(
                        "SELECT * FROM device_claims WHERE claim_group_id=?",
                        (group,),
                    ).fetchall()
                    if any(member["status"] != "active" or member["source_id"] != old_source_id
                           or member["owner_id"] != rows[0]["owner_id"] for member in members):
                        conn.commit()
                        return 0
                cursor = conn.execute(
                    """UPDATE device_claims SET source_id=?,source_type=?,
                           expiry_risk=?,task_id=?,heartbeat_at=?,expires_at=?
                       WHERE source_id=? AND status='active'""",
                    (
                        new_source_id,
                        resolved_source_type,
                        resolved_risk,
                        resolved_task_id,
                        now,
                        _expires(ttl_seconds),
                        old_source_id,
                    ),
                )
                conn.commit()
                return cursor.rowcount
            except Exception:
                conn.rollback()
                raise
            finally:
                self._close(conn)

    def release(
        self,
        source_id: str,
        *,
        status: str = "released",
        device_keys: list[str] | None = None,
    ) -> int:
        if status not in {"released", "cancelled", "converted", "expired", "failed", "reconciled", "reviewed"}:
            raise ValueError("invalid device claim release status")
        clauses = ["source_id=?", "status='active'"]
        values: list[Any] = [source_id]
        if device_keys:
            placeholders = ",".join("?" for _ in device_keys)
            clauses.append(f"device_key IN ({placeholders})")
            values.extend(device_keys)
        now = utc_iso()
        with self._lock:
            conn = self._connect()
            try:
                cursor = conn.execute(
                    f"""UPDATE device_claims SET status=?,released_at=?
                        WHERE {' AND '.join(clauses)}""",
                    [status, now, *values],
                )
                conn.commit()
                return cursor.rowcount
            finally:
                self._close(conn)

    def release_operation_if_current(self, device_key: str, lease_id: str,
                                     generation: int, source_id: str, *,
                                     status: str = "cancelled",
                                     other_leases: tuple[tuple[str, str, int], ...] = ()) -> bool:
        """Revoke an exact operation and its aliases without touching a successor."""
        if status not in {"released", "cancelled", "converted", "expired", "failed", "reconciled", "reviewed"}:
            raise ValueError("invalid device claim release status")
        now = utc_iso()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._expire(conn, now)
                row = conn.execute(
                    """SELECT * FROM device_claims WHERE device_key=? AND id=?
                       AND generation=? AND source_id=? AND status='active'""",
                    (device_key, lease_id, generation, source_id),
                ).fetchone()
                if row is None:
                    conn.commit()
                    return False
                explicit = {row["id"]}
                for other_key, other_id, other_generation in other_leases:
                    other = conn.execute(
                        """SELECT * FROM device_claims WHERE device_key=? AND id=?
                           AND generation=? AND source_id=?
                           AND owner_id=? AND status='active'""",
                        (other_key, other_id, other_generation, source_id, row["owner_id"]),
                    ).fetchone()
                    if other is None:
                        conn.commit()
                        return False
                    explicit.add(other["id"])
                # The source can be reused by another operation. Only the
                # selected acquisition group and explicitly recorded leases
                # are eligible, including aliases on another Worker.
                group = conn.execute(
                    """SELECT * FROM device_claims WHERE claim_group_id=?
                       AND source_id=? AND owner_id=?
                       AND status IN ('active','review_required')""",
                    (row["claim_group_id"], source_id, row["owner_id"]),
                ).fetchall()
                if any(member["status"] != "active" for member in group):
                    conn.commit()
                    return False
                explicit.update(member["id"] for member in group)
                conn.executemany(
                    """UPDATE device_claims SET
                       status=CASE WHEN ? AND expiry_risk != ? THEN 'review_required' ELSE ? END,
                       released_at=CASE WHEN ? AND expiry_risk != ? THEN '' ELSE ? END
                       WHERE id=? AND status='active'""",
                    [(status == "expired", EXPIRY_RISK_SAFE_RELEASE, status,
                      status == "expired", EXPIRY_RISK_SAFE_RELEASE, now, claim_id)
                     for claim_id in explicit],
                )
                conn.commit()
                return True
            except Exception:
                conn.rollback()
                raise
            finally:
                self._close(conn)

    def release_lease_if_current(
        self,
        device_key: str,
        lease_id: str,
        generation: int,
        source_id: str,
        *,
        status: str = "released",
    ) -> bool:
        """Release one lease row. A successor on this device stays."""
        if status not in {"released", "cancelled", "converted", "expired", "failed", "reconciled", "reviewed"}:
            raise ValueError("invalid device claim release status")
        if not device_key or not lease_id or not source_id or generation is None:
            return False
        now = utc_iso()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._expire(conn, now)
                cursor = conn.execute(
                    """UPDATE device_claims SET status=?,released_at=?
                       WHERE device_key=? AND id=? AND generation=?
                         AND source_id=? AND status='active'""",
                    (status, now, device_key, lease_id, int(generation), source_id),
                )
                conn.commit()
                return cursor.rowcount == 1
            except Exception:
                conn.rollback()
                raise
            finally:
                self._close(conn)

    def release_source_if_current(
        self,
        source_id: str,
        leases: list[tuple[str, str, int]],
        *,
        status: str = "released",
    ) -> bool:
        """Release the recorded leases of a source when each is still current.

        A source can span workers. The caller supplies each lease to release,
        and the check and update share one transaction.
        """
        if status not in {"released", "cancelled", "converted", "expired", "failed", "reconciled", "reviewed"}:
            raise ValueError("invalid device claim release status")
        if not leases:
            return False
        now = utc_iso()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._expire(conn, now)
                active = {
                    (row["device_key"], row["id"], row["generation"])
                    for row in conn.execute(
                        """SELECT device_key, id, generation FROM device_claims
                           WHERE source_id=? AND status='active'""",
                        (source_id,),
                    )
                }
                recorded = {(device_key, lease_id, int(generation)) for device_key, lease_id, generation in leases}
                if not recorded <= active:
                    conn.commit()
                    return False
                conn.executemany(
                    """UPDATE device_claims SET
                         status=CASE WHEN ? AND expiry_risk != ? THEN 'review_required' ELSE ? END,
                         released_at=CASE WHEN ? AND expiry_risk != ? THEN '' ELSE ? END
                       WHERE id=?""",
                    [(status == 'expired', EXPIRY_RISK_SAFE_RELEASE, status,
                      status == 'expired', EXPIRY_RISK_SAFE_RELEASE, now, lease_id)
                     for _, lease_id, _ in recorded],
                )
                conn.commit()
                return True
            except Exception:
                conn.rollback()
                raise
            finally:
                self._close(conn)

    def force_release(
        self, device_key: str, *, expected_claim: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """Release the current claim, optionally fencing against an observed owner/source."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                now = utc_iso()
                self._expire(conn, now)
                row = conn.execute(
                    "SELECT * FROM device_claims WHERE device_key=? AND status='active'",
                    (device_key,),
                ).fetchone()
                if row is not None and expected_claim is not None and any(
                    row[key] != expected_claim.get(key)
                    for key in ("id", "generation", "owner_id", "source_id", "source_type")
                ):
                    row = None
                if row:
                    conn.execute(
                        """UPDATE device_claims SET status='cancelled',released_at=?
                           WHERE id=? AND status='active'""",
                        (now, row["id"]),
                    )
                conn.commit()
                return self._claim_dict(row) if row else None
            except Exception:
                conn.rollback()
                raise
            finally:
                self._close(conn)
