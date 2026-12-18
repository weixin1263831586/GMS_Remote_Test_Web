from __future__ import annotations

import contextlib
import hashlib
import json
import math
import ssl
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import quote

from foundation.outbound import (
    UnsafeOutboundURL,
    open_outbound,
    resolve_outbound_target,
    same_http_origin,
    url_hostname,
)

from .config import WorkerConfig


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

    def download(self, path: str, destination: Path, max_bytes: int | None = None) -> str:
        import hashlib

        request = urllib.request.Request(
            f"{self.config.controller_url}{path}", headers=self._headers()
        )
        # 边下边限并单趟计算 SHA-256：半可信 Controller 返回超大响应时在写盘过程中截断，
        # 同时省去烧写前对数 GB 镜像的二次全盘回读哈希。
        written = 0
        digest = hashlib.sha256()
        with self._open(request, timeout=3600) as response, destination.open("wb") as output:
            while block := response.read(4 * 1024 * 1024):
                written += len(block)
                if max_bytes is not None and written > max_bytes:
                    raise ValueError(f"download exceeds {max_bytes} bytes limit")
                digest.update(block)
                output.write(block)
        return digest.hexdigest()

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

    def events(self, job_id: str, attempt_id: str, events: list[dict[str, Any]]):
        path = f"/api/cluster/jobs/{quote(job_id, safe='')}/events"
        body = {"attempt_id": attempt_id, "events": events}
        # 事件接口还会校验令牌绑定的 Worker ID。
        return self._request_with_worker_header("POST", path, json.dumps(body, separators=(",", ":")).encode(),
                                                "application/json")

    def command_events(self, command_id: str, events: list[dict[str, Any]], timeout: int = 5):
        """命令过程日志上报（烧写等长长命令的实时输出通道）。

        timeout 默认压到 5s：调用方是后台 uploader 线程，失败由其退避重试，
        不需要 60s 的长超时占用连接。
        """
        path = f"/api/cluster/workers/{quote(self.config.worker_id, safe='')}/commands/{quote(command_id, safe='')}/events"
        body = {"events": events}
        return self._request_with_worker_header("POST", path, json.dumps(body, separators=(",", ":")).encode(),
                                                "application/json", timeout=timeout)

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
        chunk_size: int = 4 * 1024 * 1024,
        filename: str = "",
        source=None,
    ):
        digest = hashlib.sha256()
        size = 0
        count = 0
        source_context = (
            contextlib.nullcontext(source) if source is not None
            else path.open("rb")
        )
        with source_context as source_handle:
            while True:
                block = source_handle.read(chunk_size)
                if not block:
                    break
                digest.update(block)
                size += len(block)
                endpoint = f"/api/cluster/transfers/{quote(transfer_id, safe='')}/chunks/{count}"
                self._request_with_worker_header("PUT", endpoint, block, "application/octet-stream")
                count += 1
        if count == 0:
            # 传输协议不接受空分块，因此明确拒绝空文件。
            raise ValueError("cannot upload an empty transfer")
        payload = json.dumps({"filename": filename or path.name, "size_bytes": size,
                              "sha256": digest.hexdigest(), "chunk_count": count},
                             separators=(",", ":")).encode()
        return self._request_with_worker_header("POST",
            f"/api/cluster/transfers/{quote(transfer_id, safe='')}/complete", payload, "application/json")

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
