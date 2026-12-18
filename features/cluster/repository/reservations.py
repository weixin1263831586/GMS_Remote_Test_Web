"""Durable device reservations spanning ATS flash and test stages."""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import timedelta
from typing import Any

from foundation.timestamps import utc_iso, utc_now

from ..operation_guards import (
    claim_conflict_message,
    release_current_operation_claim,
)


def _expires(seconds: int) -> str:
    return utc_iso(utc_now() + timedelta(seconds=max(60, seconds)))


class ClusterReservationRepositoryMixin:
    @staticmethod
    def _reservation_claim_fences(conn: sqlite3.Connection, reservation_id: str) -> list[tuple[str, str, int]]:
        """Only the immutable acquisition receipt authorizes a reservation operation."""
        rows = conn.execute(
            "SELECT claim_fences_json,device_id FROM cluster_device_reservations WHERE reservation_id=?",
            (reservation_id,),
        ).fetchall()
        if not rows or len({row["claim_fences_json"] for row in rows}) != 1:
            return []
        try:
            raw = json.loads(rows[0]["claim_fences_json"])
            if not isinstance(raw, list) or not raw:
                return []
            if any(not isinstance(item, list) or len(item) != 3
                   or not isinstance(item[0], str) or not item[0]
                   or not isinstance(item[1], str) or not item[1]
                   or type(item[2]) is not int or item[2] < 1 for item in raw):
                return []
            fences = [tuple(item) for item in raw]
        except (ValueError, TypeError):
            return []
        keys = {item[0] for item in fences}
        if len(keys) != len(fences) or not {row["device_id"] for row in rows} <= keys:
            return []
        return fences

    def _renew_reservation_claims(self, conn, reservation_id, owner_id, ttl_seconds):
        fences = self._reservation_claim_fences(conn, reservation_id)
        return bool(fences and self.claims.renew_recorded_groups(
            fences, owner_id=owner_id, source_id=f"reservation:{reservation_id}",
            ttl_seconds=ttl_seconds, unique_task_source=True,
        ))

    def _invalidate_reservation_metadata(self, conn, reservation_id, now):
        conn.execute(
            """UPDATE cluster_device_reservations SET status='expired',released_at=?
               WHERE reservation_id=? AND status='active'""",
            (now, reservation_id),
        )
        conn.execute(
            """UPDATE cluster_worker_devices SET state='available',updated_at=?
               WHERE state='reserved' AND id IN (
                   SELECT device_id FROM cluster_device_reservations WHERE reservation_id=?
               ) AND NOT EXISTS(SELECT 1 FROM device_leases
                                WHERE device_id=cluster_worker_devices.id AND status='active')
                 AND NOT EXISTS(SELECT 1 FROM cluster_device_reservations
                                WHERE device_id=cluster_worker_devices.id AND status='active')""",
            (now, reservation_id),
        )

    def _expire_device_reservations(self, conn: sqlite3.Connection, now: str | None = None) -> int:
        now = now or utc_iso()
        rows = conn.execute(
            """SELECT reservation_id,device_id FROM cluster_device_reservations
               WHERE status='active' AND expires_at<=?""",
            (now,),
        ).fetchall()
        if not rows:
            return 0
        conn.execute(
            """UPDATE cluster_device_reservations
               SET status='expired',released_at=?
               WHERE status='active' AND expires_at<=?""",
            (now, now),
        )
        for row in rows:
            conn.execute(
                """UPDATE cluster_worker_devices SET state='available',updated_at=?
                   WHERE id=? AND state='reserved'
                     AND NOT EXISTS(SELECT 1 FROM device_leases
                                    WHERE device_id=? AND status='active')
                     AND NOT EXISTS(SELECT 1 FROM cluster_device_reservations
                                    WHERE device_id=? AND status='active')""",
                (now, row["device_id"], row["device_id"], row["device_id"]),
            )
        expired = conn.execute(
            """SELECT DISTINCT reservation_id, owner_id
               FROM cluster_device_reservations
               WHERE status='expired' AND released_at=?""",
            (now,),
        ).fetchall()
        for row in expired:
            fences = self._reservation_claim_fences(conn, row["reservation_id"])
            if fences:
                self.claims.release_source_if_current(
                    f"reservation:{row['reservation_id']}", fences, status="expired",
                )
        return len(rows)

    def reserve_devices(
        self,
        worker_id: str,
        devices: list[str],
        *,
        owner_id: str,
        source_id: str,
        ttl_seconds: int = 6 * 60 * 60,
        username: str = "",
    ) -> dict[str, Any]:
        requested = []
        for raw in devices:
            value = str(raw).strip()
            if not value:
                continue
            device_id = value if value.startswith(f"{worker_id}:") else f"{worker_id}:{value}"
            if device_id not in requested:
                requested.append(device_id)
        if not requested:
            raise ValueError("at least one device is required")
        now = utc_iso()
        with self._lock, self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._expire_device_reservations(conn, now)
            existing = conn.execute(
                """SELECT * FROM cluster_device_reservations
                   WHERE source_id=? AND status='active' ORDER BY device_id""",
                (source_id,),
            ).fetchall()
            existing_ids = [row["device_id"] for row in existing]
            if existing and existing_ids == sorted(requested) and all(
                row["worker_id"] == worker_id and row["owner_id"] == owner_id
                for row in existing
            ):
                reservation_id = existing[0]["reservation_id"]
                conn.execute(
                    """UPDATE cluster_device_reservations
                       SET heartbeat_at=?,expires_at=?
                       WHERE reservation_id=? AND status='active'""",
                    (now, _expires(ttl_seconds), reservation_id),
                )
                if not self._renew_reservation_claims(conn, reservation_id, owner_id, ttl_seconds):
                    raise ValueError("original reservation claim lost; reconcile before starting a new run")
                return self._reservation_payload(conn, reservation_id)
            if existing:
                raise ValueError("automation run already has a different active reservation")

            rows = []
            for device_id in requested:
                device = conn.execute(
                    "SELECT * FROM cluster_worker_devices WHERE id=? AND worker_id=?",
                    (device_id, worker_id),
                ).fetchone()
                if device is None:
                    raise ValueError(f"device not found on worker: {device_id}")
                if device["state"] != "available":
                    raise ValueError(f"device is not available: {device['serial']}")
                if conn.execute(
                    "SELECT 1 FROM device_leases WHERE device_id=? AND status='active'",
                    (device_id,),
                ).fetchone():
                    raise ValueError(f"device is already leased: {device['serial']}")
                rows.append(device)

            reservation_id = f"reservation-{uuid.uuid4().hex}"
            claim_devices = self._claim_devices(
                worker_id, [row["id"] for row in rows]
            )
            claim_source = f"reservation:{reservation_id}"
            acquired, records = self.claims.acquire(
                claim_devices,
                owner_id=owner_id,
                username=username or owner_id,
                source_type="cluster-reservation",
                source_id=claim_source,
                ttl_seconds=ttl_seconds,
            )
            if not acquired:
                owner = records[0].get("username") or records[0].get("owner_id")
                raise ValueError(claim_conflict_message(records[0], owner=owner))
            claim_payload = {
                "claim_source_id": claim_source,
                "lease_tokens": [
                    {
                        "lease_id": item.get("id"),
                        "device_id": item.get("device_key"),
                        "generation": item.get("generation"),
                    }
                    for item in records
                ],
            }
            fences_json = json.dumps([
                [item["device_key"], item["id"], item["generation"]] for item in records
            ])
            try:
                for device in rows:
                    conn.execute(
                        """INSERT INTO cluster_device_reservations
                           (id,reservation_id,device_id,worker_id,serial,owner_id,source_id,
                            status,acquired_at,heartbeat_at,expires_at,released_at,claim_fences_json)
                           VALUES(?,?,?,?,?,?,?,'active',?,?,?,'',?)""",
                        (
                            f"reservation-item-{uuid.uuid4().hex}", reservation_id,
                            device["id"], worker_id, device["serial"], owner_id,
                            source_id, now, now, _expires(ttl_seconds), fences_json,
                        ),
                    )
                    conn.execute(
                        "UPDATE cluster_worker_devices SET state='reserved',updated_at=? WHERE id=?",
                        (now, device["id"]),
                    )
                return self._reservation_payload(conn, reservation_id)
            except Exception:
                release_current_operation_claim(self, claim_payload, status="failed")
                raise

    @staticmethod
    def _reservation_payload(conn: sqlite3.Connection, reservation_id: str) -> dict[str, Any]:
        rows = conn.execute(
            """SELECT * FROM cluster_device_reservations
               WHERE reservation_id=? ORDER BY device_id""",
            (reservation_id,),
        ).fetchall()
        if not rows:
            return {}
        return {
            "id": reservation_id,
            "worker_id": rows[0]["worker_id"],
            "owner_id": rows[0]["owner_id"],
            "source_id": rows[0]["source_id"],
            "status": rows[0]["status"],
            "expires_at": min(row["expires_at"] for row in rows),
            "devices": [
                {"id": row["device_id"], "serial": row["serial"]}
                for row in rows
            ],
        }

    def get_reservation(self, reservation_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            payload = self._reservation_payload(conn, reservation_id)
        return payload or None

    def get_reservation_by_source(self, source_id: str) -> dict[str, Any] | None:
        if not source_id:
            return None
        now = utc_iso()
        with self._lock, self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._expire_device_reservations(conn, now)
            row = conn.execute(
                """SELECT reservation_id FROM cluster_device_reservations
                   WHERE source_id=? AND status='active' ORDER BY acquired_at DESC LIMIT 1""",
                (source_id,),
            ).fetchone()
            payload = self._reservation_payload(conn, row["reservation_id"]) if row else {}
        return payload or None

    def renew_reservation(self, reservation_id: str, ttl_seconds: int = 6 * 60 * 60) -> bool:
        now = utc_iso()
        with self._lock, self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._expire_device_reservations(conn, now)
            rows = conn.execute(
                """SELECT * FROM cluster_device_reservations
                   WHERE reservation_id=? AND status='active'
                   ORDER BY device_id""",
                (reservation_id,),
            ).fetchall()
            if not rows:
                return False
            if not self._renew_reservation_claims(conn, reservation_id, rows[0]["owner_id"], ttl_seconds):
                fences = self._reservation_claim_fences(conn, reservation_id)
                self.claims.isolate_task_anchors(
                    fences, owner_id=rows[0]["owner_id"], source_id=f"reservation:{reservation_id}",
                    reason="Original reservation fencing lost",
                )
                self._invalidate_reservation_metadata(conn, reservation_id, now)
                return False
            conn.execute(
                """UPDATE cluster_device_reservations
                   SET heartbeat_at=?,expires_at=?
                   WHERE reservation_id=? AND status='active'""",
                (now, _expires(ttl_seconds), reservation_id),
            )
            return True

    def release_reservation(
        self, reservation_id: str, status: str = "released", *, expected_source_id: str = "",
    ) -> bool:
        if status not in {"released", "cancelled", "converted", "expired"}:
            raise ValueError("invalid reservation release status")
        now = utc_iso()
        with self._lock, self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """SELECT device_id,source_id,status,owner_id FROM cluster_device_reservations
                   WHERE reservation_id=?""",
                (reservation_id,),
            ).fetchall()
            if not rows:
                return False
            if expected_source_id and any(row["source_id"] != expected_source_id for row in rows):
                raise ValueError("设备预约不属于当前 Run，已保留占用")
            # 'converted' rows have handed ownership to a Job, but the Job's
            # active lease (or an unfinished correlated command) still pins
            # the device, so the same fence as 'active' applies until the Job
            # actually ends.
            if status in {"released", "cancelled"} and any(
                row["status"] in {"active", "converted"} for row in rows
            ):
                for row in rows:
                    if conn.execute("SELECT 1 FROM device_leases WHERE device_id=? AND status='active' LIMIT 1",
                                    (row["device_id"],)).fetchone():
                        raise ValueError("设备仍由集群任务占用，已保留当前任务的租约")
                payload = "CASE WHEN json_valid(payload_json) THEN payload_json ELSE '{}' END"
                active = conn.execute(
                    f"""SELECT 1 FROM cluster_commands WHERE status NOT IN ('completed','failed','cancelled')
                        AND (json_extract({payload},'$.reservation_id')=?
                          OR json_extract({payload},'$.device_reservation_id')=?
                          OR json_extract({payload},'$.claim_source_id')=?) LIMIT 1""",
                    (reservation_id, reservation_id, f"reservation:{reservation_id}"),
                ).fetchone()
                if active:
                    raise ValueError("关联设备命令尚未结束，已保留预约")
            had_active = any(row["status"] == "active" for row in rows)
            claim_status = status if had_active else rows[0]["status"]
            fences = self._reservation_claim_fences(conn, reservation_id)
            conn.execute(
                """UPDATE cluster_device_reservations SET status=?,released_at=?
                   WHERE reservation_id=? AND status='active'""",
                (status, now, reservation_id),
            )
            for row in rows:
                conn.execute(
                    """UPDATE cluster_worker_devices SET state='available',updated_at=?
                       WHERE id=? AND state='reserved'
                         AND NOT EXISTS(SELECT 1 FROM device_leases
                                        WHERE device_id=? AND status='active')
                         AND NOT EXISTS(SELECT 1 FROM cluster_device_reservations
                                        WHERE device_id=? AND status='active')""",
                    (now, row["device_id"], row["device_id"], row["device_id"]),
                )
        if claim_status == "converted":
            return had_active  # Ownership has moved to the Job, never release it here.
        released = bool(fences and self.claims.release_source_if_current(
            f"reservation:{reservation_id}", fences, status=claim_status,
        ))
        # A metadata transition alone is not evidence that all physical locks
        # were released. Legacy rows without original fences require review.
        return had_active and released
