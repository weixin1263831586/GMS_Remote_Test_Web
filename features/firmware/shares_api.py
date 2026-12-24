from __future__ import annotations

import getpass
import json
import logging
import os
import re
import stat as stat_module
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

import paramiko
from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

from features.auth import require_elevated_admin_when_auth_required
from features.users import get_client_username_from_request
from foundation.error_model import ApiError
from foundation.files import EvidenceFileChangedError
from foundation.private_config import atomic_write_json
from foundation.responses import error_response, success_response
from foundation.runtime_env import env_get
from foundation.secrets import decrypt_secret, encrypt_secret
from foundation.ssh_connection import open_bulk_sftp_channel, open_ssh_connection, stream_sftp_range
from foundation.ssh_pool import SSHConnectionPool, SSHLease, close_ssh, connection_pool_key
from foundation.transfer import RangeCallableSource, stage_resumable_binary

from . import runtime


router = APIRouter()
logger = logging.getLogger(__name__)
# Bounded SSH connection pool for short SFTP metadata/browse queries
# (_stat_remote / _list_remote_dir); bulk file downloads bypass the pool.
_SHARES_SSH_POOL = SSHConnectionPool(capacity=16, per_target=3, idle_seconds=90)


class _AuthError(ValueError):
    """远端认证失败：前端可据此弹框让用户输入密码后重试（HTTP 401）。"""


class _RemoteAccessError(Exception):
    """远端读写失败。消息是固定中文，不含异常原文。"""


class _RemoteMissingError(_RemoteAccessError):
    pass


class _RemoteForbiddenError(_RemoteAccessError):
    pass


class _RemoteTimeoutError(_RemoteAccessError):
    pass


class _RemoteUpstreamError(_RemoteAccessError):
    pass


def _raise_remote_transport(exc: Exception) -> None:
    logger.warning("firmware share transport failed: %s", type(exc).__name__)
    if isinstance(exc, TimeoutError):
        raise _RemoteTimeoutError("读取远端固件超时") from exc
    if isinstance(exc, PermissionError):
        raise _RemoteForbiddenError("远端路径没有访问权限") from exc
    if isinstance(exc, paramiko.SSHException):
        raise _RemoteUpstreamError("SSH连接错误") from exc
    raise _RemoteUpstreamError("无法连接到主机（网络不通或端口未开放）") from exc


def _remote_access_response(exc: _RemoteAccessError):
    if isinstance(exc, _RemoteMissingError):
        return ApiError.not_found(str(exc)).to_response()
    if isinstance(exc, _RemoteForbiddenError):
        return ApiError.forbidden(str(exc)).to_response()
    if isinstance(exc, _RemoteTimeoutError):
        return ApiError.dependency_timeout(str(exc)).to_response()
    return ApiError.upstream_failure(str(exc), service="ssh").to_response()


_DEFAULT_STORE = Path(__file__).resolve().parents[2] / "data" / "firmware_shares.json"
_REMOTE_SPEC_RE = re.compile(r"^(?:(?P<user>[^@:/]+)@)?(?P<host>[^:]+):(?P<path>/.*)$")
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
_DEFAULT_ALLOWED_PREFIXES = ("/home/", "/data/", "/mnt/")
_DOWNLOAD_CHUNK_SIZE = 1024 * 1024
_DOWNLOAD_CONCURRENCY = 32
_DOWNLOAD_READ_TIMEOUT = 30
_records_lock = threading.RLock()


def _store_path() -> Path:
    configured = getattr(runtime, "firmware_share_store", None)
    return Path(configured) if configured else _DEFAULT_STORE


def _load_records() -> list[dict[str, Any]]:
    with _records_lock:
        path = _store_path()
        if not path.exists():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        if not isinstance(data, list):
            return []
        records = [dict(record) for record in data if isinstance(record, dict)]
        migrated = len(records) != len(data)
        for record in records:
            plaintext = record.get("password")
            if plaintext and not record.get("password_encrypted"):
                record["password_encrypted"] = encrypt_secret(str(plaintext))
                migrated = True
            if "password" in record:
                record.pop("password", None)
                migrated = True
        if migrated:
            _save_records(records)
        return records


