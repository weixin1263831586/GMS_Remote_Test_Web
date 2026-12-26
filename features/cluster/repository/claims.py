"""Unified device-claim helpers shared by Cluster repository workflows."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from foundation.observability.timestamps import utc_iso
from foundation.task_runtime.lifecycle import validate_transition
from foundation.web.error_model import ApiError

from ..operation_guards import DeviceClaimConflictError


# Force-release cancels only a command the device-command contract already
# allows to reach cancelled. The SQL predicate uses the same set.
_FORCE_CANCEL_FROM = ("queued", "delivered", "accepted", "running")


def _physical_alias_keys_in(
    device_key: str, inventory: dict[str, dict[str, Any]],
) -> list[str]:
    """Every claim key that routes to the same physical device.

    ``inventory`` maps ``cluster_worker_devices.id`` to its transport and
    decoded properties, so one read can answer for many devices. An ADB-Proxy
    alias row carries adb_proxy_source_worker_id / adb_proxy_source_serial
    pointing at the source worker's local-USB row; claiming through either
    route must contend for the same physical hardware. Returns the requested
    key itself plus every alias key found in the inventory.
    """
    alias_keys = [device_key]
    entry = inventory.get(device_key)
    if entry is None:
        return alias_keys
    transport = str(entry.get("transport") or "")
    properties = entry.get("properties") or {}
    port_worker = device_key.split(":", 1)[0]
    port_properties = properties
    if transport == "adb_proxy":
        source_worker = str(properties.get("adb_proxy_source_worker_id") or "")
        source_serial = str(properties.get("adb_proxy_source_serial") or "")
        if source_worker and source_serial:
            alias_keys.append(f"{source_worker}:{source_serial}")
            port_properties = (inventory.get(f"{source_worker}:{source_serial}") or {}).get(
                "properties"
            ) or {}
            port_worker = source_worker
    else:
        source_worker, _, source_serial = device_key.partition(":")
        for proxy_id, proxy in inventory.items():
            if str(proxy.get("transport") or "") != "adb_proxy":
                continue
            proxy_properties = proxy.get("properties") or {}
            if (
                str(proxy_properties.get("adb_proxy_source_worker_id") or "") == source_worker
                and str(proxy_properties.get("adb_proxy_source_serial") or "") == source_serial
            ):
                alias_keys.append(proxy_id)
    port = str(port_properties.get("usb") or "")
    if port:
        alias_keys.append(f"{port_worker}:@usb:{port}")
    return list(dict.fromkeys(alias_keys))


class ClusterClaimRepositoryMixin:
    def force_release_local_aoa_operation(self, device_key: str, local_worker_id: str) -> tuple[bool, str]:
        """Called only behind the elevated administrator force-release endpoint.

        Same-host AOA validates the shared claim before every USB transfer. Remote
        executors use Worker-local fences, so their active operations cannot be
        released here. Jobs, reservations and borrowed claims retain their guards.
        """
        claim = self.claims.active_claim(device_key)
        if not claim:
            return True, "设备未被占用"
        source = str(claim.get("source_id") or "")
        if (claim.get("worker_id") != local_worker_id
                or claim.get("source_type") != "cluster-device-action"
                or not source.startswith("operation:")):
            return False, "该占用不是本机独立回放，请先结束对应任务或预约"
        command = self.get_command_by_operation(local_worker_id, source.removeprefix("operation:"))
        payload = (command or {}).get("payload") or {}
        tokens = payload.get("lease_tokens") or []
        matching = any(token.get("device_id") == device_key
                       and token.get("lease_id") == claim["id"]
                       and token.get("generation") == claim["generation"] for token in tokens)
        if (not command or command.get("command_type") != "device_action" or command.get("job_id")
                or payload.get("claim_source_id") != source
                or payload.get("release_claim_on_terminal") is not True or not matching):
            return False, "无法确认占用对应的独立操作，请先结束原操作后重试"
        terminal = {"completed", "failed", "cancelled"}
        if command["status"] not in terminal:
            if (command["status"] not in {"queued", "delivered", "accepted", "running"}
                    or command.get("delivered_at") or command.get("acknowledged_at")):
                return False, "该回放由 Worker 执行，请先通过回放停止按钮结束操作"
            if payload.get("action") != "aoa_sequence" or len(payload.get("devices") or []) != 1:
                return False, "设备仍在执行其他操作，请等待该操作结束"
            # Persist cancellation before revoking the shared fence. A running
            # executor observes cancel or fencing loss; late ACKs cannot resurrect
            # this terminal receipt. Revocation may interrupt input: require review.
            now = utc_iso()
            payload.update(aoa_control_action="cancel",
                           aoa_control_revision=int(payload.get("aoa_control_revision") or 0) + 1)
            for status in _FORCE_CANCEL_FROM:
                if not validate_transition("device_command", status, "cancelled"):
                    raise ValueError(f"invalid device command transition: {status} -> cancelled")
            with self._lock, self.connect() as conn:
                changed = conn.execute(
                    f"""UPDATE cluster_commands SET status='cancelled',payload_json=?,result_json=?,
                       error=?,updated_at=?,acknowledged_at=? WHERE id=? AND status IN
                       ({",".join("?" for _ in _FORCE_CANCEL_FROM)})
                       AND delivered_at='' AND acknowledged_at=''""",
                    (json.dumps(payload, separators=(",", ":")),
                     json.dumps({"success": False, "stop_requested": True, "remote_confirmation": "unconfirmed", "reconcile_required": True}),
                     "管理员强制终止 AOA 回放；请核对设备当前页面后再操作", now, now, command["id"],
                     *_FORCE_CANCEL_FROM),
                ).rowcount
                if changed != 1:
                    return False, "原操作状态已变化，请刷新后重试"
                self._stage_command_status_conn(conn, command["id"], "cancelled")
            self.flush_task_status_events()
        # Cancellation/revocation is not exit confirmation. Keep every
        # original alias isolated until an elevated group review succeeds.
        self.claims.isolate_task_anchors(
            [(device_key, claim["id"], claim["generation"])],
            owner_id=claim["owner_id"], source_id=source,
            reason="AOA cancelled or terminal receipt without confirmed remote exit",
        )
        return False, "原回放已停止授权，设备及 USB 端口仍需审核释放；请刷新后核对原操作退出状态"

    def force_release_firmware_operation(self, device_key: str) -> tuple[bool, str]:
        """Cancel or isolate a standalone cluster-firmware claim for review release.

        Standalone ``flash_firmware`` / ``flash_gsi`` commands have no cluster job
        or automation run UI entry. An undelivered ``queued`` command can be
        cancelled and released directly; a delivered/running/terminal command
        cannot prove device exit by itself, so its claim group is isolated into
        ``review_required`` for explicit operator review release.
        """
        claim = self.claims.active_claim(device_key)
        if not claim:
            return True, "设备未被占用"
        source = str(claim.get("source_id") or "")
        if claim.get("source_type") != "cluster-firmware" or not source.startswith("operation:"):
            return False, "该占用不是独立固件烧写，请先结束对应任务或预约"
        op_id = source.removeprefix("operation:") or str(claim.get("task_id") or "")
        with self.connect() as conn:
            row = conn.execute(
                """SELECT * FROM cluster_commands
                   WHERE worker_id=? AND command_type IN ('flash_firmware','flash_gsi')
                     AND json_extract(payload_json, '$.claim_source_id') = ?
                   ORDER BY created_at DESC, rowid DESC LIMIT 1""",
                (str(claim.get("worker_id") or ""), source),
            ).fetchone()
        command = self._decode(row)
        payload = (command or {}).get("payload") or {}
        anchors: list[tuple[str, str, int]] = []
        tokens = payload.get("release_claim_fences", payload.get("lease_tokens")) or []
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
        primary = (device_key, str(claim["id"]), int(claim["generation"]))
        if primary not in anchors:
            anchors.append(primary)

        terminal = {"completed", "failed", "cancelled"}
        if command and command.get("status") == "queued" and not command.get("delivered_at") and not command.get("acknowledged_at"):
            if not validate_transition("device_command", "queued", "cancelled"):
                raise ValueError("invalid device command transition: queued -> cancelled")
            now = utc_iso()
            with self._lock, self.connect() as conn:
                changed = conn.execute(
                    """UPDATE cluster_commands SET status='cancelled',result_json=?,
                       error=?,updated_at=?,acknowledged_at=?
                       WHERE id=? AND status='queued' AND delivered_at='' AND acknowledged_at=''""",
                    (
                        json.dumps({"success": False, "stop_requested": True, "cancelled_before_delivery": True}),
                        "管理员取消未下发的独立固件烧写",
                        now,
                        now,
                        command["id"],
                    ),
                ).rowcount
                if changed != 1:
                    return False, "固件烧写状态已变化，请刷新后重试"
                self._stage_command_status_conn(conn, command["id"], "cancelled")
            self.flush_task_status_events()
            if not self.claims.release_source_if_current(source, anchors, status="cancelled"):
                self.claims.release_lease_if_current(
                    device_key, str(claim["id"]), int(claim["generation"]), source, status="cancelled",
                )
            return True, f"未下发的固件烧写（{op_id}）已取消并释放设备占用"

        if command and command.get("status") not in terminal:
            for status in _FORCE_CANCEL_FROM:
                if not validate_transition("device_command", status, "cancelled"):
                    raise ValueError(f"invalid device command transition: {status} -> cancelled")
            now = utc_iso()
            with self._lock, self.connect() as conn:
                changed = conn.execute(
                    f"""UPDATE cluster_commands SET status='cancelled',result_json=?,
                       error=?,updated_at=?,acknowledged_at=?
                       WHERE id=? AND status IN ({",".join("?" for _ in _FORCE_CANCEL_FROM)})""",
                    (
                        json.dumps({
                            "success": False,
                            "stop_requested": True,
                            "remote_confirmation": "unconfirmed",
                            "reconcile_required": True,
                        }),
                        "管理员强制终止独立固件烧写；请核对设备及烧写进程状态后再审核释放",
                        now,
                        now,
                        command["id"],
                        *_FORCE_CANCEL_FROM,
                    ),
                ).rowcount
                if changed != 1:
                    return False, "固件烧写状态已变化，请刷新后重试"
                self._stage_command_status_conn(conn, command["id"], "cancelled")
            self.flush_task_status_events()
            self.claims.isolate_task_anchors(
                anchors,
                owner_id=claim["owner_id"],
                source_id=source,
                reason="Standalone firmware operation force-cancelled; remote exit unconfirmed",
            )
            return (
                False,
                f"固件烧写（{op_id}）已标记取消，设备及关联端口已转入「待审核释放」；请确认烧写进程已退出后点击「审核释放」",
            )

        self.claims.isolate_task_anchors(
            anchors,
            owner_id=claim["owner_id"],
            source_id=source,
            reason="Standalone firmware operation terminal or missing with leftover claim",
        )
        return (
            False,
            f"固件烧写（{op_id}）已结束但占用未释放，设备已转入「待审核释放」；请确认设备状态后点击「审核释放」",
        )

    def _has_active_job_claim(self, device_id: str) -> bool:
        """Check ``device_claims`` as the single busy-check truth for active job leases."""
        claim = self.claims.held_claim(device_id)
        return bool(
            claim
            and claim.get("status") == "active"
            and (
                claim.get("source_type") == "cluster-job"
                or str(claim.get("source_id") or "").startswith("job:")
            )
        )

    def _has_held_claim(self, device_id: str) -> bool:
        """Check ``device_claims`` as the single busy-check truth (active or isolated)."""
        return self.claims.held_claim(device_id) is not None

    def force_release_stale_reservation(self, device_key: str) -> tuple[bool, str]:
        """Release or isolate a leftover reservation claim whose run is already terminal."""
        claim = self.claims.active_claim(device_key)
        if not claim:
            return True, "设备未被占用"
        source = str(claim.get("source_id") or "")
        if not source.startswith("reservation:") and claim.get("source_type") != "cluster-reservation":
            return False, "该占用不是自动工坊预约，请刷新后重试"
        res_id = source.removeprefix("reservation:") or str(claim.get("task_id") or "")
        if self._has_active_job_claim(device_key):
            return False, "设备仍由集群测试任务占用，请先结束对应任务"
        with self.connect() as conn:
            payload_expr = "CASE WHEN json_valid(payload_json) THEN payload_json ELSE '{}' END"
            active_cmd = conn.execute(
                f"""SELECT 1 FROM cluster_commands
                    WHERE status NOT IN ('completed','failed','cancelled')
                      AND (json_extract({payload_expr},'$.reservation_id')=?
                        OR json_extract({payload_expr},'$.device_reservation_id')=?
                        OR json_extract({payload_expr},'$.claim_source_id')=?)
                    LIMIT 1""",
                (res_id, res_id, source),
            ).fetchone()
            fences = self._reservation_claim_fences(conn, res_id) if res_id else []
        if active_cmd:
            return False, f"预约（{res_id}）关联的设备命令仍在执行，请等待命令结束后再释放"

        anchors = list(fences)
        primary = (device_key, str(claim["id"]), int(claim["generation"]))
        if primary not in anchors:
            anchors.append(primary)

        if str(claim.get("expiry_risk") or "") != "safe_release":
            self.claims.isolate_task_anchors(
                anchors,
                owner_id=claim["owner_id"],
                source_id=source,
                reason="Terminal automation run reservation had device mutation; operator review required",
            )
            return (
                False,
                f"终态任务预约（{res_id}）涉及设备变更，已转入「待审核释放」；请确认设备状态后点击「审核释放」",
            )

        released = False
        if res_id:
            try:
                released = self.release_reservation(res_id, status="cancelled")
            except ValueError as exc:
                return False, str(exc)
        if not released:
            released = self.claims.release_lease_if_current(
                device_key, str(claim["id"]), int(claim["generation"]), source, status="cancelled",
            )
        if not released:
            return False, "设备预约状态已变化，请刷新后重试"
        return True, f"已释放终态任务的残留预约（{res_id}）"

    def resolve_worker_device(
        self, worker_id: str, value: str
    ) -> dict[str, Any] | None:
        """按 inventory 精确解析设备；serial 可能含 ":"，禁止前缀切分猜测。"""
        value = str(value or "").strip()
        if not value:
            return None
        for device in self.list_devices(worker_id):
            if value in {str(device.get("id") or ""), str(device.get("serial") or "")}:
                return device
        return None

    def _physical_alias_keys(self, device_key: str) -> list[str]:
        """Every claim key that routes to the same physical device.

        Returns the requested key itself plus every alias key found in the
        current inventory; see :func:`_physical_alias_keys_in` for the rules.
        """
        return _physical_alias_keys_in(device_key, self._alias_inventory())

    def _alias_inventory(self) -> dict[str, dict[str, Any]]:
        """Decoded inventory rows keyed by claim device key, for alias derivation."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, transport, properties_json FROM cluster_worker_devices"
            ).fetchall()
        inventory: dict[str, dict[str, Any]] = {}
        for row in rows:
            try:
                properties = json.loads(row["properties_json"] or "{}")
            except json.JSONDecodeError:
                properties = {}
            inventory[str(row["id"])] = {
                "transport": str(row["transport"] or ""),
                "properties": properties if isinstance(properties, dict) else {},
            }
        return inventory

    def claim_aliases(
        self, worker_id: str, device_keys: list[str],
    ) -> dict[str, list[dict[str, Any]]]:
        """Claims currently fencing each device, its own key first.

        ``device_keys`` must be canonical claim keys of ``worker_id``
        (``worker:serial``); anything else is not this Worker's device and is
        ignored rather than resolved by serial matching. Each result lists the
        claims of that key and of every physical alias the acquisition would
        also fence, so a read model sees an isolated alias and not just the
        device's own row. One inventory read and one claim read answer the whole
        set.
        """
        prefix = f"{worker_id}:"
        wanted = [
            str(key).strip() for key in device_keys
            if str(key).strip().startswith(prefix)
        ]
        if not wanted:
            return {}
        inventory = self._alias_inventory()
        # Aliases can live on another Worker (an ADB Proxy source device), so the
        # claim read is not scoped to one Worker; the result is filtered to the
        # exact keys of the requested devices.
        claims = {
            str(row.get("device_key") or ""): row
            for row in self.claims.list_active(include_isolated=True)
        }
        historical = self.claims.historical_isolated_claims(wanted)
        result = {}
        for key in wanted:
            records = [claims[alias] for alias in _physical_alias_keys_in(key, inventory)
                       if alias in claims]
            seen = {row["id"] for row in records}
            records.extend(row for row in historical.get(key, []) if row["id"] not in seen)
            result[key] = records
        return result

    def _claim_devices(
        self, worker_id: str, devices: list[str]
    ) -> list[dict[str, Any]]:
        claimed = []
        values = dict.fromkeys(
            str(item).strip() for item in devices if str(item).strip()
        )
        # One inventory read per acquisition batch: alias derivation must not
        # rescan the device table for every requested device.
        inventory = self._alias_inventory()
        for value in values:
            device_key = (
                value if value.startswith(f"{worker_id}:")
                else f"{worker_id}:{value}"
            )
            # Claim the requested alias AND its physical sibling
            # keys in the same atomic acquire, so an operation claim on
            # the source device conflicts with a job on the proxy alias
            # (and vice versa) instead of letting both run at once.
            for key in _physical_alias_keys_in(device_key, inventory):
                key_worker, _, key_serial = key.partition(":")
                claimed.append({
                    "device_key": key,
                    "worker_id": key_worker,
                    "serial": key_serial,
                })
        return claimed

    def alias_claim_targets(
        self, worker_id: str, device_id: str
    ) -> list[dict[str, Any]]:
        """Read-only public view of :meth:`_claim_devices` for one device.

        Exposed for flows that must know the physical-port/alias key set
        before acquiring claims (firmware AOA recovery extends the burn's
        claim to the bound port); callers reach this public method instead
        of the private helper.
        """
        return self._claim_devices(worker_id, [device_id])

    def protect_borrowed_claims(self, worker_id: str, records: list[dict[str, Any]]) -> None:
        """Arm exit confirmation for the borrowed leases and their physical aliases."""
        claims = {}
        for record in records:
            device_key = record["device_key"]
            claims[device_key] = record
            for target in self.alias_claim_targets(worker_id, device_key):
                key = target["device_key"]
                if key == device_key:
                    continue
                alias = self.claims.active_claim(key)
                if not alias or (alias["source_id"], alias["owner_id"]) != (record["source_id"], record["owner_id"]):
                    raise ApiError.conflict("设备预约已失去同一物理设备的别名租约")
                claims[key] = alias
        if claims and not self.claims.require_exit_confirmation(list(claims.values())):
            raise ApiError.conflict("设备预约租约已变化，无法授权修改操作")

    def acquire_device_operation_claim(
        self,
        worker_id: str,
        devices: list[str],
        *,
        owner_id: str,
        source_type: str,
        source_id: str,
        ttl_seconds: int = 3600,
        username: str = "",
    ) -> list[dict[str, Any]]:
        acquired, records = self.claims.acquire(
            self._claim_devices(worker_id, devices),
            owner_id=owner_id,
            username=username or owner_id,
            source_type=source_type,
            source_id=source_id,
            ttl_seconds=ttl_seconds,
        )
        if not acquired:
            # The conflict snapshot is the transaction-consistent record set
            # (physical alias rows included). Report only its claim state; the
            # holder's account id stays inside this transaction. An isolated
            # conflict outranks an active one, matching the management listing.
            conflicts = [row for row in records if isinstance(row, dict)]
            conflict = next(
                (row for row in conflicts if row.get("status") == "review_required"),
                conflicts[0] if conflicts else {},
            )
            raise DeviceClaimConflictError(
                status=str(conflict.get("status") or "active"),
                source_type=str(conflict.get("source_type") or ""),
            )
        return records

    @staticmethod
    def _parse_claim_anchors(raw: Any) -> list[dict[str, Any]]:
        if not raw:
            return []
        try:
            items = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError):
            return []
        if not isinstance(items, list):
            return []
        anchors: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            device_id = str(item.get("device_id") or "").strip()
            claim_id = str(item.get("id") or "").strip()
            if not device_id or not claim_id:
                continue
            anchors.append({
                "id": claim_id,
                "device_id": device_id,
                "worker_id": str(item.get("worker_id") or ""),
                "serial": str(item.get("serial") or ""),
                "generation": int(item.get("generation") or 0),
            })
        return anchors

    def _job_claim_anchors(
        self,
        conn: sqlite3.Connection,
        *,
        job_id: str = "",
        attempt_id: str = "",
    ) -> list[dict[str, Any]]:
        if attempt_id:
            row = conn.execute(
                "SELECT claim_anchors_json FROM cluster_job_attempts WHERE id=?",
                (attempt_id,),
            ).fetchone()
            return self._parse_claim_anchors(row["claim_anchors_json"]) if row else []
        if job_id:
            row = conn.execute(
                """SELECT a.claim_anchors_json FROM cluster_job_attempts a
                   JOIN cluster_jobs j ON j.current_attempt_id=a.id
                   WHERE j.id=?""",
                (job_id,),
            ).fetchone()
            if row:
                return self._parse_claim_anchors(row["claim_anchors_json"])
            fallback = conn.execute(
                """SELECT claim_anchors_json FROM cluster_job_attempts
                   WHERE job_id=? ORDER BY attempt_number DESC LIMIT 1""",
                (job_id,),
            ).fetchone()
            return self._parse_claim_anchors(fallback["claim_anchors_json"]) if fallback else []
        return []

    def renew_job_device_claim(
        self,
        job_id: str,
        owner_id: str,
        device_ids: list[str],
    ) -> bool:
        expected = {str(item) for item in device_ids if str(item)}
        if not expected:
            return False
        source_id = f"job:{job_id}"
        # The persisted job attempt anchors are the execution fence. Inventory can
        # temporarily lose the USB device or proxy during re-enumeration;
        # never reconstruct ownership from whatever happens to be attached.
        with self.connect() as conn:
            job = conn.execute(
                "SELECT owner_id, current_attempt_id FROM cluster_jobs WHERE id=?",
                (job_id,),
            ).fetchone()
            if not job or str(job["owner_id"] or "") != owner_id:
                return False
            rows = self._job_claim_anchors(conn, attempt_id=str(job["current_attempt_id"] or ""))
        if {row["device_id"] for row in rows} != expected:
            return False
        anchors = [(row["device_id"], row["id"], row["generation"]) for row in rows]
        return self.claims.renew_recorded_groups(
            anchors, owner_id=owner_id, source_id=source_id,
            ttl_seconds=self.claim_lease_ttl_seconds, unique_task_source=True,
        )

    @staticmethod
    def claim_fencing_tokens(
        records: list[dict[str, Any]], attempt_id: str,
        *, device_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Keep physical-alias claims global; fence only requested execution targets."""
        return [
            {
                "lease_id": record["id"],
                "device_id": record["device_key"],
                "generation": record["generation"],
                "attempt_id": attempt_id,
            }
            for record in records
            if device_ids is None or record["device_key"] in device_ids
        ]
