"""Unified SSH firmware transport with websocket progress reporting."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import tempfile
import threading
import time

from foundation.observability.log_setup import call_in_context
from foundation.ssh_runtime.connection import open_bulk_sftp_channel, stream_sftp_range
from foundation.task_runtime.tasks import start_daemon_thread
from foundation.transfer import upload_via_ssh
from foundation.web.error_model import ApiError

from . import runtime


logger = logging.getLogger(__name__)

_DEFAULT_TRANSFER_TIMEOUT_SECONDS = 3600.0


def transfer_timeout_seconds() -> float:
    """Configured SCP transfer deadline (monotonic-clock, >= 1s)."""
    try:
        return max(float(runtime.firmware_transfer_timeout or 0), 1.0)
    except (TypeError, ValueError):
        return _DEFAULT_TRANSFER_TIMEOUT_SECONDS


def _abort_transport(ssh) -> None:
    """Close the SSH transport so a blocked SCP worker thread aborts.

    paramiko offers no cooperative cancel; closing the transport makes the
    blocked read/write raise inside the worker thread.
    """
    with contextlib.suppress(Exception):
        ssh.get_transport().close()


async def scp_put_with_deadline(ssh, local_path: str, remote_path: str) -> None:
    """Upload one file over the unified SSH transport bounded by the transfer timeout.

    On timeout the SSH transport is closed to abort the blocked worker
    thread and the caller sees ``ApiError.dependency_timeout`` (504); a
    transport-level failure maps to ``upstream_failure`` (502) instead of
    the generic 500.
    """
    timeout_seconds = transfer_timeout_seconds()
    cancel_event = threading.Event()
    loop = asyncio.get_running_loop()
    try:
        local_size = await asyncio.to_thread(os.path.getsize, local_path)
    except OSError:
        local_size = None
    try:
        await asyncio.wait_for(
            loop.run_in_executor(
                None,
                call_in_context(
                    upload_via_ssh,
                    ssh,
                    local_path,
                    remote_path,
                    size=local_size,
                    timeout=timeout_seconds,
                    cancel_event=cancel_event,
                ),
            ),
            timeout=timeout_seconds,
        )
    except asyncio.TimeoutError as exc:
        cancel_event.set()
        _abort_transport(ssh)
        raise ApiError.dependency_timeout(
            f'SSH transfer timed out after {int(timeout_seconds)}s: {local_path}'
        ) from exc
    except asyncio.CancelledError:
        cancel_event.set()
        _abort_transport(ssh)
        raise
    except Exception as exc:
        logger.error('SSH transfer failed: %s', exc)
        raise ApiError.upstream_failure(
            f'SSH transfer failed while uploading {local_path}', service='ssh'
        ) from exc


async def upload_firmware_to_test_host(
    ssh,
    client_id: str,
    source,
    remote_path: str,
    filename: str,
    file_size: int,
    upload_id: str = "",
) -> None:
    progress = {'current_percentage': 0.0, 'last_lock_update': 0.0}
    complete = threading.Event()
    upload_error = [None]

    def update_global(percentage: float, sent: int) -> None:
        if percentage != 0 and percentage - progress['last_lock_update'] < 10:
            return
        with runtime.global_state.firmware_upload_progress_lock:
            current = runtime.global_state.firmware_upload_progress.get(client_id) or {}
            if upload_id and current.get('upload_id') not in {None, '', upload_id}:
                return
            runtime.global_state.firmware_upload_progress[client_id] = {
                'progress': percentage,
                'filename': filename,
                'uploaded_size': sent,
                'total_size': file_size,
                'timestamp': time.time(),
                'stage': 'uploading_to_server',
                'upload_id': upload_id,
            }
        progress['last_lock_update'] = percentage

    cancel_event = threading.Event()

    def upload_progress(sent: int, size: int) -> None:
        percentage = (sent / size) * 100 if size > 0 else 0.0
        progress['current_percentage'] = percentage
        try:
            update_global(percentage, sent)
        except Exception:
            logger.exception('Failed to update firmware upload progress')

    def upload_worker() -> None:
        try:
            upload_via_ssh(
                ssh,
                source,
                remote_path,
                size=file_size,
                progress_cb=upload_progress,
                timeout=transfer_timeout_seconds(),
                cancel_event=cancel_event,
            )
        except Exception as exc:
            logger.error('Firmware upload error: %s', exc)
            upload_error[0] = str(exc)
        finally:
            complete.set()

    try:
        update_global(0.0, 0)
        await _send_progress(client_id, filename, 0, file_size, 0)
        thread = start_daemon_thread(upload_worker, name="firmware-ssh-upload")

        last_percentage = 0.0
        last_update_time = time.time()
        # 单调时钟 deadline：卡死的传输按 504 收口（time.time() 会被
        # NTP 跳变破坏，deadline 必须用 time.monotonic()）。
        deadline = time.monotonic() + transfer_timeout_seconds()
        while not complete.is_set():
            if time.monotonic() >= deadline:
                cancel_event.set()
                _abort_transport(ssh)
                raise ApiError.dependency_timeout(
                    'Firmware upload to test host timed out'
                )
            await asyncio.sleep(1.0)
            percentage = progress['current_percentage']
            now = time.time()
            if abs(percentage - last_percentage) > 1.0 and now - last_update_time > 2.0:
                await _send_progress(
                    client_id,
                    filename,
                    round(percentage, 2),
                    file_size,
                    int((percentage / 100) * file_size),
                )
                last_percentage = percentage
                last_update_time = now

        await asyncio.to_thread(thread.join, 300)
        if thread.is_alive():
            cancel_event.set()
            raise ApiError.dependency_timeout('Firmware upload to test host timed out')
        if upload_error[0]:
            raise ApiError.upstream_failure(f'Upload failed: {upload_error[0]}', service='ssh')
        await _send_progress(client_id, filename, 100, file_size, file_size)
        await runtime.safe_websocket_send(client_id, {
            'type': 'log_update',
            'log': 'Firmware file upload complete',
            'log_type': 'success',
        })
    except asyncio.CancelledError:
        if not complete.is_set():
            cancel_event.set()
            _abort_transport(ssh)
        raise
    finally:
        with runtime.global_state.firmware_upload_progress_lock:
            current = runtime.global_state.firmware_upload_progress.get(client_id) or {}
            if not upload_id or current.get('upload_id') == upload_id:
                runtime.global_state.firmware_upload_progress.pop(client_id, None)


async def download_remote_firmware(ssh, remote_path: str, local_path: str) -> None:
    """Copy a test-host firmware file onto the Controller filesystem."""

    def _get() -> None:
        sftp = open_bulk_sftp_channel(ssh)
        target_dir = os.path.dirname(os.path.abspath(local_path)) or "."
        os.makedirs(target_dir, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=target_dir, prefix=".fw-", suffix=".part")
        try:
            total = int(sftp.stat(remote_path).st_size or 0)
            with os.fdopen(fd, "wb") as destination:
                fd = -1
                if total > 0:
                    written = 0
                    with sftp.open(remote_path, "rb") as source:
                        for chunk in stream_sftp_range(source, 0, total):
                            destination.write(chunk)
                            written += len(chunk)
                    if written != total:
                        raise OSError(
                            f"Short SFTP read for {remote_path}: expected {total}, got {written}"
                        )
                else:
                    sftp.getfo(remote_path, destination)
            os.replace(tmp_path, local_path)
            tmp_path = ""
        finally:
            if fd >= 0:
                with contextlib.suppress(OSError):
                    os.close(fd)
            if tmp_path:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_path)
            sftp.close()

    timeout_seconds = transfer_timeout_seconds()
    try:
        await asyncio.wait_for(
            asyncio.to_thread(_get),
            timeout=timeout_seconds,
        )
    except asyncio.TimeoutError as exc:
        _abort_transport(ssh)
        raise ApiError.dependency_timeout("从测试主机读取固件超时") from exc
    except asyncio.CancelledError:
        _abort_transport(ssh)
        raise
    except Exception as exc:
        logger.error("firmware download from test host failed: %s", type(exc).__name__)
        raise ApiError.upstream_failure(
            "从测试主机读取固件失败", service="sftp",
        ) from exc


async def controller_firmware_for_source_flash(
    ssh,
    remote_firmware: str,
    local_firmware_path: str | None,
) -> tuple[str, str | None]:
    """Return a Controller-local image path and an optional temp to delete.

    ``remote_firmware`` is on the test host. Passing it to Source Agent
    ``SFTP.put`` would open a same-named Controller file, or fail after USB
    ownership was already returned.
    """
    if local_firmware_path and await asyncio.to_thread(os.path.isfile, local_firmware_path):
        return local_firmware_path, None
    descriptor, local_path = tempfile.mkstemp(
        prefix="gms-source-firmware-", suffix=".img",
    )
    os.close(descriptor)
    try:
        await download_remote_firmware(ssh, remote_firmware, local_path)
    except (Exception, asyncio.CancelledError):
        with contextlib.suppress(OSError):
            os.remove(local_path)
        raise
    return local_path, local_path


async def _send_progress(
    client_id: str,
    filename: str,
    percentage: float,
    total_size: int,
    uploaded_size: int,
) -> None:
    await runtime.safe_websocket_send(client_id, {
        'type': 'file_upload_progress',
        'filename': filename,
        'percentage': percentage,
        'total_size': total_size,
        'uploaded_size': uploaded_size,
    })