def _save_records(records: list[dict[str, Any]]) -> None:
    path = _store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, records)


def _parse_remote_spec(value: str) -> tuple[str, str | None, str]:
    text = str(value or "").strip()
    match = _REMOTE_SPEC_RE.match(text)
    if not match:
        raise ValueError("远端路径格式应为 user@host:/absolute/path")
    host = match.group("host").strip()
    user = (match.group("user") or "").strip() or None
    path = match.group("path").strip()
    if not host or not path.startswith("/"):
        raise ValueError("远端路径格式应为 user@host:/absolute/path")
    normalized_path = str(PurePosixPath(path))
    return host, user, normalized_path


def _allowed_prefixes(config: dict[str, Any]) -> tuple[str, ...]:
    configured = (
        (config.get("firmware_shares") or {}).get("allowed_prefixes")
        or config.get("firmware_share_allowed_prefixes")
        or _DEFAULT_ALLOWED_PREFIXES
    )
    prefixes = tuple(str(item).rstrip("/") + "/" for item in configured if str(item).strip())
    return prefixes or _DEFAULT_ALLOWED_PREFIXES


def _validate_remote_path(
    path: str,
    config: dict[str, Any],
    additional_roots: tuple[str, ...] = (),
) -> None:
    parts = PurePosixPath(path).parts
    if ".." in parts:
        raise ValueError("远端路径不能包含 ..")
    roots = (*_allowed_prefixes(config), *additional_roots)
    if not any(
        path == str(root).rstrip("/")
        or path.startswith(str(root).rstrip("/") + "/")
        for root in roots
        if str(root).strip()
    ):
        raise ValueError(f"远端路径不在允许范围内: {path}")


def _canonicalize_remote_path(
    sftp: paramiko.SFTPClient,
    path: str,
    config: dict[str, Any],
    additional_roots: tuple[str, ...] = (),
) -> str:
    """Resolve the path with the server's realpath and re-run the root check.

    词法校验看不见符号链接：SFTP 的 ``stat``/``open`` 都会跟随 symlink，
    共享目录里一个指向 allowed root 之外的链接即可让词法检查形同虚设
    （读任意文件，如 /etc/shadow）。``sftp.normalize`` 由服务端完成
    realpath 归一化，归一化结果必须再过一次允许范围校验，两段一致
    才放行；调用方应持久化返回的 canonical 路径。
    """
    resolved = str(PurePosixPath(sftp.normalize(path)))
    _validate_remote_path(resolved, config, additional_roots)
    return resolved


def _reject_symlink_leaf(sftp: paramiko.SFTPClient, path: str) -> None:
    """末组件不允许是符号链接：canonical 目录 + 真实末组件双保险。"""
    try:
        leaf = sftp.lstat(path)
    except FileNotFoundError:
        return
    if leaf.st_mode and stat_module.S_ISLNK(leaf.st_mode):
        raise ValueError("远端路径不允许是符号链接")


def _safe_filename(path: str) -> str:
    name = PurePosixPath(path).name or "firmware.bin"
    return re.sub(r'[\r\n"/\\]', "_", name)


def _host_credentials(host: str, user: str | None, config: dict[str, Any]) -> dict[str, Any]:
    share_config = config.get("firmware_shares") or {}
    host_configs = share_config.get("hosts") or {}
    host_config = host_configs.get(host) or {}
    default_user = (
        user or host_config.get("user") or share_config.get("default_user")
        or config.get("firmware_share_user") or config.get("ubuntu_user") or getpass.getuser()
    )

    key_filename = host_config.get("key_filename") or share_config.get("key_filename") or config.get("firmware_share_key")
    password_env = str(host_config.get("password_env") or "").strip()
    environment_password = (
        env_get(password_env)
        if re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", password_env)
        else None
    )
    password = (
        host_config.get("password")
        or share_config.get("password")
        or config.get("firmware_share_password")
        or config.get("firmware_share_pswd")
        or environment_password
    )
    credential_lookup = getattr(runtime.config_manager, "find_device_host_password", None)
    if not password and default_user and callable(credential_lookup):
        password = credential_lookup(f"{default_user}@{host}", config)
    # ubuntu_pswd 仅限配置中的固定主机使用。
    if not password and host == str(config.get("ubuntu_host") or ""):
        password = config.get("ubuntu_pswd")

    return {
        "hostname": host,
        "username": default_user,
        "password": password or None,
        "key_filename": os.path.expanduser(str(key_filename)) if key_filename else None,
        "port": int(host_config.get("port") or share_config.get("port") or 22),
    }


