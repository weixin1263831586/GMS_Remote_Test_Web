from __future__ import annotations

import json
import shutil
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Any, TypedDict

from typing_extensions import Unpack

from foundation.config.runtime_contracts import resolve_test_task_identity
from foundation.devices.claims import DeviceClaimRegistry
from foundation.observability.timestamps import utc_iso as utc_now
from foundation.ports.cluster import ACTIVE_JOB_STATUSES
from foundation.storage.database import sqlite_transaction
from foundation.storage.sqlite_store import SqliteStore
from foundation.task_runtime.lifecycle import idempotency_key, validate_transition
from foundation.task_runtime.mirror import (
    bound_task_registry,
    ensure_task_outbox,
    flush_task_outbox,
    quarantined_outbox_head,
    reconcile_task_outbox_conflict,
    register_task_outbox_path,
    stage_task_mirror,
    summarize_task_outbox,
)

from ..admission import worker_admission_state
from ..config import normalize_max_jobs
from ..jobs.requests import ClusterJobRequestRepositoryMixin
from ..operation_guards import claim_conflict_message, release_current_operation_claim
from . import schema
from .claims import ClusterClaimRepositoryMixin
from .commands import ClusterCommandRepositoryMixin
from .inventory import ClusterInventoryRepositoryMixin
from .observability import ClusterObservabilityRepositoryMixin
from .reconciliation import ClusterReconciliationRepositoryMixin
from .reservations import ClusterReservationRepositoryMixin


register_task_outbox_path("cluster/cluster.sqlite3")


class TransferUpdate(TypedDict, total=False):
    status: str
    filename: str
    relative_path: str
    size_bytes: int
    sha256: str
    error: str
    completed_at: str
    owner_id: str
    metadata_json: str


