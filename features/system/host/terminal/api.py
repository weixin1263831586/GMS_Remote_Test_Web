"""Terminal router - SSH terminal info and file push/upload APIs."""

import asyncio
import logging
import os
import posixpath
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile

from features.auth import CurrentUser, require_elevated_admin
from features.system.host.ssh import ssh_manager
from foundation.config import config_manager
from foundation.ssh_runtime.connection import open_bulk_sftp_channel
from foundation.transfer import get_active_transfer_store, upload_via_ssh
from foundation.transfer.uploads import (
    TERMINAL_UPLOAD_SUBDIR,
    safe_upload_target_path,
    save_upload_to_path,
    upload_temp_root,
)
from foundation.web.error_model import ApiError, record_internal_error
from foundation.web.responses import error_response, success_response

from .service import resolve_authorized_terminal_target


logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/api/terminal/open")
async def get_ssh_terminal_info(
    _admin: CurrentUser = Depends(require_elevated_admin),
):
    """Get SSH terminal connection info."""
    try:
        config = config_manager.load_config()

        ssh_host = config_manager.get_ubuntu_host(config) or "localhost"
        ssh_user = config_manager.get_ubuntu_user(config)
        connection_string = f"ssh {ssh_user}@{ssh_host}"

        return success_response(
            message=None,
            host=ssh_host,
            user=ssh_user,
            port=22,
            connection_command=connection_string,
            instructions=[
                f"1. Copy connection command: {connection_string}",
                "2. Paste and execute in terminal",
                "3. Enter password or use SSH key authentication",
                "4. You will have terminal access to the test host",
            ],
        )
    except Exception:
        message = record_internal_error(
            logger, "读取 SSH 终端信息", "Error getting SSH terminal info"
        )
        return ApiError.internal(message).to_response()


# ==================== File Upload ====================

@router.post("/api/terminal/push")
@router.head("/api/terminal/push")
async def upload_file(
    request: Request,
    _admin: CurrentUser = Depends(require_elevated_admin),
    file: UploadFile | None = File(None),
    transfer_id: str | None = Form(None),
    path: str = Form(""),
    file_name: str | None = Form(None),
    worker_id: str = Form(""),
    host: str = Form(""),
    user: str = Form(""),
):
    """Push a file (direct upload or completed `/api/transfers` blob) to an authorized host."""
    tid = str(transfer_id or "").strip()
    if not tid and not file:
        return error_response("No file provided", 400)
    try:
        config = await _upload_target_config(worker_id)
    except ValueError as exc:
        return ApiError.malformed_request(str(exc)).to_response()
    except RuntimeError:
        return ApiError.dependency_unavailable("终端目标服务不可用").to_response()

    if tid:
        store = get_active_transfer_store()
        try:
            session = store.get_session(tid)
        except ValueError:
            return error_response("Invalid transfer_id", 400)
        from features.auth import transfer_owner_id

        principal = transfer_owner_id(request) or (
            f"owner:{_admin.resource_owner_id}"
            if getattr(_admin, "resource_owner_id", None)
            else ""
        )
        if (
            session is None
            or not principal
            or not session.can_read(principal)
            or session.status != "completed"
        ):
            return error_response("Transfer session not found or incomplete", 409)
        try:
            blob_path = store.resolve_blob_path(session.transfer_id)
            target_name = Path(file_name or session.filename).name
            if not target_name or target_name in {".", ".."}:
                return error_response("Invalid filename", 400)
            async with ssh_manager.async_optional_connection(config) as ssh:
                if not ssh:
                    return ApiError.upstream_failure(
                        "SSH connection failed",
                        service="ssh",
                        next_actions=({"action": "检查目标主机 SSH 服务与凭据"},),
                    ).to_response()
                remote_path = await asyncio.to_thread(
                    push_terminal_upload,
                    ssh,
                    str(blob_path),
                    path,
                    config["username"],
                    filename=target_name,
                )
            return success_response(
                message=f"File uploaded to {remote_path}",
                upload_complete=True,
                remote_path=remote_path,
            )
        except FileNotFoundError:
            return error_response("Transfer blob is missing", 409)
        except OSError:
            return ApiError.upstream_failure("终端文件传输失败，请检查目标目录和 SSH/SFTP 服务").to_response()
        except Exception:
            message = record_internal_error(
                logger, "上传终端文件", "Error uploading file from unified transfer"
            )
            return ApiError.internal(message).to_response()

    # Normal single-file upload mode
    try:
        if not file or file.filename == "":
            return error_response("No file selected", 400)

        upload_dir = upload_temp_root()
        os.makedirs(upload_dir, exist_ok=True)

        try:
            temp_path = safe_upload_target_path(upload_dir, file.filename, allow_nested=False)
        except ValueError as e:
            return error_response(str(e), 400)

        await save_upload_to_path(file, temp_path)

        try:
            async with ssh_manager.async_optional_connection(config) as ssh:
                if not ssh:
                    os.remove(temp_path)
                    return ApiError.upstream_failure(
                        "SSH connection failed",
                        service="ssh",
                        next_actions=({"action": "检查目标主机 SSH 服务与凭据"},),
                    ).to_response()

                remote_path = await asyncio.to_thread(
                    push_terminal_upload, ssh, temp_path, path, config["username"],
                )

                await asyncio.to_thread(os.remove, temp_path)

                return success_response(
                    message=f"File uploaded to {remote_path}",
                    remote_path=remote_path,
                )
        except Exception as e:
            await asyncio.to_thread(
                lambda: os.path.exists(temp_path) and os.remove(temp_path)
            )
            raise e

    except OSError:
        return ApiError.upstream_failure("终端文件传输失败，请检查目标目录和 SSH/SFTP 服务").to_response()
    except Exception:
        message = record_internal_error(
            logger, "上传终端文件", "Error uploading file"
        )
        return ApiError.internal(message).to_response()


async def _upload_target_config(worker_id: str) -> dict:
    worker, host, user, password, _serial = await asyncio.to_thread(
        resolve_authorized_terminal_target, worker_id, mode="ssh"
    )
    return {
        **config_manager.load_config(), "worker_id": worker,
        "ubuntu_host": host, "ubuntu_user": user, "ubuntu_pswd": password,
        "host": host, "username": user, "password": password,
    }


def push_terminal_upload(ssh, local_path, directory, username, *, filename: str = ""):
    """An explicit destination failure must not fall back to another directory."""
    target_name = Path(filename).name if filename else Path(local_path).name
    with open_bulk_sftp_channel(ssh, timeout=300) as sftp:
        if directory and directory.strip():
            target = directory.strip().rstrip("/") or "/"
        else:
            # 默认落点与文档一致（~/GMS-Suite/tmp），便于整体清理。
            target = posixpath.join("/home", username, TERMINAL_UPLOAD_SUBDIR)
        try:
            sftp.stat(target)
        except FileNotFoundError:
            sftp.mkdir(target)
        remote = posixpath.join(target, target_name)
    upload_via_ssh(ssh, str(local_path), remote)
    return remote