@contextmanager
def _sftp_client(
    host: str,
    user: str | None,
    config: dict[str, Any],
    password: str | None = None,
    *,
    pooled: bool = True,
):
    creds = _host_credentials(host, user, config)
    # 前端临时输入的密码优先于 config 解析出的凭据。
    if password:
        creds["password"] = password
    connect_kwargs = {
        "hostname": creds["hostname"],
        "port": creds["port"],
        "username": creds["username"],
        "password": creds["password"],
        "timeout": 10,
        "banner_timeout": 10,
        "auth_timeout": 10,
        "allow_agent": not bool(creds["password"]),
        "look_for_keys": not bool(creds["password"]),
    }
    if creds["key_filename"]:
        connect_kwargs["key_filename"] = creds["key_filename"]

    def _open_raw():
        try:
            return open_ssh_connection(**connect_kwargs)
        except paramiko.PasswordRequiredException:
            if not creds["password"]:
                raise
            fallback_kwargs = dict(connect_kwargs)
            fallback_kwargs.pop("key_filename", None)
            fallback_kwargs["allow_agent"] = False
            fallback_kwargs["look_for_keys"] = False
            return open_ssh_connection(**fallback_kwargs)

    def _healthy(conn) -> bool:
        transport = conn.get_transport() if hasattr(conn, "get_transport") else None
        return bool(transport is not None and transport.is_active())

    pool_key = None
    if pooled:
        use_key = bool(creds["key_filename"]) and not bool(creds["password"])
        pool_key = connection_pool_key(
            str(creds["hostname"] or ""),
            int(creds["port"] or 22),
            str(creds["username"] or ""),
            {
                "use_key_auth": use_key,
                "private_key_path": str(creds["key_filename"] or "~/.ssh/id_rsa"),
                "password": str(creds["password"] or ""),
                "authorization_scope": f"firmware_share:{creds['hostname']}",
            },
        )

    client = None
    lease: SSHLease | None = None
    if pool_key is not None:
        def _create_pooled():
            raw = _open_raw()
            raw._gms_pool_key = pool_key
            return raw

        lease = _SHARES_SSH_POOL.checkout(pool_key, _create_pooled, _healthy)
        client = lease

    failed = False
    try:
        if client is None:
            client = _open_raw()
        sftp = open_bulk_sftp_channel(client)
        try:
            yield sftp, creds
        finally:
            with suppress(Exception):
                sftp.close()
    except Exception:
        failed = True
        raise
    finally:
        if lease is not None:
            if failed:
                _SHARES_SSH_POOL.discard(lease)
            else:
                _SHARES_SSH_POOL.release(lease)
        else:
            close_ssh(client)


