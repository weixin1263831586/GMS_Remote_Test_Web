"""Fetch issue and attachment evidence using the owner-scoped service contracts."""

from __future__ import annotations

import asyncio
import functools
import hashlib
import io
import json
import logging
import os
import re
import secrets
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import aiohttp

from foundation.config.paths import sanitize_owner_id
from foundation.config.private import write_atomic_bytes
from foundation.net.outbound_aiohttp import create_async_http_session
from foundation.observability.log_setup import call_in_context
from foundation.observability.timestamps import utc_iso
from foundation.task_runtime.tasks import start_background_task

from . import refresh as _refresh
from . import service as _evidence
from .archives import extract_system_archive_text, extract_zip_derived_text
from .derivation_reuse import DERIVED_KINDS, reuse_derivation
from .images import extract_image_ocr_text
from .service import (
    ANALYZABLE_KINDS,
    ATTACHMENT_CONNECT_TIMEOUT_SECONDS,
    ATTACHMENT_READ_TIMEOUT_SECONDS,
    DERIVE_CONCURRENCY,
    DERIVED_TEXT_MAX_CHARS,
    DOWNLOAD_POLICIES,
    MAX_ATTACHMENT_BYTES,
    MAX_REDIRECTS,
    SNAPSHOT_ISSUE_TIMEOUT_SECONDS,
    EvidenceAuthError,
    EvidenceError,
    EvidenceNotFoundError,
    EvidencePermissionError,
    _attachment_path_ok,
    _classify_attachment,
    _OwnerCredentials,
    _same_origin,
    owner_evidence_store,
)
from .store import EVIDENCE_SNAPSHOT, EvidenceStore
from .text import derive_text_file


logger = logging.getLogger(__name__)


async def _settle_tasks(*tasks: asyncio.Future) -> None:
    """Join tasks even if the caller is cancelled again during cleanup."""
    waiter = asyncio.gather(*tasks, return_exceptions=True)
    cancelled = False
    while not waiter.done():
        try:
            await asyncio.shield(waiter)
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError


