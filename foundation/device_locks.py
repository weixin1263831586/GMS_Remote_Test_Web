"""Shared device lock facade backed by the global device claim registry.

Cross-cutting infrastructure for devices, cluster, system and workflows.
Owner display names come from platform identity, which foundation cannot
import; the resolver is injected via :func:`configure_display_name_resolver`.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from foundation.cluster_port import DEFAULT_LOCAL_WORKER_ID
from foundation.config import settings
from foundation.device_claims import DeviceClaimRegistry


LOCK_TTL_SECONDS = 3600

DisplayNameResolver = Callable[[str, str | None], str]
_display_name_resolver: DisplayNameResolver | None = None


def configure_display_name_resolver(resolver: DisplayNameResolver | None) -> None:
    """Register (or clear) the owner display-name resolver."""
    global _display_name_resolver
    _display_name_resolver = resolver


def _default_display_username(client_id: str, username: str | None) -> str:
    cleaned = str(username or "").strip()
    if cleaned and cleaned not in {"unknown", client_id}:
        return cleaned
    return cleaned or client_id


class DeviceLockManager:
    """Compatibility facade for local-device callers.

    Claims are keyed by ``local_worker_id + serial`` so local UI/test/firmware
    calls conflict atomically with Controller leases for the local Worker.
    """

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        local_worker_id: str = DEFAULT_LOCAL_WORKER_ID,
    ):
        self.db_path = Path(db_path) if db_path is not None else None
        self.local_worker_id = local_worker_id
        self.registry = DeviceClaimRegistry(self.db_path)

    def configure_local_worker(self, worker_id: str) -> None:
        self.local_worker_id = (
            str(worker_id or DEFAULT_LOCAL_WORKER_ID).strip()
            or DEFAULT_LOCAL_WORKER_ID
        )

    def _device(self, serial: str) -> dict[str, str]:
        serial = str(serial or "").strip()
        return {
            "device_key": f"{self.local_worker_id}:{serial}",
            "worker_id": self.local_worker_id,
            "serial": serial,
        }

    def _display_username(self, client_id: str, username: str | None) -> str:
        cleaned = str(username or "").strip()
        if _display_name_resolver is not None:
            with contextlib.suppress(Exception):
                return _display_name_resolver(client_id, cleaned)
        return _default_display_username(client_id, username)

    @staticmethod
    def _source_id(client_id: str, source_id: str | None) -> str:
        return str(source_id or f"local:{client_id}").strip()

    def lock_device(
        self,
        device_id: str,
        client_id: str,
        username: str = "unknown",
        *,
        source_id: str | None = None,
        source_type: str = "local",
        ttl_seconds: int = LOCK_TTL_SECONDS,
    ) -> tuple[bool, str | None]:
        source = self._source_id(client_id, source_id)
        success, records = self.registry.acquire(
            [self._device(device_id)],
            owner_id=client_id,
            username=username,
            source_type=source_type,
            source_id=source,
            ttl_seconds=ttl_seconds,
        )
        if success:
            return True, f"设备 {device_id} 锁定成功"
        if not records:
            return False, f"设备 {device_id} 锁定失败"
        conflict = records[0]
        owner = self._display_username(conflict["owner_id"], conflict["username"])
        return False, f"设备 {device_id} 已被 {owner} 锁定"

    def lock_devices(
        self,
        device_ids: list[str],
        client_id: str,
        username: str = "unknown",
        *,
        source_id: str,
        source_type: str,
        ttl_seconds: int = LOCK_TTL_SECONDS,
        allow_existing_source: bool = True,
        task_id: str = "",
    ) -> tuple[bool, list[dict[str, Any]]]:
        return self.registry.acquire(
            [self._device(device_id) for device_id in device_ids],
            owner_id=client_id,
            username=username,
            source_type=source_type,
            source_id=source_id,
            ttl_seconds=ttl_seconds,
            allow_existing_source=allow_existing_source,
            task_id=task_id,
        )

    def unlock_device(
        self,
        device_id: str,
        client_id: str,
        *,
        source_id: str | None = None,
    ) -> tuple[bool, str | None]:
        device = self._device(device_id)
        claim = self.registry.held_claim(device["device_key"])
        if not claim:
            return True, f"设备 {device_id} 未锁定"
        if claim.get("status") == "review_required":
            return False, f"设备 {device_id} 已隔离待审核，确认远端状态后再审核释放"
        if claim["owner_id"] != client_id:
            return False, f"设备 {device_id} 被其他用户锁定，无法解锁"
        source = self._source_id(client_id, source_id)
        # Never let a generic unlock revoke a firmware, cluster job or
        # reservation lease held by the same owner. The caller must identify
        # the operation's exact source.
        if claim["source_id"] != source:
            return False, f"设备 {device_id} 属于另一个运行中的操作"
        lease_id = str(claim.get("id") or "")
        generation = claim.get("generation")
        if not lease_id or generation is None or generation == "":
            return False, f"设备 {device_id} 占用已变化，请刷新后重试"
        # Release the lease that was just read. A later holder of this source
        # keeps its claim.
        if not self.registry.release_lease_if_current(
            device["device_key"], lease_id, int(generation), source, status="released",
        ):
            return False, f"设备 {device_id} 占用已变化，请刷新后重试"
        return True, f"设备 {device_id} 解锁成功"

    def force_unlock_device(self, device_id: str) -> tuple[bool, str | None]:
        device_key = self._device(device_id)["device_key"]
        active = self.registry.held_claim(device_key)
        if active is None:
            return True, f"设备 {device_id} 未锁定"
        if active.get("status") == "review_required":
            return False, f"设备 {device_id} 已隔离待审核，确认远端状态后再审核释放"
        if active.get("source_type") in {"local-bootloader-lock", "local-bootloader-unlock"}:
            return False, f"设备 {device_id} 正在执行 Bootloader 操作，请等待退出确认"
        if active.get("source_type") == "local-factory_reset":
            return False, f"设备 {device_id} 正在执行恢复出厂，请等待退出确认"
        if (
            str(active.get("source_type") or "").startswith("cluster-")
            or str(active.get("source_id") or "").startswith(("job:", "reservation:"))
        ):
            return (
                False,
                f"设备 {device_id} 正由集群任务或预约占用，请先取消对应任务或预约",
            )
        claim = self.registry.force_release(device_key, expected_claim=active)
        if not claim:
            return False, f"设备 {device_id} 占用已变化，请刷新后重试"
        return True, f"设备 {device_id} 已强制释放"

    def review_release_device(
        self,
        device_id: str,
        *,
        reviewer_id: str,
        acknowledge_unconfirmed: bool,
    ) -> tuple[bool, str | None]:
        """Release one expired physical lock after the reviewer confirms the device."""
        if not acknowledge_unconfirmed:
            return False, f"设备 {device_id} 的远端工作未确认，释放前需要明确审核确认"
        device_key = self._device(device_id)["device_key"]
        claim = self.registry.held_claim(device_key)
        if claim is None:
            return True, f"设备 {device_id} 未锁定"
        if claim.get("status") != "review_required":
            return False, f"设备 {device_id} 仍由执行中的操作占用，请先停止该操作"
        released = self.registry.review_release(
            device_key, expected_claim=claim, reviewer_id=reviewer_id,
        )
        if released is None:
            return False, f"设备 {device_id} 占用已变化，请刷新后重试"
        return True, f"设备 {device_id} 已审核释放"

    def get_lock_status(self, device_id: str) -> dict[str, Any] | None:
        claim = self.registry.held_claim(self._device(device_id)["device_key"])
        if not claim:
            return None
        username = self._display_username(claim["owner_id"], claim["username"])
        return {
            "device_id": device_id,
            "locked": True,
            "locked_by": username,
            "client_id": claim["owner_id"],
            "username": username,
            "locked_at": claim["acquired_at"],
            "source_id": claim["source_id"],
            "source_type": claim["source_type"],
            "lease_id": claim["id"],
            "generation": claim["generation"],
            "status": claim["status"],
        }

    def get_all_locks(self) -> dict[str, dict[str, Any]]:
        records = self.registry.list_active(
            worker_id=self.local_worker_id, include_isolated=True,
        )
        return {
            row["serial"]: {
                "device_id": row["serial"],
                "client_id": row["owner_id"],
                "username": self._display_username(row["owner_id"], row["username"]),
                "timestamp": row["acquired_at"],
                "source_id": row["source_id"],
                "source_type": row["source_type"],
                "lease_id": row["id"],
                "generation": row["generation"],
                "status": row["status"],
            }
            for row in records
        }

    def refresh_locks(
        self,
        client_id: str,
        device_ids: list[str],
        *,
        source_id: str | None = None,
    ) -> int:
        source = self._source_id(client_id, source_id)
        owned = {
            row["serial"]
            for row in self.registry.list_active(
                worker_id=self.local_worker_id,
                owner_id=client_id,
            )
            if row["source_id"] == source
        }
        requested = {str(item).strip() for item in device_ids if str(item).strip()}
        renewable = requested & owned
        if not renewable:
            return 0
        return self.registry.renew(
            source,
            LOCK_TTL_SECONDS,
            device_keys=[self._device(item)["device_key"] for item in renewable],
        )

    def unlock_all(self, client_id: str, *, source_id: str | None = None) -> int:
        records = self.registry.list_active(
            worker_id=self.local_worker_id,
            owner_id=client_id,
        )
        if source_id:
            records = [row for row in records if row["source_id"] == source_id]
        else:
            # Generic unlock-all is for manual local locks only. Running
            # jobs, reservations and firmware operations own their release.
            records = [row for row in records if row["source_type"] == "local"]
        released = 0
        for row in records:
            device_key = str(row.get("device_key") or "")
            lease_id = str(row.get("id") or "")
            generation = row.get("generation")
            source = str(row.get("source_id") or "")
            if (
                not device_key or not lease_id or not source
                or generation is None or generation == ""
            ):
                continue
            # Release the lease that was just listed. A later holder of this
            # source, and another worker's row, stay.
            if self.registry.release_lease_if_current(
                device_key, lease_id, int(generation), source, status="released",
            ):
                released += 1
        return released


device_lock_manager = DeviceLockManager(
    settings.data_root / "device_claims.sqlite3",
)