def _stat_remote(host: str, user: str | None, path: str, config: dict[str, Any], password: str | None = None) -> dict[str, Any]:
    try:
        with _sftp_client(host, user, config, password) as (sftp, creds):
            remote_home = str(PurePosixPath(sftp.normalize(".")))
            _validate_remote_path(path, config, (remote_home,))
            # 服务端 realpath 归一化 + 二次校验：阻止共享目录里的 symlink
            # 把真实读路径带出 allowed root；末组件本身也不允许是链接。
            resolved = _canonicalize_remote_path(sftp, path, config, (remote_home,))
            _reject_symlink_leaf(sftp, resolved)
            remote_stat = sftp.stat(resolved)
            if remote_stat.st_size is None or remote_stat.st_size <= 0:
                raise ValueError("远端固件文件为空")
            return {
                "host": host,
                "user": creds["username"],
                "path": resolved,
                "filename": _safe_filename(resolved),
                "size": int(remote_stat.st_size),
                "mtime": int(remote_stat.st_mtime or 0),
            }
    except FileNotFoundError as exc:
        raise _RemoteMissingError(f"远端固件不存在: {path}") from exc
    except paramiko.AuthenticationException as exc:
        logger.warning("firmware share authentication failed")
        raise _AuthError("远端认证失败（用户名/密码/密钥不匹配）") from exc
    except (OSError, paramiko.SSHException) as exc:
        _raise_remote_transport(exc)


def _list_remote_dir(host: str, user: str | None, path: str, config: dict[str, Any], password: str | None = None) -> dict[str, Any]:
    requested_path = str(path or "").strip()
    normalized_path = (
        str(PurePosixPath(requested_path))
        if requested_path
        else ""
    )
    try:
        with _sftp_client(host, user, config, password) as (sftp, creds):
            remote_home = str(PurePosixPath(sftp.normalize(".")))
            if not remote_home.startswith("/"):
                raise ValueError("无法解析远端用户HOME目录")
            normalized_path = normalized_path or remote_home
            _validate_remote_path(normalized_path, config, (remote_home,))
            # 与 _stat_remote 同一边界：目录浏览同样可能走进 symlink 出根。
            normalized_path = _canonicalize_remote_path(
                sftp, normalized_path, config, (remote_home,),
            )
            entries = []
            for attr in sftp.listdir_attr(normalized_path):
                name = attr.filename
                if name in {".", ".."}:
                    continue
                is_dir = bool(attr.st_mode and (attr.st_mode & 0o170000) == 0o040000)
                entries.append({
                    "name": name,
                    "type": "directory" if is_dir else "file",
                    "size": 0 if is_dir else int(attr.st_size or 0),
                    "mtime": int(attr.st_mtime or 0),
                })
            entries.sort(key=lambda item: (item["type"] != "directory", item["name"].lower()))
            return {
                "host": host,
                "user": creds["username"],
                "path": normalized_path,
                "files": entries,
            }
    except FileNotFoundError as exc:
        raise _RemoteMissingError(
            f"远端目录不存在: {normalized_path or 'HOME'}"
        ) from exc
    except paramiko.AuthenticationException as exc:
        logger.warning("firmware share authentication failed")
        raise _AuthError("远端认证失败（用户名/密码/密钥不匹配）") from exc
    except (OSError, paramiko.SSHException) as exc:
        _raise_remote_transport(exc)


def _find_record(share_id: str) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    records = _load_records()
    for record in records:
        if record.get("id") == share_id:
            return records, record
    return records, None


def _parse_range(range_header: str | None, size: int) -> tuple[int, int, int] | None:
    if not range_header:
        return None
    match = _RANGE_RE.match(range_header.strip())
    if not match:
        raise ApiError(code="RANGE_NOT_SATISFIABLE", message="Invalid Range header")
    start_text, end_text = match.groups()
    if not start_text and not end_text:
        raise ApiError(code="RANGE_NOT_SATISFIABLE", message="Invalid Range header")
    if start_text:
        start = int(start_text)
        end = int(end_text) if end_text else size - 1
    else:
        suffix = int(end_text)
        start = max(size - suffix, 0)
        end = size - 1
    if start >= size or end < start:
        raise ApiError(code="RANGE_NOT_SATISFIABLE", message="Range not satisfiable")
    end = min(end, size - 1)
    return start, end, end - start + 1