async def _disk_operation(operation, *args):
    """Finish an in-flight thread operation before its file can be closed.

    Returns the operation's result. An executor Future is not independently
    cancelled by shutdown's all_tasks() sweep, so the call is shielded until
    the real thread operation finishes; a caller that is cancelled still waits
    for the worker to settle and only then sees ``CancelledError``, which keeps
    a background thread from publishing or deleting files behind its back.
    """
    task = asyncio.get_running_loop().run_in_executor(None, call_in_context(operation, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await _settle_tasks(task)
        raise


# -------------------------------------------------------------- fetch engine

class EvidenceFetcher:
    """对一个 issue 执行一次完整证据抓取并写入 owner evidence store。"""

    def __init__(self, owner_id: str, store: EvidenceStore | None = None, *, actor_id: str = ""):
        self.owner_id = str(owner_id)
        # Acting principal for this fetch; a scheduled refetch declares itself.
        self.actor_id = str(actor_id or "").strip()
        self.store = store or owner_evidence_store(owner_id)
        # 下载阶段收集、统一在派生阶段并发执行的作业（image/archive）。
        self._pending_derive: list[dict[str, Any]] = []

    # ------------------------------------------------------------- public API

    def create_snapshot(self, issue_id: int, download: str = "none") -> dict[str, Any]:
        if download not in DOWNLOAD_POLICIES:
            raise EvidenceError(f"download 策略必须是 {DOWNLOAD_POLICIES} 之一", status_code=422)
        return self.store.create_snapshot(
            issue_id=int(issue_id), download_policy=download, actor_id=self.actor_id,
        )

    async def probe_issue(self, issue_id: int) -> None:
        """Validate that the configured identity can read this issue, without storing it."""

        base_url = _evidence.preflight_owner_fetch(self.owner_id)
        credentials = _evidence.load_owner_credentials(self.owner_id)
        raw_bytes, _content_type = await self._fetch_issue_json(
            base_url, int(issue_id), credentials
        )
        try:
            issue = json.loads(raw_bytes.decode("utf-8")).get("issue")
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError) as exc:
            raise EvidenceError("Redmine 返回了非 JSON 响应", status_code=502) from exc
        if not isinstance(issue, dict) or int(issue.get("id") or 0) != int(issue_id):
            raise EvidenceError("Redmine 响应缺少匹配的 issue.id", status_code=502)

    async def snapshot_matches_source(self, snapshot: dict[str, Any], base_url: str) -> bool:
        """Verify the retained snapshot against the current Redmine identity."""
        source = (snapshot.get("manifest") or {}).get("redmine_source")
        if source != hashlib.sha256(base_url.encode()).hexdigest():
            return False
        credentials = _evidence.load_owner_credentials(self.owner_id)
        if not credentials.headers():
            raise EvidenceAuthError("当前 owner 账号未配置 Redmine 凭据")
        raw, _ = await self._fetch_issue_json(base_url, int(snapshot["issue_id"]), credentials)
        return hashlib.sha256(raw).hexdigest() == snapshot.get("content_sha256")

    async def run(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        issue_id = int(snapshot["issue_id"])
        snapshot_id = str(snapshot["snapshot_id"])
        credentials = _evidence.load_owner_credentials(self.owner_id)
        base_url = _evidence.owner_base_url(self.owner_id)
        if not base_url:
            self._fail(
                snapshot_id,
                issue_id,
                "redmine.base_url 未配置；请在 Web UI『设置』页配置 Redmine 地址后再抓取证据",
            )
            raise EvidenceError(
                "Redmine base_url 未配置；请在 Web UI『设置』页配置 Redmine 地址",
                status_code=409,
            )
        if not credentials.headers():
            # 错误必须自带修复路径。agent 与 enroll
            # 账号共享 owner 存储，人在 Web UI 为该账号配置即可解除阻断。
            self._fail(
                snapshot_id,
                issue_id,
                "owner 账号未配置 Redmine 凭据；请由 enroll 该 agent 的账号在 Web UI『设置』页"
                "配置用户名/密码或 API Key（agent 与该账号共享 owner 存储），"
                "或由该账号调用 POST /api/redmine-agent/config/credentials；"
                "配置后可用 gms-rt-redmine-credentials-status 验证",
            )
            raise EvidenceAuthError(
                "owner 账号未配置 Redmine 凭据；请由 enroll 该 agent 的账号在 Web UI『设置』页"
                "配置凭据（或调用 POST /api/redmine-agent/config/credentials），"
                "再用 gms-rt-redmine-credentials-status 验证"
            )

        self.store.update_snapshot(snapshot_id, status="fetching")
        errors: list[dict[str, str]] = []
        try:
            raw_bytes, detected_type = await self._fetch_issue_json(
                base_url, issue_id, credentials
            )
        except EvidenceError as exc:
            self._fail(snapshot_id, issue_id, str(exc))
            raise

        snapshot_dir = self.store.snapshot_dir(snapshot)
        issue_rel_path = f"{issue_id}/{snapshot_id}/issue.json"
        try:
            self._atomic_write(self.store.resolve_internal(issue_rel_path), raw_bytes)
        except OSError as exc:
            self._fail(snapshot_id, issue_id, f"写入 issue.json 失败: {exc}")
            raise EvidenceError("保存原始 JSON 失败", status_code=500) from exc

        try:
            document = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._fail(snapshot_id, issue_id, f"响应不是合法 JSON: {exc}")
            raise EvidenceError("Redmine 返回了非 JSON 响应", status_code=502) from exc

        issue = document.get("issue")
        if not isinstance(issue, dict) or int(issue.get("id") or 0) != issue_id:
            self._fail(snapshot_id, issue_id, "响应缺少匹配的 issue.id")
            raise EvidenceError("Redmine 响应缺少匹配的 issue.id", status_code=502)

        manifest = self._build_manifest(issue_id, document, detected_type)
        manifest["redmine_source"] = hashlib.sha256(base_url.encode()).hexdigest()
        journals = manifest["journals"]
        attachments = manifest["attachments"]
        if manifest.get("content_type_warning"):
            errors.append({"stage": "issue", "message": manifest["content_type_warning"]})

        self.store.update_snapshot(
            snapshot_id,
            status="downloading",
            source_updated_on=str(issue.get("updated_on") or ""),
            fetched_at=utc_iso(),
            raw_json_path=issue_rel_path,
            content_sha256=hashlib.sha256(raw_bytes).hexdigest(),
            manifest_json=manifest,
            journal_count=len(journals),
            attachment_count=len(attachments),
        )
        for attachment in attachments:
            self.store.create_artifact(
                snapshot_id=snapshot_id,
                attachment_id=str(attachment.get("id") or ""),
                filename=str(attachment.get("filename") or ""),
                original_filename=str(attachment.get("original_filename") or ""),
                content_type=str(attachment.get("content_type") or ""),
                kind=str(attachment.get("kind") or "unknown"),
                declared_size=int(attachment.get("filesize") or 0),
            )

        downloaded = 0
        policy = str(snapshot.get("download_policy") or "none")
        if policy != "none" and attachments:
            credentials_headers = credentials.headers()
            async with create_async_http_session(
                timeout=aiohttp.ClientTimeout(
                    total=None,
                    connect=ATTACHMENT_CONNECT_TIMEOUT_SECONDS,
                    sock_read=ATTACHMENT_READ_TIMEOUT_SECONDS,
                ),
            ) as session:
                for attachment in attachments:
                    artifact = self._artifact_for(snapshot_id, str(attachment.get("id") or ""))
                    if artifact is None:
                        continue
                    if policy == "analyzable" and attachment.get("kind") not in ANALYZABLE_KINDS:
                        self.store.update_artifact(
                            artifact["artifact_id"], status="rejected",
                            error="download=analyzable 不覆盖该类型",
                        )
                        continue
                    try:
                        _spent, inline_derive_error = await self._download_attachment(
                            session, base_url, attachment,
                            credentials_headers, artifact, snapshot_dir,
                            issue_id=issue_id,
                        )
                    except EvidenceError as exc:
                        self.store.update_artifact(
                            artifact["artifact_id"], status="failed", error=str(exc)
                        )
                        errors.append({
                            "stage": "download",
                            "message": f"attachment {attachment.get('id')}: {exc}",
                        })
                        continue
                    except Exception as exc:  # 网络/文件系统异常统一降级
                        self.store.update_artifact(
                            artifact["artifact_id"], status="failed",
                            error=f"下载异常: {type(exc).__name__}",
                        )
                        errors.append({
                            "stage": "download",
                            "message": f"attachment {attachment.get('id')}: {type(exc).__name__}",
                        })
                        continue
                    downloaded += 1
                    if inline_derive_error:
                        errors.append({
                            "stage": "derive",
                            "message": (
                                f"attachment {attachment.get('id')}: {inline_derive_error}"
                            ),
                        })

        # 派生阶段与下载解耦：OCR/压缩包索引并发执行，失败/索引不全只
        # 记 derive 阶段错误与 artifact.derived_status，不把原件 ready
        # 降级成 partial。
        errors.extend(await self._run_derivation())
        final_status = (
            "partial"
            if any(str(item.get("stage")) == "download" for item in errors)
            else "ready"
        )
        self.store.update_snapshot(
            snapshot_id,
            status=final_status,
            downloaded_count=downloaded,
            error_json=errors,
        )
        return self.store.get_snapshot(snapshot_id) or {"snapshot_id": snapshot_id}

    # ------------------------------------------------------------ issue fetch

    async def _fetch_issue_json(
        self, base_url: str, issue_id: int, credentials: _OwnerCredentials
    ) -> tuple[bytes, str]:
        url = (
            f"{base_url}/issues/{issue_id}.json"
            "?include=journals,attachments,relations,children"
        )
        headers = credentials.headers()
        headers["Accept"] = "application/json"
        headers.setdefault("User-Agent", "GMS Remote Test/1.0")
        timeout = aiohttp.ClientTimeout(total=SNAPSHOT_ISSUE_TIMEOUT_SECONDS)
        try:
            async with create_async_http_session(timeout=timeout) as session, session.get(
                url, headers=headers, allow_redirects=False
            ) as response:
                return await self._read_issue_response(response)
        except aiohttp.ClientError as exc:
            # 连接失败/超时/断流必须进入 failed 终态（issue 本体
            # 失败必须显式报告），不能让快照永久停在 fetching。
            raise EvidenceError(
                f"Redmine 网络请求失败: {type(exc).__name__}", status_code=502
            ) from exc
        except asyncio.TimeoutError as exc:
            raise EvidenceError(
                f"Redmine 请求超时 ({SNAPSHOT_ISSUE_TIMEOUT_SECONDS}s)", status_code=504
            ) from exc

    async def _read_issue_response(
        self, response: aiohttp.ClientResponse
    ) -> tuple[bytes, str]:
        body = await response.read()
        content_type = str(response.headers.get("Content-Type") or "")
        if response.status in (301, 302, 303, 307, 308):
            raise EvidenceError("Redmine issue 接口发生重定向（登录页？）", status_code=502)
        if response.status in (401,):
            raise EvidenceAuthError("Redmine 拒绝了当前凭据 (401)")
        if response.status == 403:
            raise EvidencePermissionError("当前 Redmine 身份无权读取该 issue (403)")
        if response.status == 404:
            raise EvidenceNotFoundError("Redmine issue 不存在或不可见 (404)")
        if response.status >= 400:
            raise EvidenceError(f"Redmine 返回 HTTP {response.status}", status_code=502)
        if "html" in content_type.lower():
            raise EvidenceAuthError("Redmine 返回了登录 HTML 而不是 JSON")
        if "json" not in content_type.lower() and content_type:
            logger.warning("Redmine issue 响应 Content-Type 异常: %s", content_type)
        return body, content_type

    # --------------------------------------------------------- attachment dl

    async def _download_attachment(
        self,
        session: aiohttp.ClientSession,
        base_url: str,
        attachment: dict[str, Any],
        headers: dict[str, str],
        artifact: dict[str, Any],
        snapshot_dir: Path,
        *,
        issue_id: int,
    ) -> tuple[int, str]:
        """下载附件原件并登记派生作业；返回 ``(字节数, 内联派生错误)``。

        原件字节完整落盘即 ready；image/archive 的文本派生延迟到
        ``_run_derivation`` 并发执行，text/log 的转码很轻、仍内联完成。

        同一 owner 的同一 issue 已有完整快照时，本快照仍会写入自己独立的
        原件副本，但可以只做条件请求：仅当服务器对这一 URL 明确返回 304
        （针对已存强校验器）才复用本地字节，且复用前后都按 SHA-256 与字节
        数核对；其余情况一律重新下载，绝不拿旧字节顶替。
        """
        artifact_id = str(artifact["artifact_id"])
        evidence_root = self.store.evidence_dir.resolve()
        # snapshot_dir = evidence/<issue>/<snapshot>；转换成 evidence 根相对路径
        snapshot_rel = snapshot_dir.resolve().relative_to(evidence_root).as_posix()
        raw_url = str(attachment.get("content_url") or "")
        if not raw_url:
            raw_url = f"{base_url}/attachments/download/{attachment.get('id')}"
        if raw_url.startswith("/"):
            raw_url = urljoin(base_url + "/", raw_url)
        url = raw_url
        redirects = 0
        from ..utils import sanitize_attachment_filename

        safe_name = sanitize_attachment_filename(
            str(attachment.get("filename") or f"attachment_{attachment.get('id')}")
        )
        # stored_path 是 evidence 根下的相对路径：issue/<snapshot>/attachments/<artifact>/<name>
        target_rel = f"{snapshot_rel}/attachments/{artifact_id}/{safe_name}"
        absolute = self.store.resolve_internal(target_rel)
        declared = int(attachment.get("filesize") or 0)
        # 磁盘预算：声明大小即超限时直接拒绝，避免
        # 先落盘后发现的磁盘浪费；声明缺失/虚报由下载流内第二道防线兜底。
        if declared > MAX_ATTACHMENT_BYTES:
            raise EvidenceError(
                f"附件声明 {declared} 字节，超出 {MAX_ATTACHMENT_BYTES} 字节预算，未下载"
            )
        try:
            # 候选筛选只读 sidecar 与列元数据。阻塞 I/O 仍放进工作线程，
            # 与下载路径上的其它磁盘操作保持一致。
            retained = await asyncio.to_thread(
                self._retained_original,
                issue_id=issue_id,
                snapshot_id=str(artifact.get("snapshot_id") or ""),
                attachment=attachment,
                url=url,
                base_url=base_url,
            )
        except Exception as exc:  # 复用记账不得阻断下载
            logger.warning(
                "Retained attachment lookup failed for %s: %s",
                attachment.get("id"), type(exc).__name__,
            )
            retained = None
        digest = hashlib.sha256()
        size = 0
        header = b""
        etag = ""
        retained_sha256 = ""
        # 条件复用只对发起请求的那个 URL 成立：重定向改写目标后，保留字节
        # 不再对应该 URL，必须回到无条件完整下载。同理，304 缺少同一个强
        # 校验器回执、或本地原件未通过核验时，只允许一次无条件重试；服务器
        # 仍答 304 就报错，绝不回退到旧字节。
        conditional = retained is not None
        retried = False
        while True:
            parsed = urlparse(url)
            if parsed.scheme not in {"http", "https"}:
                raise EvidenceError("附件 URL 协议不被允许")
            if not _same_origin(url, base_url):
                raise EvidenceError("附件 URL 跳出了配置的 Redmine origin")
            if not _attachment_path_ok(url):
                raise EvidenceError("附件 URL 路径不是 Redmine attachment/download")
            self.store.update_artifact(artifact_id, status="downloading")
            # 条件头只在这一 URL 已通过同源/路径校验后附加：校验器是从这个
            # 确切 URI 的字节里学到的，不能在别的目标上重放。
            request_headers = headers
            if conditional and retained is not None:
                request_headers = {**headers, "If-None-Match": str(retained["etag"])}
            async with session.get(
                url, headers=request_headers, allow_redirects=False
            ) as response:
                if response.status in (301, 302, 303, 307, 308):
                    location = response.headers.get("Location") or ""
                    if not location:
                        raise EvidenceError("附件重定向缺少 Location")
                    url = urljoin(url, location)
                    redirects += 1
                    if redirects > MAX_REDIRECTS:
                        raise EvidenceError("附件重定向次数超限")
                    conditional = False
                    continue
                if response.status == 304:
                    # If-None-Match 按弱比较求值，304 本身不证明服务器匹配的
                    # 是哪个表示：只有回执中同一个强校验器才允许跳过响应体。
                    if conditional and retained is not None and _refresh.confirms_not_modified(
                        retained["etag"], response.headers.get("ETag")
                    ):
                        materialized = await self._materialize_retained(
                            retained, absolute
                        )
                        if materialized is not None:
                            size, header, retained_sha256 = materialized
                            etag = str(retained["etag"])
                            break
                    if retried:
                        raise EvidenceError(
                            "附件下载返回 304，但本地原件不可用；请确认 Redmine 站点配置"
                        )
                    # 本地原件缺失/损坏/已被保留策略回收：无条件重试一次。
                    conditional = False
                    retried = True
                    continue
                if response.status in (401,):
                    raise EvidenceAuthError("附件下载被拒 (401)")
                if response.status == 404:
                    raise EvidenceNotFoundError("附件不存在 (404)")
                if response.status >= 400:
                    raise EvidenceError(f"附件下载 HTTP {response.status}")
                if response.status != 200 or response.headers.get("Content-Range"):
                    # 完整附件只接受 200 全量响应。本链路从不发送 Range，因此
                    # 206/Content-Range（历史升级或中间代理遗留的分段应答）
                    # 携带的是部分字节：把它登记为 ready 原件等于把截断证据
                    # 冒充完整证据，直接拒绝而不是保存。
                    raise EvidenceError(
                        f"附件下载返回不完整响应 (HTTP {response.status})，拒绝保存"
                    )
                declared = int(attachment.get("filesize") or 0)
                etag = str(response.headers.get("ETag") or "")
                # 流式落盘：256MiB 级附件不再整包驻留内存，边收边写临时
                # 文件并滚动 SHA-256，完成后原子重命名；任何失败（含取消）
                # 都删除半成品，绝不留下截断的原件。
                # 磁盘写入/flush/fsync 全部在下载工作线程执行（阻塞 I/O
                # 不得进事件循环——慢盘会让其它用户的请求卡住）：
                # 网络块经内存队列喂给写盘线程，主协程只做
                # 网络读与背压等待。
                absolute.parent.mkdir(parents=True, exist_ok=True)
                temporary = absolute.with_name(
                    f".{absolute.name}.{secrets.token_hex(8)}.part"
                )
                try:
                    size, header = await self._stream_to_disk(
                        response, temporary, digest
                    )
                    temporary.replace(absolute)
                except BaseException:
                    await _disk_operation(temporary.unlink, True)
                    raise
                break

        detected_type = ""
        if header[:3] == b"\xff\xd8\xff":
            detected_type = "image/jpeg"
        elif header[:8] == b"\x89PNG\r\n\x1a\n":
            detected_type = "image/png"
        elif header[:6] in (b"GIF87a", b"GIF89a"):
            detected_type = "image/gif"
        elif header[:2] == b"PK":
            detected_type = "application/zip"
        elif header[:4] == b"%PDF":
            detected_type = "application/pdf"

        sha256 = retained_sha256 or digest.hexdigest()
        derived_rel = ""
        derived_error = ""
        derived_status = ""
        derived_budget = 0
        kind = str(artifact.get("kind") or "unknown")
        # 派生是原件字节的纯函数：同一 owner 的其它终态快照已按这个摘要
        # 派生出文本时，本快照发布自己的独立副本，不再重复转码/OCR/解包。
        # 复用只按内容寻址，跨快照读一次即停止，源快照被回收后副本仍可用。
        reused = None
        if kind in DERIVED_KINDS:
            reused = await asyncio.to_thread(
                reuse_derivation,
                self.store,
                artifact_id=artifact_id,
                snapshot_rel=snapshot_rel,
                issue_id=issue_id,
                attachment_id=str(attachment.get("id") or ""),
                sha256=sha256,
                exclude_snapshot_id=str(artifact.get("snapshot_id") or ""),
            )
        if reused is not None:
            derived_rel, derived_status, derived_error, derived_budget = reused
        elif kind in {"text", "log"}:
            derived_rel, derived_error = await asyncio.to_thread(
                derive_text_file, self.store, artifact_id, snapshot_rel, absolute,
            )
            derived_status = "missing" if derived_error else ("ready" if derived_rel else "")
        elif kind == "image":
            # 截图/图片附件 OCR 成可检索文本（best-effort），延迟到
            # 派生阶段并发执行；失败只影响 derived_status，不降级原件。
            self._pending_derive.append({
                "artifact_id": str(artifact["artifact_id"]),
                "attachment_id": str(attachment.get("id") or ""),
                "kind": kind,
                "snapshot_rel": snapshot_rel,
                "path": absolute,
            })
        elif kind == "archive":
            # 队列只保留元数据（磁盘路径/格式），不引用原始字节：压缩包
            # 可能很大，字节数组常驻待处理队列会随批量下载
            # 推高 Controller 内存峰值；派生 Worker 统一从磁盘原件读取。
            self._pending_derive.append({
                "artifact_id": str(artifact["artifact_id"]),
                "attachment_id": str(attachment.get("id") or ""),
                "kind": kind,
                "format": "zip" if header[:2] == b"PK" else "archive",
                "snapshot_rel": snapshot_rel,
                "path": absolute,
            })

        size_note = ""
        if declared and declared != size:
            size_note = f"声明 {declared} 字节，实际 {size} 字节"

        self.store.update_artifact(
            artifact_id,
            status="ready",
            size_bytes=size,
            sha256=sha256,
            stored_path=target_rel,
            derived_text_path=derived_rel,
            derived_status=derived_status,
            derived_budget=derived_budget,
            detected_content_type=detected_type,
            error="; ".join(part for part in (size_note, derived_error) if part),
        )
        await asyncio.to_thread(
            self._record_validator, snapshot_dir, artifact_id, url, etag, sha256, size,
        )
        if size_note:
            logger.info(
                "Redmine attachment %s 大小不一致: %s", attachment.get("id"), size_note
            )
        return size, derived_error

    # --------------------------------------------------- incremental refresh

    @staticmethod
    def _record_validator(
        snapshot_dir: Path,
        artifact_id: str,
        url: str,
        etag: str,
        sha256: str,
        size: int,
    ) -> None:
        """Persist (or clear) the revalidation sidecar for a stored original.

        A body without a strong validator leaves no sidecar: a stale record
        from an earlier fetch would otherwise describe bytes this request just
        replaced.
        """
        path = _refresh.validator_path(snapshot_dir, artifact_id)
        if _refresh.write_validator(
            path, url=url, etag=etag, sha256=sha256, size_bytes=size,
        ):
            return
        _refresh.clear_validator(path)

    def _retained_original(
        self,
        *,
        issue_id: int,
        snapshot_id: str,
        attachment: dict[str, Any],
        url: str,
        base_url: str,
    ) -> dict[str, Any] | None:
        """Pick a retained original that may answer a conditional request.

        Reuse is confined to the same owner's store (the store itself is
        per-owner), the same issue and the configured Redmine origin. The
        candidate must be a terminal, complete snapshot whose ready original
        carries a matching attachment identity, a sidecar bound to this exact
        effective request URI and digest, and a stored original that still
        exists at its recorded path. Eligibility here is metadata-only: the
        bytes are verified once, by the streamed copy that runs after a 304.
        Anything else leaves the caller with a normal full download.
        """
        source_fingerprint = hashlib.sha256(base_url.encode()).hexdigest()
        candidates = self.store.prior_ready_artifacts(
            issue_id=issue_id,
            attachment_id=str(attachment.get("id") or ""),
            exclude_snapshot_id=snapshot_id,
        )
        for candidate in candidates:
            if str(candidate.get("redmine_source") or "") != source_fingerprint:
                continue
            if not _refresh.identity_matches(candidate, attachment):
                continue
            stored_path = str(candidate.get("stored_path") or "")
            sha256 = str(candidate.get("sha256") or "")
            size_bytes = int(candidate.get("size_bytes") or 0)
            if not stored_path or not sha256 or size_bytes <= 0:
                continue
            try:
                source = self.store.resolve_internal(stored_path)
                record = _refresh.read_validator(
                    _refresh.validator_path(
                        self.store.snapshot_dir(candidate),
                        str(candidate.get("artifact_id") or ""),
                    )
                )
            except ValueError:
                continue
            if not _refresh.validator_allows_reuse(
                record, url=url, sha256=sha256, size_bytes=size_bytes,
            ):
                continue
            # 这里只做元数据与校验器资格判断，不预先整文件哈希：真正的字节
            # 核验在 304 之后的一次流式复制里完成，缺失/损坏的原件在那里
            # 触发无条件重试，重复读盘没有额外安全收益。
            return {
                "path": source,
                "etag": str(record["etag"]),
                "sha256": sha256,
                "size_bytes": size_bytes,
            }
        return None

    async def _materialize_retained(
        self, retained: dict[str, Any], absolute: Path,
    ) -> tuple[int, bytes, str] | None:
        """Write this snapshot's own copy of the revalidated original.

        The copy is streamed into a temporary file next to the target and
        atomically published only after SHA-256 and byte count match the
        retained identity, so a truncated or corrupted source can never become
        the snapshot's evidence. Returns ``None`` when the retained bytes no
        longer verify, letting the caller re-request the body once.

        Both disk stages run shielded through ``_disk_operation``: a cancelled
        fetch waits for the copy worker to settle and removes the ``.part``, so
        no background thread can publish the revalidated copy after the request
        it belongs to is gone.
        """
        absolute.parent.mkdir(parents=True, exist_ok=True)
        temporary = absolute.with_name(f".{absolute.name}.{secrets.token_hex(8)}.part")
        try:
            size, header, sha256 = await _disk_operation(
                functools.partial(
                    _refresh.copy_verified,
                    retained["path"],
                    temporary,
                    expected_size=int(retained["size_bytes"]),
                    expected_sha256=str(retained["sha256"]),
                    max_bytes=MAX_ATTACHMENT_BYTES,
                )
            )
            await _disk_operation(temporary.replace, absolute)
        except (OSError, ValueError) as exc:
            await _disk_operation(temporary.unlink, True)
            logger.info("Retained attachment could not be reused: %s", exc)
            return None
        except BaseException:
            await _disk_operation(temporary.unlink, True)
            raise
        return size, header, sha256

    async def _run_derivation(self) -> list[dict[str, str]]:
        """并发执行下载阶段登记的派生作业，返回 derive 阶段错误列表。

        语义（原件可用性与派生索引状态分离）：
        - 派生成功且索引完整 → derived_status=ready
        - 派生成功但索引不完整（zip 成员超限等 note）→ partial
        - 派生失败无文本（OCR 依赖缺失/超时、解包失败）→ missing
        - 派生正常执行但零文本（无文字截图）→ empty，非证据缺口
        不设超时跳过：宁可慢，也不让证据索引出现"跳过即完成"的假阳性
        （分析结论准确优先；并发上限 DERIVE_CONCURRENCY 控制总时长）。
        """
        jobs, self._pending_derive = self._pending_derive, []
        if not jobs:
            return []
        semaphore = asyncio.Semaphore(DERIVE_CONCURRENCY)

        async def _derive(job: dict[str, Any]) -> dict[str, str]:
            async with semaphore:
                try:
                    if job["kind"] == "image":
                        derived_rel, note = await asyncio.to_thread(
                            extract_image_ocr_text,
                            self.store, self._atomic_write,
                            job["artifact_id"], job["snapshot_rel"], job["path"],
                        )
                    elif job.get("format") == "zip":
                        # 磁盘原件上流式派生，连同解压一起放入工作线程，
                        # 不阻塞事件循环上的其他 HTTP 请求与任务。
                        derived_rel, note = await asyncio.to_thread(
                            extract_zip_derived_text,
                            self.store,
                            job["artifact_id"], job["snapshot_rel"], job["path"],
                        )
                    else:
                        derived_rel, note = await asyncio.to_thread(
                            extract_system_archive_text,
                            self.store,
                            job["artifact_id"], job["snapshot_rel"], job["path"],
                        )
                except Exception as exc:  # 派生器未捕获的异常也只记派生状态
                    derived_rel, note = "", f"派生异常: {type(exc).__name__}"
                existing = self.store.get_artifact(job["artifact_id"]) or {}
                retained_error = str(existing.get("error") or "")
                derived_status = _derivation_status(
                    derived_rel, note, retained_error, empty_status="empty",
                )
                merged_error = "; ".join(
                    part
                    for part in (retained_error, str(note or ""))
                    if part
                )
                self.store.update_artifact(
                    job["artifact_id"],
                    derived_text_path=derived_rel,
                    derived_status=derived_status,
                    derived_budget=DERIVED_TEXT_MAX_CHARS,
                    error=merged_error,
                )
                if derived_status in {"missing", "partial"}:
                    return {
                        "stage": "derive",
                        "message": f"attachment {job['attachment_id']}: {note}",
                    }
                return {}

        results = await asyncio.gather(*(_derive(job) for job in jobs))
        return [item for item in results if item]

    # ------------------------------------------------------------- normalize

    def _build_manifest(
        self, issue_id: int, document: dict[str, Any], content_type: str
    ) -> dict[str, Any]:
        issue = document.get("issue") or {}
        warnings = []
        if "json" not in content_type.lower():
            warnings.append(f"Content-Type 异常: {content_type}")
        journals = []
        for item in issue.get("journals") or []:
            if not isinstance(item, dict):
                continue
            user = item.get("user") or {}
            journals.append({
                "id": item.get("id"),
                "user_id": user.get("id"),
                "user_name": user.get("name") or "",
                "created_on": item.get("created_on") or "",
                "private_notes": bool(item.get("private_notes")),
                "notes": item.get("notes") or "",
                "details": [
                    {
                        "property": detail.get("property") or "",
                        "name": detail.get("name") or "",
                        "old_value": detail.get("old_value"),
                        "new_value": detail.get("new_value"),
                    }
                    for detail in (item.get("details") or [])
                    if isinstance(detail, dict)
                ],
            })
        journals.sort(key=lambda item: int(item.get("id") or 0))

        attachments = []
        for item in issue.get("attachments") or []:
            if not isinstance(item, dict):
                continue
            original_filename = str(item.get("filename") or "")
            from ..utils import sanitize_attachment_filename

            attachments.append({
                "id": item.get("id"),
                "filename": sanitize_attachment_filename(
                    original_filename, default=f"attachment_{item.get('id')}"
                ),
                "original_filename": original_filename,
                "filesize": int(item.get("filesize") or 0),
                "content_type": str(item.get("content_type") or ""),
                "content_url": str(item.get("content_url") or ""),
                "created_on": item.get("created_on") or "",
                "author_name": (item.get("author") or {}).get("name") or "",
                "kind": _classify_attachment(original_filename, str(item.get("content_type") or "")),
                "digest": item.get("digest") or "",
            })

        manifest = {
            "issue_id": issue_id,
            "subject": issue.get("subject") or "",
            "description": issue.get("description") or "",
            "status": (issue.get("status") or {}).get("name") if isinstance(issue.get("status"), dict) else "",
            "project": (issue.get("project") or {}).get("name") if isinstance(issue.get("project"), dict) else "",
            "tracker": (issue.get("tracker") or {}).get("name") if isinstance(issue.get("tracker"), dict) else "",
            "priority": (issue.get("priority") or {}).get("name") if isinstance(issue.get("priority"), dict) else "",
            "assigned_to": (issue.get("assigned_to") or {}).get("name") if isinstance(issue.get("assigned_to"), dict) else "",
            "created_on": issue.get("created_on") or "",
            "updated_on": issue.get("updated_on") or "",
            "journals": journals,
            "attachments": attachments,
            "relations": issue.get("relations") or [],
            "children": issue.get("children") or [],
            "fields": {
                key: value for key, value in issue.items()
                if key not in {
                    "journals", "attachments", "relations", "children",
                    "description", "subject",
                }
            },
        }
        if warnings:
            manifest["content_type_warning"] = "; ".join(warnings)
        return manifest

    def _artifact_for(self, snapshot_id: str, attachment_id: str) -> dict[str, Any] | None:
        for artifact in self.store.list_artifacts(snapshot_id):
            if str(artifact.get("attachment_id")) == str(attachment_id):
                return artifact
        return None

    def _fail(self, snapshot_id: str, issue_id: int, message: str) -> None:
        self.store.update_snapshot(
            snapshot_id,
            status="failed",
            error_json=[{"stage": "issue", "message": message}],
        )

    async def _stream_to_disk(
        self,
        response: aiohttp.ClientResponse,
        temporary: Path,
        digest: hashlib._Hash,
    ) -> tuple[int, bytes]:
        """把响应体流式写入临时文件，返回 ``(字节数, 头部 8 字节)``。

        读写管道：网络读在事件循环协程里执行（aiohttp 内容流不保证跨
        线程安全），磁盘 write/flush/fsync 在 executor 工作线程里执行——
        慢盘只拖慢本下载，不阻塞其它请求。
        有界队列提供自然背压：写盘慢
        时网络读随之暂停，不会把附件缓冲进内存。SHA-256 在读侧滚动
        计算，主协程在整段流水线期间可响应取消。
        """
        # maxsize 有界：工作线程写盘期间主协程在 put 上等待而非堆积。
        queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=2)
        size = 0
        header = b""

        async def _pump() -> None:
            nonlocal size, header
            async for chunk in response.content.iter_chunked(256 * 1024):
                size += len(chunk)
                if size > MAX_ATTACHMENT_BYTES:
                    # 下载流内第二道磁盘预算：虚报/缺失声明大小的响应在
                    # 落盘途中触顶即中止，.part 由调用方统一清理。
                    raise EvidenceError(
                        f"附件下载达到 {MAX_ATTACHMENT_BYTES} 字节预算，已中止"
                    )
                if len(header) < 8:
                    header = (header + chunk)[:8]
                digest.update(chunk)
                await queue.put(chunk)
            await queue.put(None)

        async def _drain() -> None:
            # The drain owns the file. Each disk operation, including close
            # (which may flush buffered bytes), finishes before releasing it.
            sink = open(temporary, "wb")  # noqa: SIM115 -- close must await the executor
            try:
                while True:
                    chunk = await queue.get()
                    if chunk is None:
                        break
                    await _disk_operation(sink.write, chunk)
                await _disk_operation(_flush_sync, sink)
            finally:
                await _disk_operation(sink.close)

        def _flush_sync(sink: io.BufferedWriter) -> None:
            sink.flush()
            os.fsync(sink.fileno())

        pump_task = asyncio.create_task(_pump())
        drain_task = asyncio.create_task(_drain())
        try:
            await asyncio.wait(
                {pump_task, drain_task}, return_when=asyncio.FIRST_EXCEPTION,
            )
            for task in (pump_task, drain_task):
                if task.done():
                    # result() preserves both exceptions and cancellation.
                    task.result()
        finally:
            # Both coroutines belong to this download, including on outer
            # cancellation. The drain joins any in-flight write/fsync before
            # closing its file; only then may the caller unlink the .part.
            for task in (pump_task, drain_task):
                if not task.done():
                    task.cancel()
            await _settle_tasks(pump_task, drain_task)
        return size, header

    @staticmethod
    def _atomic_write(path: Path, data: bytes) -> None:
        write_atomic_bytes(path, data)


_COVERAGE_GAP_MARKERS = ("未提取", "未计入索引", "索引不完整", "未覆盖")
# 旧部署/旧语义里"字符预算不足导致索引不全"的告警词：重建会用当前预算重跑
# 同一份字节并给出自己的结论，因此这些片段由新结论取代。
_BUDGET_VERDICT_MARKERS = ("超阈值", "上限", "超过阈值", "派生预算")
_BUDGET_NUMBER_RE = re.compile(r"(\d+)\s*字符(?:派生)?预算")


def _budget_note_is_superseded(part: str, current_budget: int) -> bool:
    """Whether one error part is a budget verdict the current rebuild re-decides.

    Only notes in the budget vocabulary (``超阈值``/``上限``/``超过阈值``/
    ``派生预算``) can be superseded, and only when they do not quote the
    current budget: a part that names today's budget describes today's own
    outcome, so keeping it is the honest reading even if the rerun reported
    nothing new. Every other note (a read-side member limit, an unsupported
    format, an unreadable member) states a gap this rebuild did not
    re-examine and is always retained.
    """
    if not any(marker in part for marker in _BUDGET_VERDICT_MARKERS):
        return False
    match = _BUDGET_NUMBER_RE.search(part)
    if match and int(match.group(1)) == int(current_budget):
        return False
    return True


def _retains_coverage_gap(error: str) -> bool:
    """Whether an error field still reports evidence the index does not cover.

    A derivation status is not decided by the newest run alone: a retained
    note about a skipped/unreadable member keeps the artifact out of ``ready``
    because nothing in a later run proves that gap closed. Completeness is only
    claimed when the text exists *and* no coverage gap remains recorded.
    """
    return any(
        marker in part
        for part in str(error or "").split("; ")
        if part
        for marker in _COVERAGE_GAP_MARKERS
    )


def _derivation_status(
    derived: str, note: str, retained_error: str, *, empty_status: str,
) -> str:
    """Status for one finished derivation from text, new note and retained gaps.

    ``empty_status`` is what the owning call site records when a derivation ran
    and produced no text (``empty`` for OCR/archives, "" for original UTF-8
    text that needs no derived copy).
    """
    if derived:
        return "partial" if note or _retains_coverage_gap(retained_error) else "ready"
    if note or _retains_coverage_gap(retained_error):
        return "missing"
    return empty_status


def repair_budget_indexes(store, snapshot):
    """Rebuild indexes whose recorded derivation predates the current budget.

    Older deployments capped the derived text at a much smaller character
    budget; rows derived under such a cap keep ``derived_status`` of
    ``partial``/``missing`` with a budget note. The rebuild is gated by the
    budget actually recorded on the row (``derived_budget``), not by the error
    text alone: search runs this on every query, so re-deriving a row that is
    already current would repeat the same full parse and reach no new state.
    A recorded ``0`` marks a pre-migration row and is rebuilt once.
    """
    repaired = False
    snapshot_id = snapshot["snapshot_id"]
    artifacts = store.list_artifacts(snapshot_id)
    # 内部路径同样用一次快照级读取，不逐附件开库；候选筛选只看
    # status/derived_status 与该行记录的实际派生预算。
    internal_paths = store._internal_artifact_paths(snapshot_id)
    for artifact in artifacts:
        error = str(artifact.get("error") or "")
        if (artifact.get("status") != "ready"
                or artifact.get("derived_status") not in {"partial", "missing"}):
            continue
        internals = internal_paths.get(str(artifact["artifact_id"])) or {}
        recorded_budget = int(internals.get("derived_budget") or 0)
        if recorded_budget == DERIVED_TEXT_MAX_CHARS:
            # 当前预算下已经得出结论：无论索引是否完整，重复解析都不会改变它。
            continue
        stored_path = str(internals.get("stored_path") or "")
        if not stored_path:
            continue
        try:
            source = store.resolve_internal(stored_path)
            # Stored paths are evidence-root-relative; resolve_internal does
            # not expose or permit files belonging to a different owner.
            relative = source.parent.parent.parent.relative_to(store.evidence_dir.resolve()).as_posix()
            if artifact["kind"] in {"text", "log"}:
                derived, note = derive_text_file(store, artifact["artifact_id"], relative, source)
            elif artifact["kind"] == "archive":
                with source.open("rb") as handle:
                    is_zip = handle.read(2) == b"PK"
                extract = extract_zip_derived_text if is_zip else extract_system_archive_text
                derived, note = extract(store, artifact["artifact_id"], relative, source)
            else:
                continue
        except (OSError, ValueError):
            continue
        preserved = [part for part in error.split("; ")
                     if part and not _budget_note_is_superseded(part, DERIVED_TEXT_MAX_CHARS)]
        kept_error = "; ".join(preserved)
        status = _derivation_status(
            derived, note, kept_error,
            empty_status="empty" if artifact["kind"] == "archive" else "",
        )
        store.update_artifact(
            artifact["artifact_id"], derived_text_path=derived, derived_status=status,
            derived_budget=DERIVED_TEXT_MAX_CHARS,
            error="; ".join([*preserved, *([note] if note else [])]),
        )
        repaired = True
    if repaired:
        current = store.get_snapshot(snapshot_id) or snapshot
        errors = [item for item in current.get("errors", []) if item.get("stage") != "derive"]
        errors.extend(
            {"stage": "derive", "message": f"attachment {item['attachment_id']}: {item.get('error') or '文本未完整提取'}"}
            for item in store.list_artifacts(snapshot_id)
            if item.get("derived_status") in {"partial", "missing"}
        )
        store.update_snapshot(snapshot_id, error_json=errors)


_BACKGROUND_TASKS: set[asyncio.Task] = set()

# 进程内活跃抓取（sanitize(owner_id), snapshot_id）：重启对账据此区分
# "仍在执行"与"无执行者的遗留中间态"。
_ACTIVE_FETCH_SNAPSHOTS: set[tuple[str, str]] = set()

# 抓取过程的中间态：进程意外退出后，处于这些状态的快照不会再有执行者。
# queued 也纳入对账：快照创建与后台任务启动之间存在窗口，进程在该窗口
# 退出会留下永远无人认领的 queued 记录。集合从共享生命周期契约派生。
INTERMEDIATE_FETCH_STATUSES = tuple(sorted(EVIDENCE_SNAPSHOT.resumable))


def reconcile_interrupted_fetches(root: Path | None = None) -> list[dict[str, str]]:
    """启动对账：把无活跃执行者的中间态快照推进到 ``interrupted`` 终态。

    Controller 重启后 asyncio 后台抓取任务不复存在，数据库里残留的
    queued/fetching/downloading 快照会让 wait_for_snapshot 与状态轮询
    永久等待。中断标记保留已下载的附件、issue.json 与派生结果（不删除
    任何证据），重试时重新发起抓取即可；活跃执行者存在的快照不做改动。
    """
    if root is None:
        from foundation.config import settings

        root = settings.data_root / "redmine" / "by_user"
    reconciled: list[dict[str, str]] = []
    root = Path(root)
    if not root.is_dir():
        return reconciled
    for owner_dir in sorted(root.iterdir()):
        # 只认已存在的 evidence 存储，绝不因对账创建新库。
        if not (owner_dir / "evidence.sqlite3").is_file():
            continue
        store = EvidenceStore(owner_dir)
        orphans = store.list_snapshots_by_status(set(INTERMEDIATE_FETCH_STATUSES))
        for snapshot in orphans:
            snapshot_id = str(snapshot.get("snapshot_id") or "")
            if (str(owner_dir.name), snapshot_id) in _ACTIVE_FETCH_SNAPSHOTS:
                continue
            store.update_snapshot(
                snapshot_id,
                status="interrupted",
                error_json=[
                    *(snapshot.get("errors") or []),
                    {
                        "stage": "fetch",
                        "message": (
                            "Controller 重启导致抓取中断；已下载附件与派生结果"
                            "已保留，可重新发起抓取"
                        ),
                    },
                ],
            )
            reconciled.append({"owner": str(owner_dir.name), "snapshot_id": snapshot_id})
    return reconciled


def start_evidence_fetch(owner_id: str, snapshot: dict[str, Any], *, actor_id: str = "") -> asyncio.Task:
    """启动受控后台抓取任务（Controller 生命周期内跟踪）。"""
    fetcher = EvidenceFetcher(owner_id, actor_id=actor_id)
    # 活跃登记：重启对账据此识别"有执行者"的中间态，不做中断标记。
    active_key = (sanitize_owner_id(owner_id), str(snapshot.get("snapshot_id") or ""))
    _ACTIVE_FETCH_SNAPSHOTS.add(active_key)

    async def _runner() -> None:
        try:
            await fetcher.run(snapshot)
        except EvidenceError as exc:
            logger.warning(
                "Redmine evidence fetch failed (issue=%s): %s",
                snapshot.get("issue_id"), exc,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # 后台任务不得向上抛出
            logger.exception("Redmine evidence fetch crashed: %s", exc)
            # 未预期异常也必须把快照推进到 failed 终态，绝不留在 fetching。
            try:
                fetcher.store.update_snapshot(
                    str(snapshot.get("snapshot_id") or ""),
                    status="failed",
                    error_json=[{
                        "stage": "issue",
                        "message": f"抓取任务异常终止: {type(exc).__name__}",
                    }],
                )
            except Exception:  # pragma: no cover - 存储层已不可用时只记日志
                logger.exception(
                    "Failed to mark evidence snapshot %s as failed",
                    snapshot.get("snapshot_id"),
                )

    def _forget(done_task: asyncio.Task) -> None:
        _BACKGROUND_TASKS.discard(done_task)
        _ACTIVE_FETCH_SNAPSHOTS.discard(active_key)

    task = start_background_task(
        _runner(),
        name="redmine-evidence-fetch",
        logger=logger,
        on_done=_forget,
    )
    _BACKGROUND_TASKS.add(task)
    return task
