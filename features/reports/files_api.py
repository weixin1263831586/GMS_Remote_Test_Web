from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import os
import re
import shutil
import stat
from collections.abc import Awaitable
from pathlib import Path
from typing import Annotated, Any, BinaryIO

from fastapi import APIRouter, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask

from features.auth import (
    authentication_required,
    require_authenticated_user,
)
from features.users import get_client_display_id_from_request
from foundation.config_paths import make_runtime_scratch_dir
from foundation.error_model import ApiError
from foundation.files import (
    EvidenceFileChangedError,
    evidence_byte_page,
    evidence_download_headers,
    evidence_file_sha256,
    evidence_file_version,
)
from foundation.redaction import redact_sensitive_text
from foundation.responses import error_response, success_response

from .access import (
    can_access_report,
    filter_accessible_reports,
    get_accessible_report_by_timestamp,
    report_request_user,
)
from .access import principal_has_reports_read as require_permission_reports_read
from .api_helpers import logger
from .dependencies import dependencies
from .display import (
    report_client_display_id,
    report_display_name,
    report_download_filename,
    tradefed_result_folder_name,
)
from .downloads import (
    create_local_report_bundle,
    create_remote_report_bundle,
    remove_report_bundle,
)
from .repository import test_report_db


router = APIRouter()
REPORT_FILE_VIEW_MAX_BYTES = 1024 * 1024
REPORT_FILE_PAGE_MAX_BYTES = 256 * 1024
REPORT_DIRECTORY_PAGE_MAX_FILES = 500
REPORT_EVIDENCE_MEDIA_TYPE = "application/octet-stream"
REPORT_EVIDENCE_CHUNK_BYTES = 1024 * 1024
_SHA256_HEX = re.compile(r"[0-9a-fA-F]{64}")