def _remote_file_iterator(
    host: str, user: str | None, path: str, config: dict[str, Any],
    start: int, length: int, password: str | None = None,
) -> Iterator[bytes]:
    with (
        _sftp_client(host, user, config, password=password, pooled=False) as (sftp, _creds),
    ):
        # 下载会话内的最终防线：record 里存的是 canonical 路径，但到真正
        # open 之前仍存在被替换的窗口（TOCTOU）。这里在同一个 SFTP 会话
        # 内重做 realpath 归一化与允许范围校验，再打开文件。
        remote_home = str(PurePosixPath(sftp.normalize(".")))
        _validate_remote_path(path, config, (remote_home,))
        resolved = _canonicalize_remote_path(sftp, path, config, (remote_home,))
        with sftp.open(resolved, "rb") as remote_file:
            remote_file.settimeout(_DOWNLOAD_READ_TIMEOUT)
            yield from stream_sftp_range(
                remote_file,
                start,
                length,
                read_size=_DOWNLOAD_CHUNK_SIZE,
                max_concurrent_requests=_DOWNLOAD_CONCURRENCY,
            )


@router.get("/api/firmware-shares")
async def list_firmware_shares(
    _admin=Depends(require_elevated_admin_when_auth_required),
):
    """List shared firmware records.

    与同文件 create/validate/browse/delete/credentials 一致：列表暴露
    内网 host/user/path，仅提权管理员可读（前端加载失败会降级为表格内
    错误提示，不影响页面其余功能）。download/check 仍按分享链接语义
    保持无认证。
    """
    now = int(time.time())
    records = [
        record for record in _load_records()
        if not record.get("expires_at") or int(record.get("expires_at") or 0) > now
    ]
    return success_response(data={"records": [_public_record(record) for record in records]})


@router.post("/api/firmware-shares")
async def create_firmware_share(
    request: Request,
    _admin=Depends(require_elevated_admin_when_auth_required),
):
    try:
        payload = await request.json()
        remote = str(payload.get("remote") or payload.get("remote_path") or "").strip()
        name = str(payload.get("name") or "").strip()
        expires_days = int(payload.get("expires_days") or 0)
        host, user, path = _parse_remote_spec(remote)
        password = payload.get("password") or None
        config = runtime.config_manager.load_config()
        info = await run_in_threadpool(_stat_remote, host, user, path, config, password=password)
        username = get_client_username_from_request(request)
        record = {
            "id": uuid.uuid4().hex,
            "name": name or info["filename"],
            **info,
            "password_encrypted": encrypt_secret(password) if password else None,
            "created_at": int(time.time()),
            "created_by": username,
            "expires_at": int(time.time()) + expires_days * 86400 if expires_days > 0 else None,
            "downloads": 0,
            "last_downloaded_at": None,
        }
        with _records_lock:
            records = _load_records()
            records = [
                item
                for item in records
                if item.get("host") != host or item.get("path") != path
            ]
            records.insert(0, record)
            _save_records(records[:200])
        return success_response(data={"record": _public_record(record)}, message="固件分享已创建")
    except _AuthError as exc:
        return error_response(str(exc), 401)
    except _RemoteAccessError as exc:
        return _remote_access_response(exc)
    except ValueError as exc:
        return error_response(str(exc), 400)


@router.post("/api/firmware-shares/validate")
async def validate_firmware_share(
    request: Request,
    _admin=Depends(require_elevated_admin_when_auth_required),
):
    try:
        payload = await request.json()
        host, user, path = _parse_remote_spec(str(payload.get("remote") or "").strip())
        password = payload.get("password") or None
        config = runtime.config_manager.load_config()
        info = await run_in_threadpool(_stat_remote, host, user, path, config, password=password)
        return success_response(data=info)
    except _AuthError as exc:
        return error_response(str(exc), 401)
    except _RemoteAccessError as exc:
        return _remote_access_response(exc)
    except ValueError as exc:
        return error_response(str(exc), 400)


