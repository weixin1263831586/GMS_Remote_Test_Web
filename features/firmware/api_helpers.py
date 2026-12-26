"""Small request-independent helpers shared by firmware API routes."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shlex

from fastapi import Request
from fastapi.responses import JSONResponse

from features.devices import (
    broadcast_device_lock_update,
    device_lock_manager,
)
from features.users import get_client_username_from_request
from foundation.devices.locks import LOCK_TTL_SECONDS
from foundation.security import sanitize_device_ids
from foundation.task_runtime.tasks import renew_lease_until_lost, start_background_task
from foundation.web.error_model import ApiError

from . import runtime


logger = logging.getLogger(__name__)


_REMOTE_FILE_FOUND_MARKER = "__GMS_REMOTE_FILE_FOUND__"
_REMOTE_FILE_MISSING_MARKER = "__GMS_REMOTE_FILE_MISSING__"


def adb_proxy_devices(devices: list[str]) -> list[str]:
    try:
        from foundation.adb.proxy import imported_device_for_serial

        return [
            device_id for device_id in devices
            if imported_device_for_serial(device_id) is not None
        ]
    except (ImportError, OSError, RuntimeError, ValueError):
        return []


def remote_file_exists(ssh, path: str) -> bool:
    """Return whether ``path`` is a regular file on the connected host.

    A transport failure is not "missing". Callers must not fall through to a
    Controller-local file of the same path when the probe itself failed.
    """
    command = (
        f"test -f {shlex.quote(path)} && echo {_REMOTE_FILE_FOUND_MARKER} "
        f"|| echo {_REMOTE_FILE_MISSING_MARKER}"
    )
    result = runtime.ssh_manager.execute_command(ssh, command, timeout=5)
    if getattr(result, "timed_out", False):
        raise ApiError.dependency_timeout("探测远端固件文件超时")
    lines = {line.strip() for line in (result.stdout or "").splitlines()}
    if _REMOTE_FILE_FOUND_MARKER in lines:
        return True
    if _REMOTE_FILE_MISSING_MARKER in lines:
        return False
    logger.warning("remote file probe failed code=%s", result.code)
    raise ApiError.upstream_failure("探测远端固件文件失败", service="ssh")


def normalize_firmware_devices(
    values: list[str],
) -> tuple[list[str], list[str]]:
    requested = list(dict.fromkeys(
        str(value or "").strip() for value in values
        if str(value or "").strip()
    ))
    devices = sanitize_device_ids(requested)
    return devices, [value for value in requested if value not in devices]


def resolve_gsi_remote_image(
    ssh, gms_suite_dir: str, image_path: str, label: str,
) -> tuple[str | None, str | None]:
    image_path = str(image_path or "").strip()
    if not image_path:
        return "", None
    if image_path.startswith("/") or image_path.startswith("./"):
        if remote_file_exists(ssh, image_path):
            return image_path, None
        return None, f"{label} not found: {image_path}"
    remote_candidate = f"{gms_suite_dir.rstrip('/')}/{image_path.lstrip('/')}"
    if remote_file_exists(ssh, remote_candidate):
        return remote_candidate, None
    return None, f"{label} not found: {remote_candidate}"


class DeviceClaimKeepalive:
    """Renew a burn's device claims for as long as the burn runs.

    ``DeviceLockManager`` grants the claim for ``LOCK_TTL_SECONDS`` and renews
    nothing by itself: only ``refresh_locks`` extends it. A burn may copy and
    flash well past that window, and a lapsed claim lets the same device be
    reserved (ATS) or burned again while the first operation still runs, so the
    claim is renewed until the burn ends and its loss stops the burn.
    """

    def __init__(
        self, owner_id: str, devices: list[str], *, source_id: str, interval: float = 1200.0,
    ) -> None:
        self.owner_id = str(owner_id or "")
        self.devices = [str(item).strip() for item in devices if str(item).strip()]
        self.source_id = source_id
        keys = {f"{device_lock_manager.local_worker_id}:{device}" for device in self.devices}
        self.anchors = [
            (row["device_key"], row["id"], row["generation"])
            for row in device_lock_manager.registry.list_by_source(source_id)
            if row["owner_id"] == self.owner_id and row["device_key"] in keys
        ]
        self.interval = max(30.0, float(interval))
        self.lost = False
        self._task: asyncio.Task | None = None

    def renew(self) -> bool:
        return (len(self.anchors) == len(set(self.devices))
                and device_lock_manager.registry.renew_recorded_groups(
                    self.anchors, owner_id=self.owner_id, source_id=self.source_id,
                    ttl_seconds=LOCK_TTL_SECONDS,
                ))

    def authorize(self) -> None:
        """Refuse the next physical step once the claim is gone.

        Composed with the burn's own lease check by ``_authorize_step``: an
        operation that no longer owns its devices must not keep writing them,
        and it must not look successful afterwards either.
        """
        if self.lost:
            raise ApiError.conflict(
                "设备占用已失效，烧写已中止：请确认设备当前状态后重新发起"
            )

    async def _run(self) -> None:
        # Pace the fenced renewal through the shared owner helper so the loop is
        # registered scheduling behavior, not a hand-rolled periodic loop.
        await renew_lease_until_lost(
            self.renew,
            interval=self.interval,
            on_error=lambda: logger.warning(
                "Firmware device claim renewal failed", exc_info=True),
            on_lost=self._mark_lost,
        )

    def _mark_lost(self) -> None:
        # Lost ownership is terminal for this burn: the workflow's next
        # authorized step re-reads this flag and aborts before touching the
        # device, and the outcome is released as an unresolved owner.
        self.lost = True
        logger.warning(
            "Firmware burn lost its device claims; aborting: %s",
            ", ".join(self.devices),
        )

    def start(self) -> None:
        if self._task is None and self.devices and self.owner_id:
            self._task = start_background_task(
                self._run(),
                name="firmware-claim-heartbeat",
                logger=logger,
            )

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(BaseException):
                await task


async def lock_burn_devices(request: Request, owner_id: str, devices: list, error_prefix="Devices occupied", *, source_id: str):
    """Lock under the resource owner, never the notification actor/client ID."""
    return await runtime.lock_firmware_devices(
        client_id=owner_id,
        username=get_client_username_from_request(request),
        devices=devices,
        error_prefix=error_prefix,
        source_id=source_id,
    )


async def lock_firmware_devices(
    *,
    client_id: str,
    username: str,
    devices: list[str],
    error_prefix: str = "Devices occupied",
    source_id: str,
):
    locked, records = device_lock_manager.lock_devices(
        devices,
        client_id,
        username,
        source_id=source_id,
        source_type="firmware",
        allow_existing_source=False,
        task_id=source_id.removeprefix("firmware:"),
    )
    if not locked:
        failed_devices = [
            {
                "device_id": item.get("serial") or item.get("device_key"),
                "error": (
                    f"设备已被 {item.get('username') or item.get('owner_id')} "
                    f"的 {item.get('source_type') or 'operation'} 占用"
                ),
            }
            for item in records
        ]
        error_message = f"{error_prefix}:\n" + "\n".join(
            f"- {item['device_id']} ({item['error']})"
            for item in failed_devices
        )
        return [], JSONResponse(
            content={
                "success": False,
                "error": error_message,
                "failed_devices": failed_devices,
            },
            status_code=409,
        )

    await broadcast_device_lock_update(devices)
    return list(dict.fromkeys(devices)), None


async def release_firmware_devices(
    client_id: str,
    devices: list[str],
    *,
    source_id: str,
    anchors: list[tuple[str, str, int]],
) -> None:
    if not devices:
        return
    keys = {f"{device_lock_manager.local_worker_id}:{device}" for device in devices}
    recorded = [token for token in anchors if token[0] in keys]
    if {token[0] for token in recorded} != keys:
        raise RuntimeError("Incomplete recorded firmware release fences")
    if not device_lock_manager.registry.release_source_if_current(source_id, recorded):
        raise RuntimeError("Firmware release fences changed; reconcile device claims")
    await broadcast_device_lock_update(devices)