def _encode_report_cursor(report: dict) -> str:
    raw = json.dumps(
        [str(report.get("created_at") or ""), str(report.get("report_id") or "")],
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_report_cursor(cursor: str) -> tuple[str, str]:
    if not cursor or len(cursor) > 4096:
        raise ValueError("Invalid report cursor")
    try:
        padding = "=" * (-len(cursor) % 4)
        value = json.loads(
            base64.urlsafe_b64decode(cursor + padding).decode("utf-8")
        )
    except (binascii.Error, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid report cursor") from exc
    if (
        not isinstance(value, list)
        or len(value) != 2
        or not all(isinstance(item, str) and item for item in value)
    ):
        raise ValueError("Invalid report cursor")
    return value[0], value[1]


def _is_path_under(path: str, root: str) -> bool:
    target = os.path.realpath(path)
    base = os.path.realpath(root)
    return target == base or target.startswith(base + os.sep)


def _is_registered_report_file_path(
    path: str,
    request: Request,
) -> bool:
    if not path:
        return False
    principal = require_authenticated_user(request)
    for report in test_report_db.get_reports(
        limit=500,
        owner_id=None if principal.role == "admin" else principal.resource_owner_id,
        include_all=principal.role == "admin",
    ):
        if not can_access_report(request, report):
            continue
        result_dir = report.get("result_dir")
        if result_dir and _is_path_under(path, result_dir):
            return True
        # Derive the real Tradefed run folder rather than the internal
        # timestamp (which is "cluster-job-..." for durable Cluster jobs).
        run_folder = tradefed_result_folder_name(
            report_display_name(report),
            report.get("source_timestamp"),
            report.get("timestamp"),
        )
        if result_dir and run_folder:
            android_suite_dir = os.path.dirname(os.path.dirname(result_dir))
            logs_dir = os.path.join(android_suite_dir, "logs", run_folder)
            if _is_path_under(path, logs_dir):
                return True
    return False


def _discard_pinned_evidence(directory: str) -> None:
    """Remove this request's private evidence directory once the response ends."""
    try:
        shutil.rmtree(directory)
    except FileNotFoundError:
        return
    except OSError as exc:
        logger.warning(
            "[DOWNLOAD] Pinned report evidence not removed: %s",
            redact_sensitive_text(exc),
        )


def _open_report_member(path: str, *, root: str) -> BinaryIO:
    """Open one contained regular report member for an authorized read.

    ``root`` is the result (or logs) root of the report the caller selected, so a
    sibling report directory never widens what can be served: a member whose
    resolved target leaves that root is refused. ``O_NOFOLLOW``/``O_NONBLOCK``
    keep a member swapped for a link or a FIFO between resolution and open from
    redirecting or stalling the read. The caller owns and closes the handle.
    """
    base = os.path.realpath(root)
    target = os.path.realpath(path)
    if not base or target == base or not target.startswith(base + os.sep):
        raise ApiError.not_found("Report file not found")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    source = os.fdopen(os.open(target, flags), "rb")
    try:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise IsADirectoryError(target)
        # The member is a regular file: blocking reads are safe from here on.
        os.set_blocking(source.fileno(), True)
    except BaseException:
        source.close()
        raise
    return source


def _pin_report_evidence(path: str, *, root: str) -> tuple[str, str, str]:
    """Copy one contained report member into a private directory and digest it.

    The member is opened through ``_open_report_member``; the copy lives in a
    request-scoped directory under the canonical runtime scratch root.

    Range/If-Range resume has to be bound to known bytes, so the served file is
    this private copy rather than the retained member: a ranged request then reads
    exactly the bytes that were hashed instead of re-opening a path that could
    have been replaced after it was verified. Each range request therefore costs
    one server-side copy of the member; a JSON byte-page response over the opened
    descriptor (``_report_member_byte_page``) is the lower-cost shape for very
    large logs.
    """
    with _open_report_member(path, root=root) as source:
        info = os.fstat(source.fileno())
        directory = str(make_runtime_scratch_dir("gms-report-evidence-"))
        pinned = os.path.join(directory, os.path.basename(os.path.realpath(path)))
        try:
            digest = hashlib.sha256()
            written = 0
            sink_descriptor = os.open(
                pinned,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            with os.fdopen(sink_descriptor, "wb") as sink:
                before = evidence_file_version(source)
                for chunk in iter(
                    lambda: source.read(REPORT_EVIDENCE_CHUNK_BYTES), b""
                ):
                    digest.update(chunk)
                    sink.write(chunk)
                    written += len(chunk)
            if evidence_file_version(source) != before or written != info.st_size:
                raise EvidenceFileChangedError(
                    "Report file changed while it was pinned for download"
                )
        except BaseException:
            _discard_pinned_evidence(directory)
            raise
    return directory, pinned, digest.hexdigest()


class _PinnedEvidenceResponse(FileResponse):
    """Serve the private copy through the shared FileResponse byte-range transport.

    The private directory is removed in ``finally``: normal completion, a 206
    range slice, a 416 rejection, an unexpected error and an ASGI disconnect that
    aborts the body all release it.
    """

    def __init__(
        self,
        directory: str,
        path: str,
        *,
        digest: str,
    ) -> None:
        headers = evidence_download_headers(digest)
        super().__init__(
            path,
            media_type=REPORT_EVIDENCE_MEDIA_TYPE,
            filename=os.path.basename(path),
            headers=headers,
        )
        self.evidence_directory = directory
        self.digest_bound = bool(headers.get("ETag"))

    async def __call__(self, scope, receive, send) -> None:
        try:
            if not self.digest_bound:
                # Without a strong validator Starlette would answer with an
                # mtime+size metadata ETag, which cannot bind a resumed range to
                # these bytes.
                await ApiError.internal(
                    "Report evidence cannot be bound to a checksum"
                ).to_response()(scope, receive, send)
                return
            await super().__call__(scope, receive, send)
        finally:
            _discard_pinned_evidence(self.evidence_directory)


def _pinned_evidence_response(
    directory: str,
    pinned: str,
    *,
    digest: str,
) -> FileResponse:
    """Answer with the private copy, refusing to serve unbound evidence bytes."""
    response = _PinnedEvidenceResponse(directory, pinned, digest=digest)
    if not response.digest_bound:
        _discard_pinned_evidence(directory)
        raise ApiError.internal("Report evidence cannot be bound to a checksum")
    return response


def _report_member_error(exc: OSError) -> ApiError:
    """Map a member open/read failure to its typed envelope without host paths."""
    if isinstance(exc, (FileNotFoundError, NotADirectoryError, IsADirectoryError)):
        logger.warning("[DOWNLOAD] Report member disappeared before it was served")
        return ApiError.not_found("Report file not found")
    if isinstance(exc, EvidenceFileChangedError):
        return ApiError.conflict(
            "Report file changed while it was prepared for download; request it again"
        )
    logger.error(
        "[DOWNLOAD] Report member is unreadable: %s", redact_sensitive_text(exc)
    )
    return ApiError.dependency_unavailable("Report file is not readable")


async def _serve_report_member(work: Awaitable[Any]) -> Any:
    """Await one member read, keeping its typed failure envelope."""
    try:
        return await work
    except ApiError:
        raise
    except OSError as exc:
        raise _report_member_error(exc) from exc


async def _join_pinned_evidence(work: asyncio.Future) -> None:
    """Wait out a cancelled request's blocking snapshot and remove its copy.

    Being cancelled again while joining must not abandon the thread, so the join
    stays shielded and retries until the copy has finished. A copy that failed
    has already removed its own directory; the join then only ends.
    """
    while True:
        try:
            directory, _pinned, _digest = await asyncio.shield(work)
        except asyncio.CancelledError:
            if work.cancelled():
                # Loop shutdown cancelled the copy itself; nothing is left to join.
                return
            continue
        except Exception as exc:
            logger.warning(
                "[DOWNLOAD] Report member snapshot failed after cancellation: %s",
                redact_sensitive_text(exc),
            )
            return
        _discard_pinned_evidence(directory)
        return


async def _pinned_evidence_handoff(path: str, *, root: str) -> tuple[str, str, str]:
    """Run the blocking snapshot so a cancelled request never leaks its copy.

    A thread that is already copying cannot be stopped by cancellation; if this
    coroutine were simply cancelled at the ``to_thread`` await, the thread would
    finish afterwards and leave its private directory on disk, because the
    response that owns the cleanup never comes to exist. The copy therefore runs
    as a shielded task: on cancellation the coroutine joins it and discards the
    directory before the cancellation propagates.
    """
    work = asyncio.create_task(asyncio.to_thread(_pin_report_evidence, path, root=root))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        await _join_pinned_evidence(work)
        raise


def _report_member_byte_page(
    path: str,
    *,
    root: str,
    owner_id: str,
    offset: int,
    limit: int,
    expected_sha256: str | None,
) -> dict:
    """Digest and page one contained member through the same opened descriptor.

    No private copy is made: the whole member is hashed once per file version and
    owner through the shared digest cache, the half-open window is read from the
    same descriptor, and the version is compared afterwards, so a member rewritten
    during the read fails with 409 instead of returning bytes of another revision.
    ``expected_sha256`` binds a continued read to the digest the caller already
    saw; ``owner_id`` is the authenticated account so the cache never crosses it.
    """
    with _open_report_member(path, root=root) as source:
        before = evidence_file_version(source)
        digest = evidence_file_sha256(source, owner_id=owner_id)
        if expected_sha256 is not None and digest != expected_sha256:
            raise ApiError.conflict(
                "Report file does not match expected_sha256; restart from byte_offset=0",
                details={"expected_sha256": expected_sha256, "actual_sha256": digest},
            )
        page = evidence_byte_page(source, offset=offset, limit=limit, sha256=digest)
        if evidence_file_version(source) != before:
            raise EvidenceFileChangedError("Report file changed while it was read")
        return page


async def _report_evidence_response(
    path: str,
    *,
    root: str,
) -> FileResponse:
    """Serve one contained report member as exact retained evidence bytes."""
    directory, pinned, digest = await _serve_report_member(
        _pinned_evidence_handoff(path, root=root)
    )
    return _pinned_evidence_response(directory, pinned, digest=digest)


def _decorate_report_for_client(
    report: dict,
    display_id: str = "",
) -> dict:
    """Return a browser-safe report record without host paths or owner keys."""

    item = dict(report)
    item["display_client_id"] = report_client_display_id(item, display_id)
    report_name = report_display_name(item)
    item["report_name"] = report_name
    # Older cluster records stored XML start_display ("Fri Jul ...") in
    # source_timestamp.  Derive the actual Tradefed folder without exposing
    # the controller artifact path to the browser.
    source_timestamp = tradefed_result_folder_name(
        report_name,
        item.get("source_timestamp"),
        item.get("result_dir"),
        item.get("timestamp"),
    )
    item["source_timestamp"] = source_timestamp
    for private_key in ("owner_id", "client_id", "result_dir"):
        item.pop(private_key, None)
    return item


@router.get("/api/reports/list")
async def list_reports(
    request: Request,
    user_only: bool = False,
    worker_id: str = "",
    cluster_job_id: str = "",
    attempt_id: str = "",
    automation_run_id: str = "",
    report_timestamp: str = "",
    report_id: str = "",
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    cursor: str = "",
    test_type: str = "",
    status: str = "",
):
    """Get test report list from database."""
    import time
    start_time = time.time()
    # Agent principals must hold reports.read to read reports
    # (human roles carry it via ROLE_PERMISSIONS; dev-mode anonymous passes).
    # Inline has_permission check (not the require_agent_scope dependency) so
    # unit tests can stub the auth seam the same way as everywhere else.
    principal = report_request_user(request)
    if principal is None and authentication_required():
        principal = require_authenticated_user(request)
    if not require_permission_reports_read(principal):
        return error_response(
            {
                "message": "Agent token scope 'reports.read' required",
                "scope_required": "reports.read",
            },
            status_code=403,
        )

    try:
        display_id = (
            (
                str(getattr(principal, "display_name", "") or "")
                or principal.username
            )
            if principal
            else get_client_display_id_from_request(request)
        )

        db_start = time.time()
        try:
            before_created_at, before_report_id = (
                _decode_report_cursor(cursor) if cursor else ("", "")
            )
        except ValueError as exc:
            return error_response(str(exc), 400)
        owner_filter = (
            None
            if principal is None or (principal.role == "admin" and not user_only)
            # ADR 0010: list from the caller's ACCOUNT partition, never the
            # synthetic actor id (agent tokens share their owner's partition).
            else principal.resource_owner_id
        )
        if report_id:
            # Exact notification deep links must use the immutable report ID,
            # scoped in SQL to the authenticated account before decoration.
            exact = test_report_db.get_report(
                report_id,
                owner_id=owner_filter,
                include_all=owner_filter is None,
            )
            candidate_reports = [exact] if exact else []
        elif report_timestamp:
            exact = get_accessible_report_by_timestamp(
                test_report_db, request, report_timestamp
            )
            candidate_reports = [exact] if exact else []
        else:
            candidate_reports = test_report_db.get_reports(
                limit=limit + 1,
                owner_id=owner_filter,
                include_all=owner_filter is None,
                worker_id=worker_id or None,
                cluster_job_id=cluster_job_id or None,
                attempt_id=attempt_id or None,
                automation_run_id=automation_run_id or None,
                before_created_at=before_created_at or None,
                before_report_id=before_report_id or None,
                test_type=test_type.strip().upper() or None,
                status=status.strip() or None,
            )
        accessible = (
            candidate_reports
            if principal is None
            else filter_accessible_reports(request, candidate_reports)
        )
        # Timestamp lookup is a separate compatibility path, so retain exact
        # provenance checks for that single record. List queries apply these
        # filters directly in SQLite.
        all_reports = [
            report for report in accessible
            if (not cluster_job_id or report.get("cluster_job_id") == cluster_job_id)
            and (not attempt_id or report.get("attempt_id") == attempt_id)
            and (not automation_run_id or report.get("automation_run_id") == automation_run_id)
        ]
        all_reports = [report for report in all_reports if (
            not worker_id or str(report.get("worker_id") or "") == worker_id
        )]
        all_reports = [report for report in all_reports
                       if (not test_type or str(report.get("test_type") or "").upper() == test_type.strip().upper())
                       and (not status or report.get("status") == status.strip())]
        has_more = not (report_timestamp or report_id) and len(all_reports) > limit
        page = all_reports[:limit]
        next_cursor = _encode_report_cursor(page[-1]) if has_more and page else ""
        decorated_reports = [
            _decorate_report_for_client(
                report,
                display_id
                if principal
                and str(report.get("owner_id") or "") == principal.resource_owner_id
                else "",
            )
            for report in page
        ]
        db_time = (time.time() - db_start) * 1000

        total_time = (time.time() - start_time) * 1000
        logger.info(f"[API] /api/reports/list completed: {len(decorated_reports)} reports, DB: {db_time:.2f}ms, Total: {total_time:.2f}ms")

        return JSONResponse(content={
            "reports": decorated_reports,
            "worker_id": worker_id,
            "next_cursor": next_cursor,
            "has_more": has_more,
        })
    except Exception as e:
        logger.error(f"Failed to get report list: {e}")
        return error_response("Failed to load reports", 500)


# ==================== Download Report ====================

@router.get("/api/reports/download")
async def download_report(
    request: Request,
    report_id: str = Query(None),
    report_timestamp: str = Query(None),
    download: bool = Query(False),
    file: str = Query(None),
    raw: Annotated[
        bool,
        Query(
            description=(
                "Serve the member selected by file= as exact retained bytes "
                "(attachment with Range/If-Range) instead of the JSON preview"
            )
        ),
    ] = False,
    byte_offset: Annotated[
        int | None,
        Query(
            ge=0,
            description=(
                "Read the member selected by file= as a base64 byte page starting "
                "at this offset (JSON data with sha256 and coverage) instead of "
                "the text preview"
            ),
        ),
    ] = None,
    byte_limit: Annotated[
        int,
        Query(
            ge=1,
            le=REPORT_FILE_PAGE_MAX_BYTES,
            description="Byte page size for byte_offset (default and maximum 256 KiB)",
        ),
    ] = REPORT_FILE_PAGE_MAX_BYTES,
    expected_sha256: Annotated[
        str | None,
        Query(
            description=(
                "64 hex digits (either case) the member must digest to; a byte "
                "page whose member digests differently is refused with 409"
            )
        ),
    ] = None,
    directory_offset: Annotated[
        int | None,
        Query(ge=0, description="List report member metadata from this offset instead of the legacy bounded directory preview"),
    ] = None,
    directory_limit: Annotated[
        int,
        Query(ge=1, le=REPORT_DIRECTORY_PAGE_MAX_FILES, description="Maximum number of report members per directory page"),
    ] = 200,
    expected_directory_sha256: Annotated[
        str | None,
        Query(description="Directory metadata SHA-256 from the first page; required for nonzero directory_offset"),
    ] = None,
    path: str = Query(None, include_in_schema=False),
):
    """Unified report interface: list files, download ZIP, or read file content.

    Without ``raw`` or ``byte_offset`` a selected ``file`` returns the bounded
    JSON text preview and no ``file`` returns the file listing. ``raw`` serves
    the member as exact bytes; ``byte_offset`` pages it as base64 over the
    opened member. Directory listing can be paged with ``directory_offset``;
    its metadata digest does not substitute for each member's content digest.
    The read, directory and ZIP modes are mutually exclusive.
    """
    principal = require_authenticated_user(request)
    # Report file browsing/download needs reports.read for agent
    # principals (human roles carry it via ROLE_PERMISSIONS; admin via '*').
    if not require_permission_reports_read(principal):
        return error_response(
            {
                "message": "Agent token scope 'reports.read' required",
                "scope_required": "reports.read",
            },
            status_code=403,
        )
    FileUtils = dependencies.file_utils
    try:
        if path:
            return error_response(
                "Absolute report paths are no longer accepted; use report_timestamp and file",
                410,
            )
        if raw and (download or not file):
            raise ApiError.malformed_request(
                "raw=true requires the file parameter and cannot be combined with download=true"
            )
        directory_paged = directory_offset is not None
        directory_digest_expected = None
        if directory_paged:
            if file or raw or download or byte_offset is not None:
                raise ApiError.malformed_request(
                    "directory_offset is only valid for directory listing"
                )
            if directory_offset < 0 or not 1 <= directory_limit <= REPORT_DIRECTORY_PAGE_MAX_FILES:
                raise ApiError.malformed_request("Invalid directory page window")
        if expected_directory_sha256 is not None:
            directory_digest_expected = expected_directory_sha256.strip().lower()
            if not directory_paged or not _SHA256_HEX.fullmatch(directory_digest_expected):
                raise ApiError.malformed_request(
                    "expected_directory_sha256 requires directory_offset and a 64-hex-digit SHA-256"
                )
        if directory_paged and directory_offset > 0 and directory_digest_expected is None:
            raise ApiError.malformed_request(
                "Nonzero directory_offset requires expected_directory_sha256"
            )
        page_requested = byte_offset is not None
        if page_requested and (raw or download or not file):
            raise ApiError.malformed_request(
                "byte_offset requires the file parameter and cannot be combined "
                "with raw=true or download=true"
            )
        digest_expected = None
        if expected_sha256 is not None:
            if not page_requested:
                raise ApiError.malformed_request(
                    "expected_sha256 requires byte_offset"
                )
            digest_expected = expected_sha256.strip().lower()
            if not _SHA256_HEX.fullmatch(digest_expected):
                raise ApiError.malformed_request(
                    "expected_sha256 must be a 64-hex-digit SHA-256"
                )
        if report_id or report_timestamp:
            principal = require_authenticated_user(request)
            report = (
                test_report_db.get_report(
                    report_id,
                    owner_id=None if principal.role == "admin" else principal.resource_owner_id,
                    include_all=principal.role == "admin",
                )
                if report_id and hasattr(test_report_db, "get_report")
                else get_accessible_report_by_timestamp(
                    test_report_db, request, report_timestamp
                )
            )
            if not report:
                logger.error("[DOWNLOAD] Report not found")
                return error_response("Report not found", 404)
            if not can_access_report(request, report):
                return error_response("Report not found", 404)

            report_timestamp = str(report.get("timestamp") or report_timestamp or "")
            display_name = report_display_name(report)
            download_filename = report_download_filename(report)

            if download:
                bundle = await asyncio.to_thread(create_local_report_bundle, report)
                if bundle is None:
                    try:
                        bundle = await create_remote_report_bundle(
                            report,
                            owner_id=principal.resource_owner_id,
                            actor_id=principal.actor_id,
                        )
                    except TimeoutError as exc:
                        logger.warning(
                            "[DOWNLOAD] Remote report bundle timed out: %s",
                            redact_sensitive_text(exc),
                        )
                        return error_response(
                            "远端报告导出超时，请稍后重试",
                            504,
                        )
                    except RuntimeError as exc:
                        logger.warning(
                            "[DOWNLOAD] Remote report bundle failed: %s",
                            redact_sensitive_text(exc),
                        )
                        return error_response(
                            "远端报告导出失败，请稍后重试或检查 Worker 状态",
                            502,
                        )
                if bundle is None:
                    return error_response(
                        "Report results and logs directories were not found",
                        404,
                    )
                logger.info(
                    "[DOWNLOAD] Report bundle ready: report_id='%s', filename='%s', "
                    "sources=%s, files=%s",
                    report.get("report_id") or report_timestamp,
                    download_filename,
                    ",".join(bundle.sources),
                    bundle.file_count,
                )
                return FileResponse(
                    bundle.path,
                    media_type="application/zip",
                    filename=download_filename,
                    background=BackgroundTask(remove_report_bundle, bundle.path),
                )

            report_dir = report.get("result_dir")
            if not report_dir or not os.path.exists(report_dir):
                logger.error("[DOWNLOAD] Report directory not found")
                return error_response("Report directory not found", 404)

            android_suite_dir = os.path.dirname(os.path.dirname(report_dir))
            run_folder = tradefed_result_folder_name(
                display_name,
                report.get("source_timestamp"),
                report_timestamp,
            ) or report_timestamp
            logs_dir = os.path.join(android_suite_dir, "logs", run_folder)
            has_logs = os.path.exists(logs_dir)

            if file:
                relative = str(file or "").strip().replace("\\", "/")
                if not relative or relative.startswith("/") or ".." in relative.split("/"):
                    return error_response("Report file not found", 404)
                if relative.startswith("logs/"):
                    root = logs_dir
                    candidate = os.path.join(logs_dir, relative[5:])
                else:
                    root = report_dir
                    candidate = os.path.join(report_dir, relative)
                # Registration bounds a member to some report the caller may
                # read; raw additionally bounds the served bytes to the exact
                # result/logs root of the report selected here, so a symlinked
                # or sibling report directory cannot widen it.
                if not _is_registered_report_file_path(candidate, request) or not os.path.isfile(candidate):
                    return error_response("Report file not found", 404)
                if page_requested:
                    page = await _serve_report_member(
                        asyncio.to_thread(
                            _report_member_byte_page,
                            candidate,
                            root=root,
                            owner_id=principal.resource_owner_id,
                            offset=byte_offset,
                            limit=byte_limit,
                            expected_sha256=digest_expected,
                        )
                    )
                    return success_response(data={
                        "report_id": str(report.get("report_id") or ""),
                        "report_timestamp": report_timestamp,
                        "file": relative,
                        **page,
                    })
                if raw:
                    return await _report_evidence_response(candidate, root=root)
                with open(candidate, "rb") as report_file:
                    raw_content = report_file.read(REPORT_FILE_VIEW_MAX_BYTES + 1)
                truncated = len(raw_content) > REPORT_FILE_VIEW_MAX_BYTES
                output = raw_content[:REPORT_FILE_VIEW_MAX_BYTES].decode(
                    "utf-8", errors="replace"
                )
                file_ext = os.path.splitext(candidate)[1].lower()
                content_type = (
                    "text/html" if file_ext in {".xml", ".html"}
                    else "application/json" if file_ext == ".json"
                    else "text/plain"
                )
                return JSONResponse(content={
                    "success": True,
                    "content": output,
                    "content_type": content_type,
                    "truncated": truncated,
                })

            logger.info(f"[DOWNLOAD] Get report file list: timestamp='{report_timestamp}'")
            if FileUtils is None:
                # 依赖缺失是 503（dependency unavailable），不是 500。
                return error_response("Report file service is not configured", 503)
            # Legacy browser callers keep up to 100 members per root; read
            # one extra member to disclose whether that preview is incomplete.
            # Explicit directory pages enumerate metadata, not member contents.
            limit = None if directory_paged else 101
            result_files = await asyncio.to_thread(
                FileUtils.list_directory_files, report_dir, max_files=limit, relative_to=report_dir
            )
            log_files = []
            if has_logs:
                log_files = await asyncio.to_thread(
                    FileUtils.list_directory_files, logs_dir, max_files=limit, relative_to=logs_dir
                )
                for file_info in log_files:
                    file_info["relative_path"] = "logs/" + file_info["relative_path"]
            if not directory_paged:
                complete = len(result_files) <= 100 and len(log_files) <= 100
                all_files = result_files[:100] + log_files[:100]
            else:
                all_files = sorted(
                    result_files + log_files, key=lambda item: item["relative_path"]
                )
            safe_files = []
            for file_info in all_files:
                item = dict(file_info)
                item.pop("path", None)
                item["file"] = item.get("relative_path", "")
                safe_files.append(item)
            if not directory_paged:
                return JSONResponse(content={
                    "success": True,
                    "files": safe_files,
                    "coverage": {
                        "response_complete": complete,
                        "next_directory_offset": None if complete else 0,
                    },
                })

            # Bind subsequent pages to the selected report and the ordered
            # directory metadata. Individual evidence reads still validate the
            # raw member digest separately.
            material = json.dumps(
                [str(report.get("report_id") or ""), report_timestamp, safe_files],
                sort_keys=True, separators=(",", ":"), ensure_ascii=True,
            ).encode("utf-8")
            directory_sha256 = hashlib.sha256(material).hexdigest()
            if directory_digest_expected is not None and directory_digest_expected != directory_sha256:
                raise ApiError.conflict(
                    "Report directory changed; restart from directory_offset=0",
                    details={
                        "expected_directory_sha256": directory_digest_expected,
                        "actual_directory_sha256": directory_sha256,
                    },
                )
            total = len(safe_files)
            if directory_offset > total:
                raise ApiError.malformed_request("directory_offset exceeds the number of members")
            end = min(directory_offset + directory_limit, total)
            return JSONResponse(content={
                "success": True,
                "files": safe_files[directory_offset:end],
                "directory_sha256": directory_sha256,
                "coverage": {
                    "source_complete": True,
                    "response_complete": directory_offset == 0 and end == total,
                    "start": directory_offset,
                    "end": end,
                    "total_files": total,
                    "next_directory_offset": end if end < total else None,
                },
            })
        else:
            return error_response("Please provide report_id or report_timestamp", 400)

    except ApiError as exc:
        # Typed failures keep their own code/status envelope.
        return exc.to_response()
    except Exception as e:
        logger.error(
            "[DOWNLOAD] Request failed: %s", redact_sensitive_text(e), exc_info=True
        )
        return error_response("Report download failed", 500)


@router.get("/api/reports/failure-summary")
async def report_failure_summary(
    request: Request,
    report_id: str = Query(default=""),
    report_timestamp: str = Query(default=""),
    max_cases: Annotated[int, Query(ge=1, le=100)] = 20,
    stack_head_lines: Annotated[int, Query(ge=0, le=100)] = 15,
):
    """Structured failure summary for one report.

    Parses test_result.xml server-side so agents stop paging through
    hundred-MB raw logs with offset windows: returns the failed-case list
    (module, name, reason, stack-trace head). Same reports.read gate as
    list/download; ownership is enforced through the same access helpers.
    """
    principal = require_authenticated_user(request)
    if not require_permission_reports_read(principal):
        return error_response(
            {
                "message": "Agent token scope 'reports.read' required",
                "scope_required": "reports.read",
            },
            status_code=403,
        )
    if not report_id and not report_timestamp:
        return error_response("report_id or report_timestamp is required", 400)
    try:
        report = (
            test_report_db.get_report(
                report_id,
                owner_id=None if principal.role == "admin" else principal.resource_owner_id,
                include_all=principal.role == "admin",
            )
            if report_id and hasattr(test_report_db, "get_report")
            else get_accessible_report_by_timestamp(
                test_report_db, request, report_timestamp
            )
        )
        if not report or not can_access_report(request, report):
            return error_response("Report not found", 404)

        result_dir = str(report.get("result_dir") or "").strip()
        if not result_dir or not os.path.isdir(result_dir):
            return error_response("Report result directory is unavailable", 404)
        xml_path = os.path.join(result_dir, "test_result.xml")
        if not os.path.isfile(xml_path):
            return error_response(
                "test_result.xml not found in the report result directory", 404
            )

        def _parse() -> dict[str, object]:
            from .xml_parser import XMLReportParser

            failures = XMLReportParser().parse_file(xml_path).failures
            cases: list[dict] = []
            for failure in failures[:max_cases]:
                stack_trace = str(failure.stack_trace or "")
                stack_head = ""
                if stack_trace and stack_head_lines > 0:
                    stack_head = "\n".join(
                        stack_trace.splitlines()[:stack_head_lines]
                    )
                cases.append(
                    {
                        "module": failure.module,
                        "name": failure.name,
                        "reason": failure.reason,
                        "stack_head": stack_head,
                    }
                )
            # failed 是失败总数；truncated 只在确有截断时为真
            # （历史实现用 len(cases) 判断，恰好等于 max_cases 时误报）。
            return {
                "failed_total": len(failures),
                "cases": cases,
                "truncated": len(failures) > max_cases,
            }

        import asyncio as _asyncio

        parsed = await _asyncio.to_thread(_parse)
        return JSONResponse(
            content={
                "success": True,
                "report_timestamp": report.get("timestamp"),
                "report_name": report.get("report_name"),
                "failed": parsed["failed_total"],
                "truncated": parsed["truncated"],
                "cases": parsed["cases"],
            }
        )
    except Exception as e:
        logger.error(
            "[FAILURE_SUMMARY] Request failed: %s",
            redact_sensitive_text(e),
            exc_info=True,
        )
        return error_response("Failure summary failed", 500)


# ---- merged from email_attachments.py ----


def resolve_report_attachments(request, report_ids: list) -> tuple[list[Path], list[str]]:
    """Resolve report IDs into ZIP bundles with owner checks.

    客户端不能直接指定共享目录路径：目录边界（data/reports 等）不能
    替代报告/附件的 owner 边界，任何登录用户都能借此读取其他用户的报告
    文件。附件只接受报告资源 ID，逐个调用 reports 的 owner 校验后再把
    报告 results/logs 打包成 ZIP；校验在构造 MIME 之前完成。
    返回 ``(attachments, denied_report_ids)``。
    """
    from features.reports.access import can_access_report
    from features.reports.downloads import create_local_report_bundle
    from features.reports.repository import test_report_db

    principal = require_authenticated_user(request)
    bundle_dir = Path(make_runtime_scratch_dir("gms-email-attach-"))
    # 先完成全部 owner 校验再打包：任一报告被拒时调用方会整体放弃本次
    # 请求，先打包后拒绝会把已生成的 ZIP 连同打包目录泄漏在临时区。
    resolved: list[tuple[str, dict]] = []
    denied: list[str] = []
    for raw_id in report_ids:
        report_id = str(raw_id or "").strip()
        if not report_id:
            continue
        report = test_report_db.get_report(
            report_id,
            owner_id=None if principal.role == "admin" else principal.resource_owner_id,
            include_all=principal.role == "admin",
        )
        if not report or not can_access_report(request, report):
            denied.append(report_id)
            continue
        resolved.append((report_id, report))
    if denied:
        shutil.rmtree(bundle_dir, ignore_errors=True)
        return [], denied
    attachments: list[Path] = []
    try:
        for report_id, report in resolved:
            bundle = create_local_report_bundle(report)
            if bundle is None:
                continue
            target = bundle_dir / f"{report_id}.zip"
            shutil.move(str(bundle.path), target)
            attachments.append(target)
    except Exception:
        # 请求失败路径同样要清掉已生成的 ZIP 与打包目录，不留残余。
        shutil.rmtree(bundle_dir, ignore_errors=True)
        raise
    return attachments, denied