@router.post("/api/firmware-shares/browse")
async def browse_firmware_share_remote(
    request: Request,
    _admin=Depends(require_elevated_admin_when_auth_required),
):
    try:
        payload = await request.json()
        remote = str(payload.get("remote") or "").strip()
        if remote:
            host, user, path = _parse_remote_spec(remote)
        else:
            config = runtime.config_manager.load_config()
            share_config = config.get("firmware_shares") or {}
            default_remote = str(share_config.get("default_remote") or "").strip()
            remote_host = ""
            remote_user = None
            remote_path = ""
            if default_remote:
                remote_host, remote_user, remote_path = _parse_remote_spec(default_remote)
            # local_server is a client return address (possibly Windows), never
            # a fallback for the firmware server or its SSH username.
            connection = str(share_config.get("default_host") or config.get("ubuntu_host") or "").strip()
            connection_user, separator, connection_host = connection.rpartition("@")
            if not separator:
                connection_host = connection
            host = str(
                payload.get("host")
                or remote_host
                or connection_host
                or ""
            ).strip()
            user = str(
                payload.get("user")
                or remote_user
                or share_config.get("default_user")
                or (connection_user if not remote_host else "")
                or config.get("ubuntu_user")
                or getpass.getuser()
            ).strip() or None
            requested_path = str(
                payload.get("path")
                or remote_path
                or share_config.get("default_path")
                or ""
            ).strip()
            path = (
                str(PurePosixPath(requested_path))
                if requested_path
                else ""
            )
            if not host:
                raise ValueError("未配置共享固件主机")
        password = payload.get("password") or None
        if remote:
            config = runtime.config_manager.load_config()
        info = await run_in_threadpool(_list_remote_dir, host, user, path, config, password=password)
        return success_response(data=info)
    except _AuthError as exc:
        return error_response(str(exc), 401)
    except _RemoteAccessError as exc:
        return _remote_access_response(exc)
    except ValueError as exc:
        return error_response(str(exc), 400)


@router.delete("/api/firmware-shares/{share_id}")
async def delete_firmware_share(
    share_id: str,
    _admin=Depends(require_elevated_admin_when_auth_required),
):
    with _records_lock:
        records = _load_records()
        kept = [record for record in records if record.get("id") != share_id]
        if len(kept) == len(records):
            return error_response("固件分享不存在", 404)
        _save_records(kept)
    return success_response(message="固件分享已删除")


@router.post("/api/firmware-shares/{share_id}/credentials")
async def update_firmware_share_credentials(
    share_id: str,
    request: Request,
    _admin=Depends(require_elevated_admin_when_auth_required),
):
    records, record = _find_record(share_id)
    if not record:
        return error_response("固件分享不存在", 404)
    try:
        payload = await request.json()
        password = str(payload.get("password") or "").strip()
        if not password:
            return error_response("SSH 密码不能为空", 400)
        config = runtime.config_manager.load_config()
        await run_in_threadpool(_stat_remote, record["host"], record.get("user"), record["path"], config, password=password)
        with _records_lock:
            records, current = _find_record(share_id)
            if not current:
                return error_response("固件分享不存在", 404)
            current["password_encrypted"] = encrypt_secret(password) if password else None
            current.pop("password", None)
            _save_records(records)
        return success_response(message="远端凭据已更新")
    except _AuthError as exc:
        return error_response(str(exc), 401)
    except _RemoteAccessError as exc:
        return _remote_access_response(exc)
    except ValueError as exc:
        return error_response(str(exc), 400)


@router.get("/api/firmware-shares/{share_id}/check")
async def check_firmware_share_download(share_id: str):
    _records, record = _find_record(share_id)
    if not record:
        return error_response("固件分享不存在", 404)
    if record.get("expires_at") and int(record["expires_at"]) <= int(time.time()):
        return error_response("固件分享已过期", 410)
    try:
        config = runtime.config_manager.load_config()
        info = await run_in_threadpool(_stat_remote, record["host"], record.get("user"), record["path"], config, password=_record_password(record))
        return success_response(data=info)
    except _AuthError as exc:
        return error_response(str(exc), 401)
    except _RemoteAccessError as exc:
        return _remote_access_response(exc)
    except ValueError as exc:
        return error_response(str(exc), 400)


