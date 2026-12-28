from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import ssl
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import quote

from foundation.net.outbound import (
    UnsafeOutboundURL,
    open_outbound,
    resolve_outbound_target,
    same_http_origin,
    url_hostname,
)

from .config import WorkerConfig


try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None


class ControllerClient:
    def __init__(self, config: WorkerConfig):
        self.config = config
        self.session_id = ""
        self.connection_generation = 0
        # 始终验证证书和主机名；内网部署可固定 Controller CA。
        self.ssl_context = ssl.create_default_context(
            cafile=config.controller_ca or None
        )

    def _headers(self) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self.config.token}"}
        if self.session_id:
            headers["X-GMS-Worker-Session"] = self.session_id
            headers["X-GMS-Worker-Generation"] = str(self.connection_generation)
        return headers

    def _open(self, request: urllib.request.Request, timeout: int):
        if not same_http_origin(self.config.controller_url, request.full_url):
            raise UnsafeOutboundURL("Worker request is outside the configured Controller origin")
        target = resolve_outbound_target(
            request.full_url, allowed_private_hosts={url_hostname(self.config.controller_url)},
        )
        return open_outbound(request, target, timeout=timeout, context=self.ssl_context)

    def _read_json(self, request: urllib.request.Request, timeout: int) -> dict[str, Any]:
        try:
            with self._open(request, timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            with contextlib.closing(exc):
                detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"controller HTTP {exc.code}: {detail}") from exc

    def request(self, method: str, path: str, payload: dict[str, Any] | None = None,
                timeout: int = 35) -> dict[str, Any]:
        body = None if payload is None else json.dumps(payload, separators=(",", ":")).encode()
        request = urllib.request.Request(
            f"{self.config.controller_url}{path}", data=body, method=method,
            headers={**self._headers(), "Content-Type": "application/json"},
        )
        return self._read_json(request, timeout)

    def register(self, payload: dict[str, Any]) -> dict[str, Any]:
        result = self.request("POST", "/api/cluster/workers/register", payload)
        self.session_id = str(result.get("session_id") or payload.get("session_id") or "")
        self.connection_generation = int(result.get("connection_generation") or 0)
        return result

    @staticmethod
    def _range_covered(completed_ranges: list[Any], start: int, end: int) -> bool:
        """Return True when `[start, end)` is completely covered by server ranges."""
        for item in completed_ranges:
            if isinstance(item, (list, tuple)) and len(item) == 2:
                try:
                    if int(item[0]) <= start and int(item[1]) >= end:
                        return True
                except (TypeError, ValueError):
                    continue
        return False

    def download(self, path: str, destination: Path, max_bytes: int | None = None) -> str:
        """Stream-download with HTTP Range resume, single-pass SHA-256, and atomic replace."""
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        part_path = destination.with_name(f".{destination.name}.part")
        lock_path = destination.with_name(f".{destination.name}.part.lock")
        with contextlib.ExitStack() as stack:
            if fcntl is not None:
                lock_handle = stack.enter_context(lock_path.open("a+", encoding="utf-8"))
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
                stack.callback(fcntl.flock, lock_handle.fileno(), fcntl.LOCK_UN)
            existing = part_path.stat().st_size if part_path.is_file() else 0
            if max_bytes is not None and existing > max_bytes:
                existing = 0

            headers = self._headers()
            if existing > 0:
                headers["Range"] = f"bytes={existing}-"

            request = urllib.request.Request(
                f"{self.config.controller_url}{path}", headers=headers
            )
            digest = hashlib.sha256()
            with self._open(request, timeout=3600) as response:
                status = getattr(response, "status", 200)
                resumed = existing > 0 and status == 206
                mode = "r+b" if resumed else "wb"
                written = 0
                with part_path.open(mode) as output:
                    if resumed:
                        remaining = existing
                        while remaining > 0:
                            prefix = output.read(min(4 * 1024 * 1024, remaining))
                            if not prefix:
                                break
                            digest.update(prefix)
                            remaining -= len(prefix)
                        written = existing
                        output.seek(existing)
                    while block := response.read(4 * 1024 * 1024):
                        written += len(block)
                        if max_bytes is not None and written > max_bytes:
                            raise ValueError(f"download exceeds {max_bytes} bytes limit")
                        digest.update(block)
                        output.write(block)
                    output.flush()
            os.replace(part_path, destination)
            return digest.hexdigest()

    def upload_unified(
        self,
        path: Path,
        *,
        chunk_size: int = 32 * 1024 * 1024,
        max_workers: int = 4,
        filename: str = "",
        source=None,
    ) -> dict[str, Any]:
        """Upload a file through the unified 4-endpoint `/api/transfers` protocol (with CAS dedup)."""
        path = Path(path)
        digest = hashlib.sha256()
        size = 0
        source_context = (
            contextlib.nullcontext(source) if source is not None
            else path.open("rb")
        )
        with source_context as handle:
            if source is not None:
                handle.seek(0)
            while block := handle.read(chunk_size):
                size += len(block)
                digest.update(block)
            if size <= 0:
                raise ValueError("cannot upload an empty transfer")
            file_sha = digest.hexdigest()
            init_body = json.dumps({
                "filename": filename or path.name,
                "size_bytes": size,
                "chunk_size": chunk_size,
                "sha256": file_sha,
            }, separators=(",", ":")).encode()
            session = self._request_with_worker_header(
                "POST", "/api/transfers", init_body, "application/json"
            )
            if session.get("status") == "completed":
                return session
            tid = session["transfer_id"]
            effective_chunk = max(64 * 1024, int(session.get("chunk_size") or chunk_size))
            completed_ranges = session.get("completed_ranges") or []
            pending_parts = [
                (offset, min(effective_chunk, size - offset))
                for offset in range(0, size, effective_chunk)
                if not self._range_covered(
                    completed_ranges, offset, min(size, offset + effective_chunk)
                )
            ]

            def _put_part(offset: int, block: bytes) -> None:
                part_sha = hashlib.sha256(block).hexdigest()
                self._request_with_worker_header(
                    "PUT",
                    f"/api/transfers/{quote(tid, safe='')}/parts/{offset}",
                    block,
                    "application/octet-stream",
                    timeout=300,
                    extra_headers={"X-Part-SHA256": part_sha},
                )

            if source is None and len(pending_parts) > 1 and max_workers > 1:
                def _upload_file_part(part: tuple[int, int]) -> None:
                    offset, length = part
                    with path.open("rb") as part_handle:
                        part_handle.seek(offset)
                        block = part_handle.read(length)
                    _put_part(offset, block)

                workers = min(int(max_workers), len(pending_parts))
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    for _ in pool.map(_upload_file_part, pending_parts):
                        pass
            else:
                for offset, length in pending_parts:
                    handle.seek(offset)
                    block = handle.read(length)
                    _put_part(offset, block)
        complete_body = json.dumps({"sha256": file_sha}, separators=(",", ":")).encode()
        return self._request_with_worker_header(
            "POST",
            f"/api/transfers/{quote(tid, safe='')}/complete",
            complete_body,
            "application/json",
            timeout=3600,
        )

    def heartbeat(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request(
            "POST",
            f"/api/cluster/workers/{quote(self.config.worker_id, safe='')}/heartbeat",
            payload,
        )

    def poll(self) -> list[dict[str, Any]]:
        result = self.request(
            "POST",
            f"/api/cluster/workers/{quote(self.config.worker_id, safe='')}/commands/poll",
            {},
        )
        return result.get("commands", [])

    def ack(self, command_id: str, status: str, result: dict | None = None, error: str = ""):
        return self.request(
            "POST",
            f"/api/cluster/workers/{quote(self.config.worker_id, safe='')}/commands/{quote(command_id, safe='')}/ack",
            {"status": status, "result": result or {}, "error": error},
        )

    def adb_proxy_pair_code(
        self, source_worker_id: str, access_token: str
    ) -> str:
        result = self.request(
            "POST",
            f"/api/cluster/workers/{quote(self.config.worker_id, safe='')}/adb-proxy/pair-code",
            {
                "source_worker_id": source_worker_id,
                "access_token": access_token,
            },
        )
        pair_code = str(result.get("access_token") or "")
        if not pair_code:
            raise RuntimeError("Controller未返回ADB Proxy配对凭据")
        return pair_code

    MAX_JOB_EVENTS_PER_BATCH = 200
    MAX_COMMAND_EVENTS_PER_BATCH = 100

    def events(self, job_id: str, attempt_id: str, events: list[dict[str, Any]]):
        if not events:
            return {"success": True, "inserted": 0}
        path = f"/api/cluster/jobs/{quote(job_id, safe='')}/events"
        # Controller 限制单批最多 200 条事件；超限时按 200 条分片上报，
        # 避免整批 422 导致 Worker offset 卡死丢尾。
        total_inserted = 0
        last_result: dict[str, Any] = {"success": True, "inserted": 0}
        for start in range(0, len(events), self.MAX_JOB_EVENTS_PER_BATCH):
            chunk = events[start:start + self.MAX_JOB_EVENTS_PER_BATCH]
            body = {"attempt_id": attempt_id, "events": chunk}
            # 事件接口还会校验令牌绑定的 Worker ID。
            last_result = self._request_with_worker_header(
                "POST", path, json.dumps(body, separators=(",", ":")).encode(),
                "application/json",
            )
            if isinstance(last_result, dict) and isinstance(last_result.get("inserted"), int):
                total_inserted += last_result["inserted"]
        if isinstance(last_result, dict) and len(events) > self.MAX_JOB_EVENTS_PER_BATCH:
            return {**last_result, "inserted": total_inserted}
        return last_result

    def command_events(self, command_id: str, events: list[dict[str, Any]], timeout: int = 5):
        """命令过程日志上报（烧写等长长命令的实时输出通道）。

        timeout 默认压到 5s：调用方是后台 uploader 线程，失败由其退避重试，
        不需要 60s 的长超时占用连接。
        """
        if not events:
            return {"success": True, "inserted": 0}
        path = f"/api/cluster/workers/{quote(self.config.worker_id, safe='')}/commands/{quote(command_id, safe='')}/events"
        total_inserted = 0
        last_result: dict[str, Any] = {"success": True, "inserted": 0}
        for start in range(0, len(events), self.MAX_COMMAND_EVENTS_PER_BATCH):
            chunk = events[start:start + self.MAX_COMMAND_EVENTS_PER_BATCH]
            body = {"events": chunk}
            last_result = self._request_with_worker_header(
                "POST", path, json.dumps(body, separators=(",", ":")).encode(),
                "application/json", timeout=timeout,
            )
            if isinstance(last_result, dict) and isinstance(last_result.get("inserted"), int):
                total_inserted += last_result["inserted"]
        if isinstance(last_result, dict) and len(events) > self.MAX_COMMAND_EVENTS_PER_BATCH:
            return {**last_result, "inserted": total_inserted}
        return last_result

    def upload_artifact(self, job_id: str, attempt_id: str, path, artifact_type: str = "file"):
        path = Path(path)
        chunk_size = 4 * 1024 * 1024
        size = path.stat().st_size
        digest = hashlib.sha256()
        with path.open("rb") as source:
            while block := source.read(chunk_size):
                digest.update(block)
        chunk_count = max(1, math.ceil(size / chunk_size))
        init_body = json.dumps({
            "attempt_id": attempt_id,
            "filename": path.name,
            "artifact_type": artifact_type,
            "size_bytes": size,
            "sha256": digest.hexdigest(),
            "chunk_size": chunk_size,
            "chunk_count": chunk_count,
        }, separators=(",", ":")).encode()
        base = f"/api/cluster/jobs/{quote(job_id, safe='')}/artifacts/uploads"
        initialized = self._request_with_worker_header(
            "POST", base, init_body, "application/json"
        )
        upload = initialized["upload"]
        uploaded = set(initialized.get("uploaded_chunks", []))
        if upload.get("status") != "completed":
            with path.open("rb") as source:
                for index in range(chunk_count):
                    block = source.read(chunk_size)
                    if index in uploaded:
                        continue
                    block_digest = hashlib.sha256(block).hexdigest()
                    self._request_with_worker_header(
                        "PUT",
                        f"{base}/{quote(upload['id'], safe='')}/chunks/{index}",
                        block,
                        "application/octet-stream",
                        timeout=300,
                        extra_headers={"X-Chunk-SHA256": block_digest},
                    )
        complete = json.dumps({"chunk_count": chunk_count}, separators=(",", ":")).encode()
        return self._request_with_worker_header(
            "POST", f"{base}/{quote(upload['id'], safe='')}/complete", complete,
            "application/json", timeout=3600,
        )

    def upload_transfer(
        self,
        transfer_id: str,
        path,
        chunk_size: int = 8 * 1024 * 1024,
        filename: str = "",
        source=None,
    ):
        path = Path(path)
        resolved_name = filename or path.name
        session = self.upload_unified(
            path,
            chunk_size=chunk_size,
            filename=resolved_name,
            source=source,
        )
        payload = json.dumps({
            "filename": resolved_name,
            "size_bytes": int(session["size_bytes"]),
            "sha256": str(session["sha256"]),
            "unified_transfer_id": str(session["transfer_id"]),
        }, separators=(",", ":")).encode()
        return self._request_with_worker_header(
            "POST",
            f"/api/cluster/transfers/{quote(transfer_id, safe='')}/complete",
            payload,
            "application/json",
        )

    def _request_with_worker_header(
        self,
        method: str,
        path: str,
        body,
        content_type: str,
        timeout: int = 60,
        extra_headers: dict[str, str] | None = None,
    ):
        headers = {
            **self._headers(),
            "X-GMS-Worker-ID": self.config.worker_id,
            "Content-Type": content_type,
            **(extra_headers or {}),
        }
        request = urllib.request.Request(
            f"{self.config.controller_url}{path}", data=body, method=method,
            headers=headers,
        )
        return self._read_json(request, timeout)
