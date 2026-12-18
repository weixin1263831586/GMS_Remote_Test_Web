"""Unified device-claim helpers shared by Cluster repository workflows."""

from __future__ import annotations

import json
from typing import Any

from foundation.error_model import ApiError
from foundation.task_lifecycle import validate_transition
from foundation.timestamps import utc_iso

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
        with self.connect() as conn:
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
                    previous = conn.execute(
                        """SELECT COALESCE(MAX(generation),0)+1
                           FROM device_leases WHERE device_id=?""",
                        (key,),
                    ).fetchone()[0]
                    key_worker, _, key_serial = key.partition(":")
                    claimed.append({
                        "device_key": key,
                        "worker_id": key_worker,
                        "serial": key_serial,
                        "generation_floor": int(previous or 1),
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
        # The persisted job lease is the execution anchor. Inventory can
        # temporarily lose the USB device or proxy during re-enumeration;
        # never reconstruct ownership from whatever happens to be attached.
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT device_id,id,generation FROM device_leases
                   WHERE job_id=? AND owner_id=? AND status IN ('active','orphaned')""",
                (job_id, owner_id),
            ).fetchall()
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