@router.get("/api/firmware-shares/{share_id}/download")
async def download_firmware_share(share_id: str, request: Request):
    records, record = _find_record(share_id)
    if not record:
        return error_response("固件分享不存在", 404)
    if record.get("expires_at") and int(record["expires_at"]) <= int(time.time()):
        return error_response("固件分享已过期", 410)

    config = runtime.config_manager.load_config()
    try:
        info = await run_in_threadpool(_stat_remote, record["host"], record.get("user"), record["path"], config, password=_record_password(record))
    except _AuthError as exc:
        return error_response(str(exc), 401)
    except _RemoteAccessError as exc:
        return _remote_access_response(exc)
    except ValueError as exc:
        return error_response(str(exc), 400)

    size = info["size"]
    range_info = _parse_range(request.headers.get("range"), size)
    if range_info:
        start, end, length = range_info
        status_code = 206
    else:
        start, end, length = 0, size - 1, size
        status_code = 200

    with _records_lock:
        records, current = _find_record(share_id)
        if current:
            current["downloads"] = int(current.get("downloads") or 0) + 1
            current["last_downloaded_at"] = int(time.time())
            current["size"] = size
            current["mtime"] = info["mtime"]
            _save_records(records)

    filename = _safe_filename(record.get("filename") or record["path"])
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(length),
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
        "X-Firmware-Share-Id": share_id,
    }
    if status_code == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"

    return StreamingResponse(
        _remote_file_iterator(
            record["host"],
            record.get("user"),
            record["path"],
            config,
            start,
            length,
            password=_record_password(record),
        ),
        status_code=status_code,
        media_type="application/octet-stream",
        headers=headers,
    )


def _public_record(record: dict[str, Any]) -> dict[str, Any]:
    allowed = {
        "id",
        "name",
        "host",
        "user",
        "path",
        "filename",
        "size",
        "mtime",
        "created_at",
        "created_by",
        "expires_at",
        "downloads",
        "last_downloaded_at",
    }
    public = {key: record.get(key) for key in allowed if key in record}
    public["has_password"] = bool(
        record.get("password") or record.get("password_encrypted")
    )
    return public


def firmware_share_record_snapshot(share_id: str) -> dict[str, Any] | None:
    """Return a secret-free snapshot of one share record for ATS staging.

    面向 Automation 固件来源（``firmware_share``）：返回无密钥的元数据
    快照（host/user/path/size/expires），供 executor 在烧写阶段自行建立
    SFTP 暂存；不返回密码，也不暴露到普通 Web 表面。
    """
    _records, record = _find_record(str(share_id or ""))
    if not record:
        return None
    return {
        "share_id": record.get("id"),
        "name": record.get("name"),
        "host": record.get("host"),
        "user": record.get("user"),
        "path": record.get("path"),
        "filename": record.get("filename"),
        "size": record.get("size"),
        "mtime": record.get("mtime"),
        "expires_at": record.get("expires_at"),
        "expired": bool(
            record.get("expires_at") and int(record["expires_at"]) <= int(time.time())
        ),
    }


