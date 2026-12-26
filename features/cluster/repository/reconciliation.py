"""Fail-closed crash reconciliation between cluster state and physical claims.

A database terminal state is not proof that remote device work has exited.
Reconcile only original persisted leases; never acquire a replacement on behalf
of an interrupted task.
"""

from __future__ import annotations

import json

from foundation.observability.timestamps import try_parse_utc, utc_iso, utc_now


class ClusterReconciliationRepositoryMixin:
    def reconcile_claims(self) -> dict[str, int]:
        stats = {
            "reservation_claims_reacquired": 0,  # Retained for observability compatibility.
            "reservation_claims_released": 0,
            "job_claims_released": 0,
            "job_claims_reacquired": 0,
            "unfenceable_jobs_failed": 0,
            "unfenceable_reservations_expired": 0,
            "job_claims_isolated": 0,
            "firmware_claims_isolated": 0,
        }
        now = utc_iso()
        with self._lock, self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._expire_device_reservations(conn, now)
            reservation_rows = conn.execute(
                """SELECT DISTINCT reservation_id,owner_id,status
                   FROM cluster_device_reservations""",
            ).fetchall()
            for row in reservation_rows:
                reservation_id = row["reservation_id"]
                source = f"reservation:{reservation_id}"
                fences = self._reservation_claim_fences(conn, reservation_id)
                if row["status"] == "active":
                    # Do not extend TTL merely because Controller restarted.
                    # Check the immutable fences against held claims in one
                    # read/write transaction, renewing only to the stored TTL.
                    deadline = conn.execute(
                        "SELECT MIN(expires_at) FROM cluster_device_reservations WHERE reservation_id=?",
                        (reservation_id,),
                    ).fetchone()[0]
                    parsed = try_parse_utc(deadline)
                    ttl = int((parsed - utc_now()).total_seconds()) if parsed else 0
                    if ttl >= 30 and self._renew_reservation_claims(conn, reservation_id, row["owner_id"], ttl):
                        continue
                    self.claims.isolate_task_anchors(
                        fences, owner_id=row["owner_id"], source_id=source,
                        reason="Controller restart: original reservation fencing lost",
                    )
                    self._invalidate_reservation_metadata(conn, reservation_id, now)
                    stats["unfenceable_reservations_expired"] += 1
                elif row["status"] != "converted" and fences:
                    # Even a previously released reservation might have
                    # borrowed irreversible operations. Apply expiry policy,
                    # not an unconditional terminal release.
                    if self.claims.release_source_if_current(source, fences, status="expired"):
                        stats["reservation_claims_released"] += 1

            jobs = conn.execute(
                """SELECT id,owner_id,status FROM cluster_jobs
                   WHERE status IN ('assigned','dispatching','running','stopping','completed','failed','cancelled')"""
            ).fetchall()
            for job in jobs:
                source = f"job:{job['id']}"
                terminal = job["status"] in {"completed", "failed", "cancelled"}
                anchor_rows = self._job_claim_anchors(conn, job_id=job["id"])
                anchors = [(row["device_id"], row["id"], row["generation"]) for row in anchor_rows]
                if not terminal and self.claims.renew_recorded_groups(
                    anchors, owner_id=job["owner_id"], source_id=source,
                    ttl_seconds=self.claim_lease_ttl_seconds, unique_task_source=True,
                ):
                    continue
                stats["job_claims_isolated"] += self.claims.isolate_task_anchors(
                    anchors, owner_id=job["owner_id"], source_id=source,
                    reason="Controller restart: original fencing or remote exit unconfirmed",
                )
                if terminal:
                    continue
                conn.execute(
                    """UPDATE cluster_jobs SET status='failed',error=?,finished_at=?,updated_at=?
                       WHERE id=? AND status IN ('assigned','dispatching','running','stopping')""",
                    ("device fencing lost during crash reconciliation", now, now, job["id"]),
                )
                conn.execute(
                    """UPDATE cluster_job_attempts SET status='failed',error=?,finished_at=?
                       WHERE job_id=? AND status IN ('assigned','dispatching','running','stopping')""",
                    ("device fencing lost during crash reconciliation", now, job["id"]),
                )
                stats["unfenceable_jobs_failed"] += 1

            firmware_cmds = conn.execute(
                """SELECT payload_json FROM cluster_commands
                   WHERE command_type IN ('flash_firmware','flash_gsi')
                     AND job_id=''
                     AND status IN ('completed','failed','cancelled')
                     AND json_extract(payload_json, '$.release_claim_on_terminal') = 1"""
            ).fetchall()
            for row in firmware_cmds:
                try:
                    payload = json.loads(row["payload_json"] or "{}")
                except (TypeError, ValueError):
                    continue
                source = str(payload.get("claim_source_id") or "")
                owner_id = str(payload.get("owner_id") or "")
                if not source.startswith("operation:") or not owner_id:
                    continue
                tokens = payload.get("release_claim_fences", payload.get("lease_tokens")) or []
                anchors = []
                for token in tokens:
                    if (
                        isinstance(token, dict)
                        and token.get("device_id")
                        and token.get("lease_id")
                        and type(token.get("generation")) is int
                    ):
                        anchors.append((
                            str(token["device_id"]),
                            str(token["lease_id"]),
                            int(token["generation"]),
                        ))
                if not anchors:
                    continue
                if any(
                    (active := self.claims.active_claim(dev_key)) is not None
                    and active.get("id") == lease_id
                    and int(active.get("generation") or 0) == gen
                    for dev_key, lease_id, gen in anchors
                ):
                    stats["firmware_claims_isolated"] += self.claims.isolate_task_anchors(
                        anchors,
                        owner_id=owner_id,
                        source_id=source,
                        reason="Controller restart: terminal standalone firmware command left active claim",
                    )
        return stats


__all__ = ["ClusterReconciliationRepositoryMixin"]