class ClusterRepository(
    ClusterJobRequestRepositoryMixin,
    ClusterReconciliationRepositoryMixin,
    ClusterObservabilityRepositoryMixin,
    ClusterClaimRepositoryMixin,
    ClusterCommandRepositoryMixin,
    ClusterInventoryRepositoryMixin,
    ClusterReservationRepositoryMixin,
    SqliteStore,
):
    _REQUIRED_TABLES = schema.REQUIRED_TABLES
    _BEGIN_IMMEDIATE_SCHEMA = False

    def __init__(
        self,
        db_path: str | Path,
        claim_db_path: str | Path | None = None,
        claim_lease_ttl_seconds: int = 90,
    ) -> None:
        resolved_path = Path(db_path)
        if claim_db_path is None:
            base = resolved_path.parent
            claim_db_path = (base.parent if base.name == "cluster" else base) / "device_claims.sqlite3"
        self.claims = DeviceClaimRegistry(claim_db_path)
        self.claim_lease_ttl_seconds = max(30, int(claim_lease_ttl_seconds))
        self._lock = threading.RLock()
        super().__init__(resolved_path)
        # Crash split-brain reconciliation (ADR 0011):
        # idempotent repair of ghost claims / unfenced jobs at startup.
        self.reconcile_claims()

    def connect(self) -> sqlite3.Connection:
        return self._connect()

    def _apply_schema(self, conn: sqlite3.Connection) -> None:
        schema.apply_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        schema.create_indexes(conn)
        ensure_task_outbox(conn)

    def flush_task_status_events(self) -> int:
        """Deliver committed job events via the shared durable projection journal."""
        delivered = flush_task_outbox(self.db_path)
        for item in summarize_task_outbox(self.db_path).get("conflicts") or []:
            if item.get("kind") != "cluster_job":
                continue
            self.repair_outbox_conflict(
                seq=int(item["seq"]),
                expected_reason=str(item.get("conflict_reason") or ""),
            )
        return delivered

    def repair_outbox_conflict(self, *, seq: int, expected_reason: str) -> bool:
        """Redeliver one quarantined cluster job receipt after verifying the row.

        The receipt itself is not edited. A reason that does not match the
        quarantine is refused. The projection is delivered only while the job
        row still records the quarantined status under the same owner and
        acting principal that creation recorded.
        """
        reason = str(expected_reason or "").strip()
        if not reason:
            return False
        row = quarantined_outbox_head(self.db_path, seq=seq, expected_reason=reason)
        if row is None or row["kind"] != "cluster_job":
            return False
        with self._transaction() as conn:
            job = conn.execute(
                "SELECT status, owner_id, actor_id FROM cluster_jobs WHERE id=?",
                (str(row["task_id"]),),
            ).fetchone()
        if (
            job is None
            or str(job["status"]) != str(row["status"])
            or str(job["owner_id"] or "") != str(row["owner_id"] or "")
            or str(job["actor_id"] or "") != str(row["actor_id"] or "")
        ):
            return False
        registry = bound_task_registry()
        if registry is None:
            return False
        durable_id = idempotency_key("cluster_job", row["task_id"], owner_id=row["owner_id"])
        record = registry.get(durable_id, owner_id=row["owner_id"])
        if record is None or record.actor_id != row["actor_id"]:
            return False
        target = str(row["status"])
        if record.status != target and not validate_transition("cluster_job", record.status, target):
            return False
        return reconcile_task_outbox_conflict(self.db_path, seq=int(seq), expected_reason=reason)

    @staticmethod
    def _decode(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        result = dict(row)
        for column in (
            "capabilities_json", "properties_json", "payload_json", "result_json",
            "metadata_json",
        ):
            if column in result:
                key = column.removesuffix("_json")
                try:
                    result[key] = json.loads(result.pop(column) or "{}")
                except json.JSONDecodeError:
                    result[key] = {}
        payload = result.get("payload")
        if isinstance(payload, dict) and payload.get("action") == "wifi" and "wifi_password_ciphertext" in payload:
            from foundation.security.secrets import decrypt_secret

            payload["password"] = decrypt_secret(payload.pop("wifi_password_ciphertext"))
        return result

    def delete_job(self, job_id: str) -> bool:
        with self._lock, self._transaction() as conn:
            row = conn.execute("SELECT status FROM cluster_jobs WHERE id=?", (job_id,)).fetchone()
            if not row or row["status"] not in {"completed", "failed", "cancelled"}:
                return False
            # 先收集该 job 的命令 ID 再删命令表，否则子查询恒为空，
            # cluster_command_events 会永久留下孤儿事件。
            command_ids = [
                row["id"]
                for row in conn.execute(
                    "SELECT id FROM cluster_commands WHERE job_id=?", (job_id,)
                ).fetchall()
            ]
            upload_ids = [row["id"] for row in conn.execute(
                "SELECT id FROM cluster_artifact_uploads WHERE job_id=?", (job_id,),
            ).fetchall()]
            for table in ("cluster_job_events", "cluster_job_artifacts", "cluster_artifact_uploads",
                          "cluster_commands", "cluster_job_attempts", "cluster_timeline_events"):
                conn.execute(f"DELETE FROM {table} WHERE job_id=?", (job_id,))
            for command_id in command_ids:
                conn.execute(
                    "DELETE FROM cluster_command_events WHERE command_id=?",
                    (command_id,),
                )
            conn.execute("DELETE FROM cluster_jobs WHERE id=?", (job_id,))
            conn.commit()
            for root_name, name in [("artifacts", job_id), *[("artifact-uploads", item) for item in upload_ids]]:
                if not name or name in {".", ".."} or Path(name).name != name:
                    continue
                target = self.db_path.parent / root_name / name
                if target.is_symlink():
                    target.unlink(missing_ok=True)
                else:
                    shutil.rmtree(target, ignore_errors=True)
            return True

    def create_job_with_leases(self, data: dict[str, Any]) -> dict[str, Any]:
        job_id = f"job-{uuid.uuid4().hex}"
        worker_id = data["worker_id"]
        worker = self.get_worker(worker_id)
        if worker is None:
            raise ValueError("worker not found")
        if worker.get("status") not in {"online", "busy"}:
            raise ValueError("worker is not online")
        devices = self._claim_devices(worker_id, data.get("devices", []))
        if not (owner_id := str(data.get("owner_id") or "").strip()):
            raise ValueError("authenticated owner_id is required")
        # The acting principal is recorded at creation, never inferred later
        # from the owner or from the Worker that happens to run the job.
        if not str(data.get("actor_id") or "").strip():
            raise ValueError("authenticated actor_id is required")
        owner_username = str(data.get("owner_username") or "").strip()
        reservation_id = str(data.get("device_reservation_id") or "")
        job_source = f"job:{job_id}"
        reservation_source = f"reservation:{reservation_id}"
        device_keys = [item["device_key"] for item in devices]
        transferred = False
        transfer_restore: tuple[str, str, int, list[tuple[str, str, int]]] | None = None
        upgraded_device_ids: list[str] = []
        claim_records: list[dict[str, Any]] = []
        if reservation_id:
            reservation = self.get_reservation(reservation_id)
            if not reservation or reservation.get("status") != "active":
                raise ValueError("device reservation is missing or expired")
            if reservation.get("worker_id") != worker_id:
                raise ValueError("device reservation belongs to another Worker")
            if reservation.get("owner_id") != owner_id:
                raise ValueError("device reservation belongs to another owner")
            automation_run_id = str(data.get("automation_run_id") or "")
            if automation_run_id and reservation.get("source_id") != automation_run_id:
                raise ValueError("device reservation belongs to another automation run")
            # 预约一致性只比较用户请求的设备集合（requested identity）。
            # device_keys 是 _claim_devices 展开后的物理 fencing 集合，
            # ADB Proxy 请求会被展开成 {proxy, source_worker:serial}，
            # 拿它与 reservation.requested（只含 proxy id）严格比较会把
            # 合法的 proxy 预约永远判成不匹配（requested vs fencing
            # 两个集合不可混用）；物理 fencing 由下方 claims.transfer
            # 按展开集合继续保证。
            requested_keys = {
                value if value.startswith(f"{worker_id}:") else f"{worker_id}:{value}"
                for value in (str(item).strip() for item in data.get("devices", []))
                if value
            }
            reservation_devices = {
                item["id"] for item in reservation.get("devices") or []
            }
            if requested_keys != reservation_devices:
                raise ValueError("test devices do not match the active reservation")
            with self._transaction() as conn:
                anchors = self._reservation_claim_fences(conn, reservation_id)
            claim_records = self.claims.list_by_source(reservation_source)
            if (not anchors or set(anchors) != {
                (row["device_key"], row["id"], row["generation"]) for row in claim_records
            } or not set(device_keys) <= {item[0] for item in anchors}):
                raise ValueError("original reservation claims changed; cannot acquire replacement leases")
            device_keys = [item[0] for item in anchors]
            transferred = self.claims.transfer(
                reservation_source,
                job_source,
                source_type="cluster-job",
                ttl_seconds=self.claim_lease_ttl_seconds,
                owner_id=owner_id,
                device_keys=device_keys,
                expected_leases=anchors,
            ) > 0
            if not transferred:
                raise ValueError("original reservation claims changed; cannot acquire replacement leases")
            transfer_restore = (reservation_source, "cluster-reservation", 6 * 60 * 60, anchors)
            claim_records = [{**row, "source_id": job_source, "source_type": "cluster-job"}
                             for row in claim_records]
        if not transferred:
            # If the caller already holds every target device exclusively via
            # their own safe manual lock, atomically upgrade it into the job
            # claim instead of 409-ing against themselves.
            manual_claims = [self.claims.held_claim(key) for key in device_keys]
            if (
                manual_claims
                and all(
                    c is not None
                    and c.get("status") == "active"
                    and c.get("owner_id") == owner_id
                    and str(c.get("source_type") or "") in {"local", "manual"}
                    for c in manual_claims
                )
            ):
                manual_sources = {str(c.get("source_id") or "") for c in manual_claims if c}
                if len(manual_sources) == 1:
                    manual_source = next(iter(manual_sources))
                    manual_source_type = str(manual_claims[0].get("source_type") or "local")
                    expected_manual = [
                        (str(c["device_key"]), str(c["id"]), int(c["generation"]))
                        for c in manual_claims if c
                    ]
                    if self.claims.transfer(
                        manual_source,
                        job_source,
                        source_type="cluster-job",
                        ttl_seconds=self.claim_lease_ttl_seconds,
                        owner_id=owner_id,
                        device_keys=device_keys,
                        expected_leases=expected_manual,
                    ) > 0:
                        transferred = True
                        transfer_restore = (manual_source, manual_source_type, 1800, expected_manual)
                        upgraded_device_ids = list(device_keys)
                        claim_records = [
                            {**c, "source_id": job_source, "source_type": "cluster-job"}
                            for c in manual_claims if c
                        ]
        if not transferred:
            acquired, claim_records = self.claims.acquire(
                devices,
                owner_id=owner_id,
                username=owner_username or owner_id,
                source_type="cluster-job",
                source_id=job_source,
                ttl_seconds=self.claim_lease_ttl_seconds,
            )
            if not acquired:
                owner = claim_records[0].get("username") or claim_records[0].get("owner_id")
                raise ValueError(claim_conflict_message(claim_records[0], owner=owner))
        try:
            return self._create_job_with_leases_metadata(
                {
                    **data,
                    "_job_id": job_id,
                    "_claim_records": claim_records,
                    "_upgraded_device_ids": upgraded_device_ids,
                }
            )
        except Exception:
            # The metadata commit may have succeeded before a read/response failed.
            # Never restore or release device ownership of a durable Job.
            if self.get_job(job_id):
                raise
            release_claim = not transferred
            if transferred and transfer_restore is not None:
                restore_source, restore_type, restore_ttl, restore_anchors = transfer_restore
                restored = self.claims.transfer(
                    job_source,
                    restore_source,
                    source_type=restore_type,
                    ttl_seconds=restore_ttl,
                    owner_id=owner_id,
                    device_keys=device_keys,
                    expected_leases=restore_anchors,
                )
                if restored <= 0:
                    self.claims.isolate_task_anchors(
                        restore_anchors, owner_id=owner_id, source_id=job_source,
                        reason="Claim transfer rollback not confirmed",
                    )
            if release_claim:
                release_current_operation_claim(
                    self,
                    {
                        "claim_source_id": job_source,
                        "lease_tokens": [
                            {
                                "lease_id": item.get("id"),
                                "device_id": item.get("device_key"),
                                "generation": item.get("generation"),
                            }
                            for item in claim_records
                            if isinstance(item, dict)
                        ],
                    },
                    status="failed",
                )
            raise

    @staticmethod
    def _physical_alias_device_ids(
        conn: Any,
        source_worker_id: str,
        source_serial: str,
        exclude_device_id: str = "",
    ) -> list[str]:
        """All inventory ids that route to the same physical device.

        A device exposed through ADB Proxy carries
        adb_proxy_source_worker_id/adb_proxy_source_serial in its
        properties (worker/device_actions.py:251).  Every inventory
        row with the same proxy metadata — plus the source worker's own
        local-USB row — is the same physical hardware.
        """
        rows = conn.execute(
            """SELECT id, worker_id, transport, properties_json
               FROM cluster_worker_devices
               WHERE transport='adb_proxy'"""
        ).fetchall()
        alias_ids: list[str] = []
        for row in rows:
            if row["id"] == exclude_device_id:
                continue
            try:
                properties = json.loads(row["properties_json"] or "{}")
            except json.JSONDecodeError:
                continue
            if (
                str(properties.get("adb_proxy_source_worker_id") or "") == source_worker_id
                and str(properties.get("adb_proxy_source_serial") or "") == source_serial
            ):
                alias_ids.append(row["id"])
        source_row = conn.execute(
            "SELECT id FROM cluster_worker_devices WHERE worker_id=? AND serial=?",
            (source_worker_id, source_serial),
        ).fetchone()
        if source_row and source_row["id"] != exclude_device_id:
            alias_ids.append(source_row["id"])
        return alias_ids

    def _physical_alias_lease_conflict(
        self,
        conn: Any,
        worker_id: str,
        device_id: str,
        device_row: Any,
        *,
        expected_source_id: str = "",
    ) -> str:
        """Return the conflicting alias device_id if the same physical
        device is already actively leased through another route."""
        properties = device_row["properties_json"] if not isinstance(
            device_row, dict
        ) else json.dumps(device_row.get("properties") or {})
        try:
            device_properties = json.loads(properties or "{}")
        except json.JSONDecodeError:
            device_properties = {}
        transport = str(device_row["transport"] if not isinstance(
            device_row, dict
        ) else device_row.get("transport") or "")
        candidates: list[str] = []
        if transport == "adb_proxy":
            source_worker_id = str(
                device_properties.get("adb_proxy_source_worker_id") or ""
            )
            source_serial = str(
                device_properties.get("adb_proxy_source_serial") or ""
            )
            if source_worker_id and source_serial:
                candidates = self._physical_alias_device_ids(
                    conn, source_worker_id, source_serial,
                    exclude_device_id=device_id,
                )
        else:
            # Claiming the physical device on its source worker: check
            # active leases on every proxied alias pointing at it.
            proxy_rows = conn.execute(
                """SELECT id, properties_json FROM cluster_worker_devices
                   WHERE transport='adb_proxy' AND id != ?""",
                (device_id,),
            ).fetchall()
            for row in proxy_rows:
                try:
                    properties = json.loads(row["properties_json"] or "{}")
                except json.JSONDecodeError:
                    continue
                if (
                    str(properties.get("adb_proxy_source_worker_id") or "") == worker_id
                    and str(properties.get("adb_proxy_source_serial") or "")
                    == str(device_row["serial"] if not isinstance(
                        device_row, dict) else device_row.get("serial") or "")
                ):
                    candidates.append(row["id"])
        for alias_id in candidates:
            claim = self.claims.held_claim(alias_id)
            if claim:
                if (
                    expected_source_id
                    and claim.get("status") == "active"
                    and str(claim.get("source_id") or "") == expected_source_id
                ):
                    continue
                return f"{alias_id} ({claim.get('source_id') or 'claim'}, owner {claim.get('owner_id') or ''})"
        return ""

    def _create_job_with_leases_metadata(self, data: dict[str, Any]) -> dict[str, Any]:
        now = utc_now()
        job_id = data["_job_id"]
        attempt_id = f"attempt-{uuid.uuid4().hex}"
        lease_ids = []
        worker_id = data["worker_id"]
        requested_devices = data.get("devices", [])
        reservation_id = str(data.get("device_reservation_id") or "")
        trace_id = str(
            data.get("trace_id")
            or data.get("automation_run_id")
            or f"trace-{uuid.uuid4().hex}"
        )
        actor_id = str(data.get("actor_id") or "").strip()
        request_data = {
            **{key: value for key, value in data.items() if not key.startswith("_") and key != "actor_id"},
            "trace_id": trace_id,
        }
        claim_records = {
            item["device_key"]: item for item in data.get("_claim_records") or []
        }
        with self._lock, self._write_transaction() as conn:
            self._expire_device_reservations(conn, now)
            worker = conn.execute("SELECT * FROM cluster_workers WHERE id=?", (worker_id,)).fetchone()
            if worker is None:
                raise ValueError("worker not found")
            # Claim-time re-check consumes the same admission source as the
            # UI directory and the scheduler (features/cluster/admission.py);
            # sqlite3.Row supports mapping access but has no .get, hence dict().
            required_memory_gb = float(data.get("required_memory_gb", 0) or 0)
            admission = worker_admission_state(
                dict(worker), required_memory_gb=required_memory_gb
            )
            if admission["blocked"]:
                reasons = ", ".join(admission["reasons"])
                raise ValueError(f"worker is not admissible ({reasons})")
            active_rows = conn.execute("""SELECT request_json FROM cluster_jobs
                WHERE assigned_worker_id=? AND status IN ('assigned','dispatching','running','stopping')""",
                (worker_id,)).fetchall()
            if len(active_rows) >= normalize_max_jobs(worker["max_jobs"]):
                raise ValueError("worker already has the maximum number of active jobs")
            existing_exclusive = any(
                bool(json.loads(row["request_json"] or "{}").get("exclusive_host"))
                for row in active_rows
            )
            if existing_exclusive or (data.get("exclusive_host") and
                                      (active_rows or int(worker["running_jobs"]) > 0)):
                raise ValueError("a full-suite test requires exclusive use of the worker")
            reserved_ids: set[str] = set()
            if reservation_id:
                reservation_rows = conn.execute(
                    """SELECT * FROM cluster_device_reservations
                       WHERE reservation_id=? AND status='active'""",
                    (reservation_id,),
                ).fetchall()
                if not reservation_rows:
                    raise ValueError("device reservation is missing or expired")
                if any(row["worker_id"] != worker_id for row in reservation_rows):
                    raise ValueError("device reservation belongs to another Worker")
                source_id = str(data.get("automation_run_id") or "")
                if source_id and any(row["source_id"] != source_id for row in reservation_rows):
                    raise ValueError("device reservation belongs to another automation run")
                owner_id = str(data.get("owner_id") or "")
                if owner_id and any(row["owner_id"] != owner_id for row in reservation_rows):
                    raise ValueError("device reservation belongs to another owner")
                reserved_ids = {row["device_id"] for row in reservation_rows}
                normalized_requested = {
                    str(value) if str(value).startswith(f"{worker_id}:") else f"{worker_id}:{value}"
                    for value in requested_devices
                }
                if normalized_requested != reserved_ids:
                    raise ValueError("test devices do not match the active reservation")
            conn.execute("""INSERT INTO cluster_jobs
                (id,owner_id,actor_id,source_type,requested_worker_id,assigned_worker_id,
                 suite_key,suite_path,request_json,status,priority,current_attempt_id,
                 trace_id,state_version,last_transition_at,created_at,queued_at,
                 started_at,finished_at,updated_at,error)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?,?,'','',?,'')""",
                (job_id, data["owner_id"], actor_id, data.get("source_type", "manual"),
                 worker_id, worker_id, data.get("suite_key", ""), data.get("suite_path", ""),
                 json.dumps(request_data, separators=(",", ":")), "assigned",
                 data.get("priority", 100), attempt_id, trace_id, now, now, now, now))
            if data.get("_idempotency_key"):
                # The receipt and job commit together, including after a crash.
                conn.execute(
                    "INSERT INTO cluster_job_requests(owner_id,request_key,request_hash,job_id) VALUES(?,?,?,?)",
                    (data["owner_id"], data["_idempotency_key"], data["_request_hash"], job_id),
                )
            dispatch_token = uuid.uuid4().hex
            conn.execute("""INSERT INTO cluster_job_attempts
                (id,job_id,attempt_number,worker_id,worker_job_id,dispatch_token,
                 status,result_json,started_at,heartbeat_at,finished_at,error)
                VALUES(?,?,1,?,'',?,'assigned','{}','','','','')""",
                (attempt_id, job_id, worker_id, dispatch_token))
            upgraded_ids = set(data.get("_upgraded_device_ids") or [])
            claim_anchors: list[dict[str, Any]] = []
            for raw_id in requested_devices:
                device_id = raw_id if raw_id.startswith(f"{worker_id}:") else f"{worker_id}:{raw_id}"
                device = conn.execute(
                    "SELECT * FROM cluster_worker_devices WHERE id=? AND worker_id=?",
                    (device_id, worker_id),
                ).fetchone()
                if device is None:
                    raise ValueError(f"device not found on worker: {raw_id}")
                if (
                    device["state"] != "available"
                    and device_id not in reserved_ids
                    and device_id not in upgraded_ids
                ):
                    raise ValueError(f"device is not available: {raw_id}")
                alias_conflict = self._physical_alias_lease_conflict(
                    conn, worker_id, device_id, device,
                    expected_source_id=f"job:{job_id}",
                )
                if alias_conflict:
                    raise ValueError(
                        "device is already claimed through another transport "
                        f"alias: {alias_conflict}"
                    )
                claim = claim_records.get(device_id) or {}
                lease_id = str(claim.get("id") or f"lease-{uuid.uuid4().hex}")
                lease_ids.append(lease_id)
                generation = int(claim.get("generation") or 1)
                claim_anchors.append({
                    "id": lease_id,
                    "device_id": device_id,
                    "worker_id": worker_id,
                    "serial": str(device["serial"] or ""),
                    "generation": generation,
                })
                conn.execute("UPDATE cluster_worker_devices SET state='allocated',updated_at=? WHERE id=?", (now, device_id))
            conn.execute(
                "UPDATE cluster_job_attempts SET claim_anchors_json=? WHERE id=?",
                (json.dumps(claim_anchors, separators=(",", ":")), attempt_id),
            )
            if reservation_id:
                conn.execute(
                    """UPDATE cluster_device_reservations SET status='converted',released_at=?
                       WHERE reservation_id=? AND status='active'""",
                    (now, reservation_id),
                )
            self._append_timeline_conn(
                conn,
                job_id=job_id,
                attempt_id=attempt_id,
                trace_id=trace_id,
                worker_id=worker_id,
                event_type="job.created",
                source="controller",
                from_state="",
                to_state="assigned",
                message="Cluster Job created and device leases acquired",
                payload={
                    "device_ids": [
                        raw if str(raw).startswith(f"{worker_id}:") else f"{worker_id}:{raw}"
                        for raw in requested_devices
                    ],
                    "automation_run_id": data.get("automation_run_id", ""),
                },
            )
            stage_task_mirror(conn, "cluster_job", job_id, owner_id=data["owner_id"],
                              actor_id=actor_id, status="assigned")
        job = self.get_job(job_id) or {}
        job["lease_ids"] = lease_ids
        return job

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._transaction() as conn:
            row = conn.execute("SELECT * FROM cluster_jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                return None
            result = dict(row)
            result["request"] = json.loads(result.pop("request_json") or "{}")
            request_data = result["request"]
            if str(request_data.get("automation_run_id") or "").startswith("agent-op:"):
                run_id, key = resolve_test_task_identity(
                    request_data["automation_run_id"], request_data.get("idempotency_key", ""),
                )
                request_data.update(automation_run_id=run_id, idempotency_key=key)
            attempt = conn.execute("SELECT * FROM cluster_job_attempts WHERE id=?", (result["current_attempt_id"],)).fetchone()
            result["attempt"] = dict(attempt) if attempt else None
            anchors = []
            if result["attempt"]:
                result["attempt"]["result"] = json.loads(result["attempt"].pop("result_json") or "{}")
                anchors = self._parse_claim_anchors(result["attempt"].pop("claim_anchors_json", "[]"))
            source_claims = self.claims.list_source_claims(f"job:{job_id}")
            claims_by_id = {str(item.get("id") or ""): item for item in source_claims}
            job_status = str(result.get("status") or "")

            def _lease_status(claim_row: dict[str, Any] | None) -> str:
                claim_status = str((claim_row or {}).get("status") or "")
                if job_status == "worker_lost" and claim_status == "active":
                    return "orphaned"
                if claim_status == "active":
                    return "active"
                if job_status == "failed" and claim_status in {"expired", "review_required"}:
                    return "revoked"
                return "released"

            if anchors:
                result["leases"] = [
                    {
                        "id": anchor["id"],
                        "device_id": anchor["device_id"],
                        "worker_id": anchor["worker_id"] or str((claims_by_id.get(anchor["id"]) or {}).get("worker_id") or ""),
                        "serial": anchor["serial"] or str((claims_by_id.get(anchor["id"]) or {}).get("serial") or ""),
                        "job_id": job_id,
                        "attempt_id": str(result.get("current_attempt_id") or ""),
                        "owner_id": str((claims_by_id.get(anchor["id"]) or {}).get("owner_id") or result.get("owner_id") or ""),
                        "status": _lease_status(claims_by_id.get(anchor["id"])),
                        "generation": int((claims_by_id.get(anchor["id"]) or {}).get("generation") or anchor["generation"]),
                        "acquired_at": str((claims_by_id.get(anchor["id"]) or {}).get("acquired_at") or result.get("created_at") or ""),
                        "heartbeat_at": str((claims_by_id.get(anchor["id"]) or {}).get("heartbeat_at") or ""),
                        "expires_at": str((claims_by_id.get(anchor["id"]) or {}).get("expires_at") or ""),
                        "released_at": str((claims_by_id.get(anchor["id"]) or {}).get("released_at") or ""),
                    }
                    for anchor in anchors
                ]
            else:
                result["leases"] = [
                    {
                        "id": str(item.get("id") or ""),
                        "device_id": str(item.get("device_key") or ""),
                        "worker_id": str(item.get("worker_id") or ""),
                        "serial": str(item.get("serial") or ""),
                        "job_id": job_id,
                        "attempt_id": str(result.get("current_attempt_id") or ""),
                        "owner_id": str(item.get("owner_id") or result.get("owner_id") or ""),
                        "status": _lease_status(item),
                        "generation": int(item.get("generation") or 0),
                        "acquired_at": str(item.get("acquired_at") or ""),
                        "heartbeat_at": str(item.get("heartbeat_at") or ""),
                        "expires_at": str(item.get("expires_at") or ""),
                        "released_at": str(item.get("released_at") or ""),
                    }
                    for item in source_claims
                ]
            return result

    def get_job_by_automation_run(self, automation_run_id: str) -> dict[str, Any] | None:
        if not automation_run_id or automation_run_id.startswith("agent-op:"):
            return None
        with self._transaction() as conn:
            row = conn.execute(
                """SELECT id FROM cluster_jobs
                   WHERE json_extract(request_json, '$.automation_run_id')=?
                   ORDER BY created_at DESC LIMIT 1""",
                (automation_run_id,),
            ).fetchone()
        return self.get_job(row["id"]) if row else None

    def get_job_by_request_key(self, request_key: str) -> dict[str, Any] | None:
        """Fallback for historical Jobs whose atomic receipt is missing.

        Do not rewrite stored requests or receipts during a read. Preserve
        the original key across upgrades while exposing ATS provenance separately.
        """
        if not request_key:
            return None
        with self._transaction() as conn:
            row = conn.execute(
                """SELECT id FROM cluster_jobs
                   WHERE json_extract(request_json, '$.idempotency_key')=?
                      OR (COALESCE(json_extract(request_json, '$.idempotency_key'), '')=''
                          AND json_extract(request_json, '$.automation_run_id')=?)
                   ORDER BY created_at DESC LIMIT 1""",
                (request_key, request_key),
            ).fetchone()
        return self.get_job(row["id"]) if row else None

    def list_jobs(
        self,
        limit: int = 100,
        owner_id: str = "",
        include_active: bool = False,
    ) -> list[dict[str, Any]]:
        with self._transaction() as conn:
            if owner_id and include_active:
                rows = conn.execute(
                    """SELECT id FROM cluster_jobs
                       WHERE owner_id=? OR status NOT IN ('completed','failed','cancelled')
                       ORDER BY created_at DESC LIMIT ?""",
                    (owner_id, limit),
                ).fetchall()
            elif owner_id:
                rows = conn.execute(
                    "SELECT id FROM cluster_jobs WHERE owner_id=? ORDER BY created_at DESC LIMIT ?",
                    (owner_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id FROM cluster_jobs ORDER BY created_at DESC LIMIT ?", (limit,)
                ).fetchall()
        return [job for row in rows if (job := self.get_job(row["id"]))]

    def list_active_jobs_for_owner(self, owner_id: str) -> list[dict[str, Any]]:
        if not owner_id:
            return []
        statuses = tuple(sorted(ACTIVE_JOB_STATUSES))
        placeholders = ",".join("?" for _ in statuses)
        with sqlite_transaction(self.connect()) as conn:
            rows = conn.execute(
                f"""SELECT id FROM cluster_jobs WHERE owner_id=?
                    AND status IN ({placeholders}) ORDER BY created_at DESC""",
                (owner_id, *statuses),
            ).fetchall()
        return [
            job for row in rows
            if (job := self.get_job(row["id"])) and job["status"] in ACTIVE_JOB_STATUSES
        ]

    def add_events(
        self, job_id: str, attempt_id: str, events: list[dict[str, Any]], *,
        expected_generation: int | None = None, worker_id: str = "",
    ) -> int:
        """Append job logs. A presented generation must still own this attempt."""
        inserted = 0
        with self._lock, self._write_transaction() as conn:
            if expected_generation is not None:
                if not worker_id or not self._connection_generation_matches(
                    conn, worker_id, expected_generation,
                ):
                    return 0
                job = conn.execute(
                    """SELECT current_attempt_id, assigned_worker_id
                       FROM cluster_jobs WHERE id=?""",
                    (job_id,),
                ).fetchone()
                if (
                    job is None
                    or str(job["current_attempt_id"] or "") != str(attempt_id)
                    or str(job["assigned_worker_id"] or "") != worker_id
                ):
                    return 0
            for event in events:
                cursor = conn.execute("""INSERT OR IGNORE INTO cluster_job_events
                    (job_id,attempt_id,sequence,event_type,source,level,message,payload_json,created_at)
                    VALUES(?,?,?,?,?,?,?,?,?)""", (job_id, attempt_id, event["sequence"],
                    event.get("event_type", "log"), event.get("source", "worker"),
                    event.get("level", "info"), event.get("message", ""),
                    json.dumps(event.get("payload", {}), separators=(",", ":")), utc_now()))
                inserted += cursor.rowcount
        return inserted

    def list_events(self, job_id: str, after: int = -1, limit: int = 500) -> list[dict[str, Any]]:
        with self._transaction() as conn:
            rows = conn.execute("""SELECT * FROM cluster_job_events
                WHERE job_id=? AND sequence>? ORDER BY sequence LIMIT ?""", (job_id, after, limit)).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item.pop("payload_json") or "{}")
            result.append(item)
        return result

    def test_log_snapshot(
        self, job_id: str, *, offset: int = 0, limit: int = 1000, tail: bool = False,
    ) -> tuple[int, list[dict[str, Any]]]:
        """Return a consistent count and bounded page of displayable job messages."""
        with sqlite_transaction(self.connect()) as conn:
            conn.execute("BEGIN")
            count = conn.execute(
                "SELECT COUNT(*) FROM cluster_job_events WHERE job_id=? AND TRIM(message) != ''",
                (job_id,),
            ).fetchone()[0]
            if not limit:
                return count, []
            if tail:
                offset = max(0, count - limit)
            rows = conn.execute(
                """SELECT created_at, message, source, level FROM cluster_job_events
                   WHERE job_id=? AND TRIM(message) != '' ORDER BY id LIMIT ? OFFSET ?""",
                (job_id, limit, min(offset, count)),
            ).fetchall()
        return count, [dict(row) for row in rows]

    def slice_job_logs(
        self,
        job_id: str,
        *,
        offset: int = 0,
        limit: int = 120,
        query: str = "",
        tail: bool = False,
    ) -> dict[str, Any]:
        """Return a bounded paginated or keyword-filtered slice of Cluster job log events."""
        safe_limit = max(1, min(int(limit), 200))
        safe_offset = max(0, int(offset))
        needle = str(query or "").strip()
        with sqlite_transaction(self.connect()) as conn:
            conn.execute("BEGIN")
            total_lines = conn.execute(
                "SELECT COUNT(*) FROM cluster_job_events WHERE job_id=? AND TRIM(message) != ''",
                (job_id,),
            ).fetchone()[0]
            if needle:
                like_pattern = f"%{needle.lower()}%"
                matched_lines = conn.execute(
                    """SELECT COUNT(*) FROM cluster_job_events
                       WHERE job_id=? AND TRIM(message) != '' AND LOWER(message) LIKE ?""",
                    (job_id, like_pattern),
                ).fetchone()[0]
                effective_offset = max(0, matched_lines - safe_limit) if tail else min(safe_offset, matched_lines)
                rows = conn.execute(
                    """SELECT id, created_at, source, level, message FROM cluster_job_events
                       WHERE job_id=? AND TRIM(message) != '' AND LOWER(message) LIKE ?
                       ORDER BY id LIMIT ? OFFSET ?""",
                    (job_id, like_pattern, safe_limit, effective_offset),
                ).fetchall()
            else:
                matched_lines = total_lines
                effective_offset = max(0, matched_lines - safe_limit) if tail else min(safe_offset, matched_lines)
                rows = conn.execute(
                    """SELECT id, created_at, source, level, message FROM cluster_job_events
                       WHERE job_id=? AND TRIM(message) != ''
                       ORDER BY id LIMIT ? OFFSET ?""",
                    (job_id, safe_limit, effective_offset),
                ).fetchall()
        entries = [dict(row) for row in rows]
        has_more = (effective_offset > 0) if tail else ((effective_offset + len(entries)) < matched_lines)
        return {
            "job_id": job_id,
            "query": needle,
            "tail": bool(tail),
            "offset": effective_offset,
            "limit": safe_limit,
            "total_lines": total_lines,
            "matched_lines": matched_lines,
            "returned_lines": len(entries),
            "has_more": has_more,
            "next_offset": (effective_offset + len(entries)) if (not tail and has_more) else None,
            "entries": entries,
        }

    def record_artifact(
        self, data: dict[str, Any], *, expected_generation: int | None = None,
    ) -> dict[str, Any] | None:
        """Store an artifact. A presented generation must still own this attempt."""
        artifact_id = f"artifact-{uuid.uuid4().hex}"
        with self._lock, self._write_transaction() as conn:
            if expected_generation is not None:
                worker_id = str(data.get("worker_id") or "")
                if not worker_id or not self._connection_generation_matches(
                    conn, worker_id, expected_generation,
                ):
                    return None
                job = conn.execute(
                    """SELECT current_attempt_id, assigned_worker_id
                       FROM cluster_jobs WHERE id=?""",
                    (data["job_id"],),
                ).fetchone()
                if (
                    job is None
                    or str(job["current_attempt_id"] or "") != str(data["attempt_id"])
                    or str(job["assigned_worker_id"] or "") != worker_id
                ):
                    return None
            conn.execute("""INSERT INTO cluster_job_artifacts
                (id,job_id,attempt_id,worker_id,filename,relative_path,artifact_type,
                 size_bytes,sha256,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(attempt_id,filename) DO UPDATE SET
                    relative_path=excluded.relative_path,artifact_type=excluded.artifact_type,
                    size_bytes=excluded.size_bytes,sha256=excluded.sha256,
                    created_at=excluded.created_at""", (artifact_id, data["job_id"],
                    data["attempt_id"], data["worker_id"], data["filename"],
                    data["relative_path"], data.get("artifact_type", "file"),
                    data["size_bytes"], data["sha256"], utc_now()))
            row = conn.execute(
                "SELECT * FROM cluster_job_artifacts WHERE attempt_id=? AND filename=?",
                (data["attempt_id"], data["filename"]),
            ).fetchone()
        return dict(row) if row else None

    def recent_job_progress(self, job_id: str, attempt_id: str) -> list[dict[str, Any]]:
        with self._transaction() as conn:
            rows = conn.execute('''SELECT sequence,payload_json,created_at FROM cluster_job_events
                WHERE job_id=? AND attempt_id=? AND event_type='module_progress'
                ORDER BY sequence DESC LIMIT 1000''', (job_id, attempt_id)).fetchall()
        return [{**dict(row), 'payload': json.loads(row['payload_json'])} for row in reversed(rows)]

    def job_last_output_at(self, job_id: str, attempt_id: str) -> str:
        with self._transaction() as conn:
            row = conn.execute('''SELECT created_at FROM cluster_job_events
                WHERE job_id=? AND attempt_id=? AND source IN ('stdout','stderr')
                ORDER BY sequence DESC LIMIT 1''', (job_id, attempt_id)).fetchone()
        return str(row['created_at']) if row else ''

    def list_artifacts(self, job_id: str) -> list[dict[str, Any]]:
        with self._transaction() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM cluster_job_artifacts WHERE job_id=? ORDER BY created_at,filename",
                (job_id,),
            ).fetchall()]

    def create_transfer(
        self,
        worker_id: str,
        transfer_type: str = "suite_export",
        owner_id: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        transfer_id = f"transfer-{uuid.uuid4().hex}"
        now = utc_now()
        with self._transaction() as conn:
            conn.execute(
                """INSERT INTO cluster_transfers
                (id,worker_id,transfer_type,owner_id,metadata_json,status,filename,
                 relative_path,size_bytes,sha256,error,created_at,updated_at,completed_at)
                VALUES(?,?,?,?,?,'created','','',0,'','',?,?, '')""",
                (
                    transfer_id, worker_id, transfer_type, owner_id,
                    json.dumps(metadata or {}, separators=(",", ":")), now, now,
                ),
            )
        return self.get_transfer(transfer_id) or {}

    def get_transfer(self, transfer_id: str) -> dict[str, Any] | None:
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT * FROM cluster_transfers WHERE id=?", (transfer_id,)
            ).fetchone()
        if not row:
            return None
        result = dict(row)
        try:
            result["metadata"] = json.loads(result.pop("metadata_json") or "{}")
        except json.JSONDecodeError:
            result["metadata"] = {}
        return result

    def update_transfer(
        self,
        transfer_id: str,
        *,
        expected_generation: int | None = None,
        worker_id: str = "",
        **values: Unpack[TransferUpdate],
    ) -> dict[str, Any] | None:
        allowed = {
            "status",
            "filename",
            "relative_path",
            "size_bytes",
            "sha256",
            "error",
            "completed_at",
            "owner_id",
            "metadata_json",
        }
        fields = [(key, value) for key, value in values.items() if key in allowed]
        if fields:
            assignments = ",".join(f"{key}=?" for key, _ in fields)
            parameters = [value for _, value in fields] + [utc_now(), transfer_id]
            if expected_generation is None:
                with self._transaction() as conn:
                    conn.execute(
                        f"UPDATE cluster_transfers SET {assignments},updated_at=? WHERE id=?",
                        parameters,
                    )
            else:
                with self._lock, self._write_transaction() as conn:
                    owner = conn.execute(
                        "SELECT worker_id FROM cluster_transfers WHERE id=?",
                        (transfer_id,),
                    ).fetchone()
                    if (
                        owner is not None
                        and str(owner["worker_id"] or "") == worker_id
                        and self._connection_generation_matches(
                            conn, worker_id, expected_generation,
                        )
                    ):
                        conn.execute(
                            f"UPDATE cluster_transfers SET {assignments},updated_at=? WHERE id=?",
                            parameters,
                        )
        return self.get_transfer(transfer_id)

    def fail_pending_transfer(self, transfer_id: str, error: str) -> None:
        """Record a failed export while the Worker transfer is still incomplete."""
        with self._transaction() as conn:
            conn.execute(
                """UPDATE cluster_transfers SET status='failed',error=?,updated_at=?
                   WHERE id=? AND status IN ('created','uploading')""",
                (error, utc_now(), transfer_id),
            )