def resolve_firmware_share_record(
    share_id: str, *, run_id: str = "", max_bytes: int = 20 * 1024**3,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Resolve a firmware share into a staged Controller-local file for ATS.

    受控固件来源（``firmware_share``）：只凭分享记录取远端文件——
    远端路径仍受 allowed_prefixes / symlink 边界约束（复用 ``_stat_remote``），
    过期分享直接拒绝；文件暂存到 Controller 的 automation artifact-stage
    固件根（foundation 约定路径，避免跨 feature import），并返回本地路径、
    大小与 SHA-256，供 automation 状态机按既有 ``artifact_path`` 链路烧写。
    不放宽任意 HTTP URL，不做未经校验的网络下载。
    """
    from foundation.config import settings

    snapshot = firmware_share_record_snapshot(share_id)
    if not snapshot:
        return {"ok": False, "reason": f"固件分享不存在: {share_id}"}
    if snapshot.get("expired"):
        return {"ok": False, "reason": f"固件分享已过期: {share_id}"}
    _records, record = _find_record(share_id)
    if not record:
        return {"ok": False, "reason": f"固件分享不存在: {share_id}"}
    password = _record_password(record)
    config = runtime.config_manager.load_config()
    try:
        info = _stat_remote(
            snapshot["host"], snapshot.get("user"), snapshot["path"], config,
            password=password,
        )
    except _AuthError:
        return {"ok": False, "reason": "固件分享认证失败"}
    except _RemoteAccessError as exc:
        return {"ok": False, "reason": str(exc),
                "retry": isinstance(exc, _RemoteTimeoutError)}
    except ValueError as exc:
        return {"ok": False, "reason": f"固件分享不可用: {exc}"}
    if info.get("size", 0) <= 0:
        return {"ok": False, "reason": "固件文件为空"}
    if int(info["size"]) > max_bytes:
        return {"ok": False, "reason": "固件文件超过 ATS 大小限制"}

    stage_key = run_id or share_id
    if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}", stage_key):
        return {"ok": False, "reason": "固件暂存标识无效"}
    # Run 隔离避免同名固件相互覆盖；.part 只在完整下载后原子发布。
    stage_root = settings.data_root / "automation" / "artifact-stage" / stage_key
    stage_root.mkdir(parents=True, exist_ok=True)
    target = stage_root / _safe_filename(info["filename"])
    # 使用 .gms- 前缀确保进程异常崩溃时可被 sweep_stale_stage_partials 统一回收。
    temporary = stage_root / f".gms-share-{uuid.uuid4().hex}.part"
    declared_size = int(info["size"])
    initial_mtime = info.get("mtime")
    limit = min(declared_size, max_bytes)

    def _verify_share_unchanged() -> None:
        if initial_mtime is None:
            return
        current = _stat_remote(
            snapshot["host"], snapshot.get("user"), snapshot["path"], config,
            password=password,
        )
        if int(current.get("size") or 0) != declared_size or current.get("mtime") != initial_mtime:
            raise EvidenceFileChangedError("远端共享固件在下载期间发生变更")

    # _remote_file_iterator 内部每次调用会独立建连 SFTP 且已启用 32 并发 readv 流水线；
    # 关闭 RangeCallableSource 的分片并行以避免大文件触发上百次 SSH 握手风暴。
    source = RangeCallableSource(
        lambda offset, length: _remote_file_iterator(
            snapshot["host"], snapshot.get("user"), snapshot["path"], config,
            offset, length, password=password,
        ),
        size=declared_size,
        allow_parallel=False,
        pre_verify=_verify_share_unchanged,
    )
    try:
        staged = stage_resumable_binary(
            source,
            target_path=target,
            part_path=temporary,
            size=declared_size,
            max_bytes=limit,
            on_progress=on_progress,
            progress_interval_seconds=0.0,
            compute_sha256=True,
            auto_publish=True,
            keep_partial_on_error=False,
        )
    except (ValueError, EvidenceFileChangedError) as exc:
        return {"ok": False, "reason": str(exc)}
    except (TimeoutError, ConnectionError, _RemoteTimeoutError):
        # The temporary file is removed by stage_resumable_binary; no
        # partially downloaded artifact becomes visible, so retrying is safe.
        return {"ok": False, "reason": "固件下载连接中断或超时", "retry": True}
    except _RemoteAccessError as exc:
        return {"ok": False, "reason": str(exc)}
    except paramiko.SSHException as exc:
        logger.warning("firmware share staging transport failed: %s", type(exc).__name__)
        return {"ok": False, "reason": "固件下载连接中断或传输失败", "retry": True}
    return {
        "ok": True,
        "firmware_path": str(staged.target_path),
        "filename": staged.target_path.name,
        "size": staged.size_bytes,
        "sha256": staged.sha256,
        "share_id": share_id,
    }


def _record_password(record: dict[str, Any]) -> str | None:
    """Resolve a share's SSH password (encrypted or legacy plaintext)."""
    encrypted = record.get("password_encrypted")
    if encrypted:
        try:
            return decrypt_secret(encrypted) or None
        except RuntimeError:
            return None
    return record.get("password") or None
