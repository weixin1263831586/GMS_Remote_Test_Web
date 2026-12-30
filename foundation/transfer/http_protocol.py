"""Unified HTTP Transfer Protocol (`/api/transfers`).

Single 4-endpoint HTTP data-plane protocol shared by browser clients
(`chunk-transfer.js`) and Cluster Workers (`worker/client.py`):
- POST   /api/transfers                         Create, resume, or instant-dedup session
- GET    /api/transfers/{transfer_id}/status    Inspect progress & completed ranges
- PUT    /api/transfers/{transfer_id}/parts/{offset}  Write byte range via `pwrite`
- POST   /api/transfers/{transfer_id}/complete  Verify SHA-256 & promote to CAS blob
- GET    /api/transfers/{transfer_id}           HTTP 200 / 206 Range streaming download
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Header, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field

from foundation.transfer.store import (
    MAX_TRANSFER_BYTES,
    MAX_TRANSFER_PART_BYTES,
    TransferInsufficientStorageError,
    TransferQuotaExceededError,
    TransferStore,
    get_transfer_store,
)
from foundation.transfer.uploads import DEFAULT_FIRMWARE_CHUNK_BYTES
from foundation.web.error_model import ApiError


class _ApiErrorRoute(APIRoute):
    """Ensure ApiError exceptions serialize cleanly even on standalone FastAPI mounts."""

    def get_route_handler(self):
        original_route_handler = super().get_route_handler()

        async def custom_route_handler(request: Request) -> Response:
            try:
                return await original_route_handler(request)
            except ApiError as exc:
                return exc.to_response()

        return custom_route_handler


router = APIRouter(
    prefix="/api/transfers",
    tags=["transfers"],
    route_class=_ApiErrorRoute,
)

_RANGE_HEADER_RE = re.compile(r"^bytes=(\d*)-(\d*)$")

# Auth resolver injected at bootstrap so `foundation/` stays decoupled from
# `features/auth/` and `features/cluster/`. Returns an owner_id string or
# raises ApiError / HTTPException(401/403).
_auth_resolver: Callable[[Request], str] | None = None
_store_override: TransferStore | None = None


def configure_transfer_protocol(
    *,
    auth_resolver: Callable[[Request], str] | None = None,
    store: TransferStore | None = None,
) -> None:
    global _auth_resolver, _store_override
    if auth_resolver is not None:
        _auth_resolver = auth_resolver
    if store is not None:
        _store_override = store


def get_active_transfer_store() -> TransferStore:
    """Return the active TransferStore bound to the `/api/transfers` protocol."""
    return _store_override if _store_override is not None else get_transfer_store()


def _store() -> TransferStore:
    return get_active_transfer_store()


def _require_owner(request: Request) -> str:
    if _auth_resolver is None:
        raise ApiError.dependency_unavailable("Transfer authentication is not configured")
    return _auth_resolver(request)


class CreateTransferRequest(BaseModel):
    filename: str = Field(..., min_length=1, max_length=255)
    size_bytes: int = Field(..., gt=0, le=MAX_TRANSFER_BYTES)
    chunk_size: int = Field(default=DEFAULT_FIRMWARE_CHUNK_BYTES, gt=0, le=MAX_TRANSFER_PART_BYTES)
    sha256: str = Field(default="", max_length=64)
    fingerprint: str = Field(default="", max_length=128)
    transfer_id: str | None = Field(default=None, max_length=64)


class CompleteTransferRequest(BaseModel):
    sha256: str = Field(default="", max_length=64)


class GrantTransferRequest(BaseModel):
    grantee_id: str = Field(..., min_length=1, max_length=128)


def _parse_single_range(range_header: str, total_size: int) -> tuple[int, int]:
    match = _RANGE_HEADER_RE.fullmatch(range_header.strip())
    if not match:
        raise ApiError(code="RANGE_NOT_SATISFIABLE", message="Invalid Range header")
    start_raw, end_raw = match.groups()
    if not start_raw and not end_raw:
        raise ApiError(code="RANGE_NOT_SATISFIABLE", message="Empty Range header")
    if start_raw:
        start = int(start_raw)
        end = int(end_raw) if end_raw else total_size - 1
    else:
        suffix = int(end_raw)
        if suffix <= 0:
            raise ApiError(code="RANGE_NOT_SATISFIABLE", message="Invalid suffix range")
        start = max(0, total_size - suffix)
        end = total_size - 1
    if start < 0 or start >= total_size or end < start:
        raise ApiError(
            code="RANGE_NOT_SATISFIABLE",
            message="Range Not Satisfiable",
            details={"content_range": f"bytes */{total_size}"},
        )
    end = min(end, total_size - 1)
    return start, end


@router.post("")
async def create_or_resume_transfer(request: Request, body: CreateTransferRequest):
    owner_id = _require_owner(request)
    try:
        session = _store().create_or_resume(
            owner_id=owner_id,
            filename=body.filename,
            size_bytes=body.size_bytes,
            chunk_size=body.chunk_size,
            sha256=body.sha256,
            fingerprint=body.fingerprint,
            transfer_id=body.transfer_id,
        )
    except TransferQuotaExceededError as exc:
        raise ApiError.rate_limited(str(exc)) from exc
    except TransferInsufficientStorageError as exc:
        raise ApiError.insufficient_storage(str(exc)) from exc
    except ValueError as exc:
        raise ApiError.malformed_request(str(exc)) from exc
    return JSONResponse(session.to_dict())


@router.get("/{transfer_id}/status")
async def get_transfer_status(transfer_id: str, request: Request):
    owner_id = _require_owner(request)
    try:
        session = _store().get_session(transfer_id)
    except ValueError as exc:
        raise ApiError.malformed_request(str(exc)) from exc
    if session is None or not session.can_read(owner_id):
        raise ApiError.not_found("Transfer session not found")
    return JSONResponse(session.to_dict())


@router.post("/{transfer_id}/grants")
async def grant_transfer_read(
    transfer_id: str,
    request: Request,
    body: GrantTransferRequest,
):
    owner_id = _require_owner(request)
    try:
        session = _store().grant_read(transfer_id, body.grantee_id, owner_id=owner_id)
    except FileNotFoundError as exc:
        raise ApiError.not_found(str(exc)) from exc
    except PermissionError as exc:
        raise ApiError.forbidden(str(exc)) from exc
    except ValueError as exc:
        raise ApiError.malformed_request(str(exc)) from exc
    return JSONResponse(session.to_dict())


def _pwrite_all(fd: int, data: bytes, offset: int, digest: Any = None) -> int:
    if digest is not None:
        digest.update(data)
    view = memoryview(data)
    pos = 0
    while pos < len(view):
        n = os.pwrite(fd, view[pos:], offset + pos)
        if n <= 0:
            raise OSError("pwrite wrote zero bytes")
        pos += n
    return pos


@router.put("/{transfer_id}/parts/{offset}")
async def upload_transfer_part(
    transfer_id: str,
    offset: int,
    request: Request,
    x_part_sha256: str = Header(default="", alias="X-Part-SHA256"),
):
    owner_id = _require_owner(request)
    store = _store()
    try:
        fd, max_allowed = await asyncio.to_thread(
            store.open_part_for_streaming,
            transfer_id,
            offset,
            owner_id=owner_id,
        )
    except FileNotFoundError as exc:
        raise ApiError.not_found(str(exc)) from exc
    except PermissionError as exc:
        raise ApiError.forbidden(str(exc)) from exc
    except ValueError as exc:
        raise ApiError.malformed_request(str(exc)) from exc

    digest = hashlib.sha256() if x_part_sha256 else None
    written = 0
    try:
        async for chunk in request.stream():
            if not chunk:
                continue
            if written + len(chunk) > max_allowed:
                raise ApiError.payload_too_large("Transfer part exceeds size limit")
            written += await asyncio.to_thread(
                _pwrite_all, fd, chunk, offset + written, digest
            )
    finally:
        await asyncio.to_thread(os.close, fd)

    if written <= 0:
        raise ApiError.malformed_request("Empty transfer part")
    if digest is not None and digest.hexdigest() != x_part_sha256.strip().lower():
        raise ApiError.malformed_request("Part SHA-256 mismatch")

    try:
        session = await asyncio.to_thread(
            store.record_part_written, transfer_id, offset, written
        )
    except FileNotFoundError as exc:
        raise ApiError.not_found(str(exc)) from exc
    except ValueError as exc:
        raise ApiError.malformed_request(str(exc)) from exc
    return JSONResponse(session.to_dict())


@router.post("/{transfer_id}/complete")
async def complete_transfer_session(
    transfer_id: str,
    request: Request,
    body: CompleteTransferRequest | None = None,
):
    owner_id = _require_owner(request)
    expected_sha = body.sha256 if body is not None else ""
    try:
        # 大文件（如 5GB+ 固件）的 SHA-256 校验与 CAS 落盘必须放到线程池，
        # 避免阻塞主 asyncio 事件循环导致全集群 Worker 心跳同时超时离线。
        session = await asyncio.to_thread(
            _store().complete,
            transfer_id,
            owner_id=owner_id,
            expected_sha256=expected_sha,
        )
    except FileNotFoundError as exc:
        raise ApiError.not_found(str(exc)) from exc
    except PermissionError as exc:
        raise ApiError.forbidden(str(exc)) from exc
    except ValueError as exc:
        raise ApiError.malformed_request(str(exc)) from exc
    return JSONResponse(session.to_dict())


@router.get("/{transfer_id}")
async def download_transfer_blob(
    transfer_id: str,
    request: Request,
    range_header: str | None = Header(default=None, alias="Range"),
):
    owner_id = _require_owner(request)
    try:
        session = _store().get_session(transfer_id)
    except ValueError as exc:
        raise ApiError.malformed_request(str(exc)) from exc
    if session is None or not session.can_read(owner_id) or session.status != "completed":
        raise ApiError.not_found("Completed transfer not found")

    total = session.size_bytes
    encoded_name = quote(session.filename)
    base_headers = {
        "Accept-Ranges": "bytes",
        "ETag": f'"{session.sha256}"',
        "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_name}",
    }

    if range_header:
        try:
            start, end = _parse_single_range(range_header, total)
        except ApiError as exc:
            if exc.code == "RANGE_NOT_SATISFIABLE":
                return JSONResponse(
                    content=exc.envelope(),
                    status_code=exc.status_code,
                    headers={"Content-Range": f"bytes */{total}"},
                )
            raise
        content_length = end - start + 1
        headers = {
            **base_headers,
            "Content-Range": f"bytes {start}-{end}/{total}",
            "Content-Length": str(content_length),
        }
        return StreamingResponse(
            _store().iter_blob_range(transfer_id, start, end),
            status_code=206,
            media_type="application/octet-stream",
            headers=headers,
        )

    headers = {
        **base_headers,
        "Content-Length": str(total),
    }
    return StreamingResponse(
        _store().iter_blob_range(transfer_id, 0, total - 1),
        status_code=200,
        media_type="application/octet-stream",
        headers=headers,
    )
