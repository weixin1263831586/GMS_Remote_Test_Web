from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import JSONResponse

from features.auth import (
    principal_actor_id,
    require_authenticated_user,
    require_authenticated_user_when_auth_required,
    require_human_principal_when_auth_required,
)
from features.reports.access import can_access_report, get_accessible_report_by_timestamp
from foundation.config import settings
from foundation.config_paths import runtime_tmp_root
from foundation.error_model import ApiError, sqlite_dependency_error
from foundation.redaction import redact_sensitive_text
from foundation.responses import error_response, success_response
from foundation.tasks import run_owned_thread
from foundation.uploads import extract_report_name_from_upload, safe_upload_target_path, save_upload_to_path

from .access import principal_has_reports_read as require_permission_reports_read
from .ai_diagnosis import public_provider_error
from .analysis_agent import ReportAnalysisAgent, ReportScanIncompleteError
from .api_helpers import (
    AnalysisMode,
    ReportDiagnosisRequest,
    _ensure_uploaded_report_extension,
    _get_knowledge_base,
    analyze_with_ai,
    config_manager,
    logger,
)
from .archive import ReportAnalyzer
from .display import report_display_name
from .repository import test_report_db
from .service import test_report_manager
from .task_contract import ReportParseTracker, _manifest_sha256, compute_report_input_digests


router = APIRouter()


def _is_safe_report_delete_dir(result_dir: str) -> bool:
    """Return whether result_dir looks like a concrete test report directory."""
    if not result_dir:
        return False

    target = os.path.abspath(result_dir)
    protected_roots = {
        os.path.abspath(os.sep),
        os.path.abspath(os.path.expanduser("~")),
        os.path.abspath(os.getcwd()),
        os.path.abspath(str(settings.data_root)),
    }
    if target in protected_roots:
        return False

    if os.path.islink(target) or not os.path.isdir(target):
        return False

    marker_files = {
        "test_result.xml",
        "invocation_summary.txt",
        "test_result_failures_suite.html",
    }
    try:
        entries = set(os.listdir(target))
    except OSError:
        return False
    if entries.intersection(marker_files):
        return True
    try:
        return any(name.startswith("host_log_") and name.endswith(".txt") for name in entries)
    except OSError:
        return False


@router.post("/api/reports/analyze")
async def analyze_reports(
    request: Request,
    mode: AnalysisMode = Form(default=AnalysisMode.UPLOAD),
    report_id: str | None = Form(default=None),
    report_timestamp: str | None = Form(default=None),
    test_name: str | None = Form(default=None),
    error_message: str | None = Form(default=None),
    stack_trace: str | None = Form(default=None),
    module: str | None = Form(default=None),
    class_names: str | None = Form(default=None),
    file: UploadFile | None = File(default=None),
    files: list[UploadFile] | None = File(default=None),
    files_array: list[UploadFile] | None = File(default=None, alias="files[]"),
):
    """Unified report analysis API."""
    principal = require_authenticated_user(request)
    # Reading reports (incl. analysis) requires reports.read for
    # agent principals; human roles carry it via ROLE_PERMISSIONS.
    if not require_permission_reports_read(principal):
        return error_response(
            {
                "message": "Agent token scope 'reports.read' required",
                "scope_required": "reports.read",
            },
            status_code=403,
        )
    try:
        if mode == AnalysisMode.SAVED:
            if not report_id and not report_timestamp:
                return error_response("Missing report_id or report_timestamp", 400)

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
                return error_response("Report not found", 404)
            if not can_access_report(request, report):
                return error_response("Report not found", 404)

            result_dir = report.get("result_dir")
            if not result_dir:
                return error_response("Report directory not found", 404)

            report_timestamp = str(report.get("timestamp") or report_timestamp or "")
            actor_id = principal_actor_id(request)
            task_owner_id = str(report.get("owner_id") or principal.resource_owner_id or "")
            query_owner = None if principal.role == "admin" else principal.resource_owner_id
            result = await run_owned_thread(
                test_report_manager.analyze_report_by_id,
                str(report.get("report_id") or report_id),
                owner_id=query_owner,
                include_all=principal.role == "admin",
                actor_id=actor_id,
                task_owner_id=task_owner_id,
            ) if report.get("report_id") and hasattr(
                test_report_manager, "analyze_report_by_id"
            ) else await run_owned_thread(
                test_report_manager.analyze_report,
                report_timestamp,
                owner_id=query_owner,
                include_all=principal.role == "admin",
                actor_id=actor_id,
                task_owner_id=task_owner_id,
            )
            if not result:
                return error_response("Report analysis failed", 500)

            provenance_fields = (
                "report_id", "timestamp", "source_timestamp", "worker_id", "cluster_job_id",
                "attempt_id", "automation_run_id", "artifact_id", "artifact_ids",
                "build_id", "build_artifact_id", "gerrit_change_id", "gerrit_patchset",
                "redmine_issue_id", "source_type", "suite_path",
            )
            result["provenance"] = {
                field: report.get(field)
                for field in provenance_fields
                if report.get(field) not in (None, "", [])
            }
            result["report_id"] = report.get("report_id") or report_timestamp
            result["report_timestamp"] = report_timestamp
            result["report_name"] = report_display_name(report)

            return JSONResponse(content={"success": True, "data": result, "mode": "saved"})

        elif mode == AnalysisMode.AI:
            if not test_name:
                return error_response("Missing test_name", 400)

            parsed_class_names = []
            if class_names:
                try:
                    parsed_class_names = json.loads(class_names)
                except json.JSONDecodeError:
                    parsed_class_names = []

            try:
                ai_result = await asyncio.to_thread(analyze_with_ai, test_name, error_message or "", stack_trace or "", module or "", parsed_class_names)
            except Exception as exc:
                ai_result = {
                    "root_cause": "AI analysis unavailable",
                    "analysis": "N/A",
                    "ai_enabled": False,
                    "ai_attempted": True,
                    "ai_error": public_provider_error(exc),
                }

            return JSONResponse(content={"success": True, "data": ai_result, "mode": "ai"})

        else:  # upload mode
            all_files = []
            if file:
                all_files = [file]
            elif files_array:
                all_files = files_array
            elif files:
                all_files = files

            if not all_files or len(all_files) == 0:
                return error_response("No files uploaded", 400)

            if len(all_files) == 1 and all_files[0].filename == "":
                return error_response("Empty filename", 400)

            actor_id = principal_actor_id(request)
            owner_id = str(principal.resource_owner_id or "")
            scratch_root = runtime_tmp_root()
            try:
                scratch_root.mkdir(mode=0o700, parents=True, exist_ok=True)
                workspace = tempfile.TemporaryDirectory(dir=scratch_root)
            except OSError as exc:
                raise ApiError.dependency_unavailable("Report upload staging is unavailable") from exc
            with workspace as temp_dir:
                tracker: ReportParseTracker | None = None
                try:
                    if len(all_files) == 1:
                        uploaded_file = all_files[0]
                        try:
                            staged = await stage_report_uploads(
                                [uploaded_file], temp_dir, allow_nested=False
                            )
                        except ReportUploadTooLargeError as e:
                            return error_response(str(e), 413)
                        except ValueError as e:
                            return error_response(str(e), 400)
                        temp_file_path, bytes_written = staged[0]
                        temp_file_path, detected_filename = _ensure_uploaded_report_extension(
                            temp_file_path,
                            uploaded_file.filename or "uploaded_report",
                            uploaded_file.content_type or "",
                        )
                        tracker = _begin_upload_parse(owner_id, actor_id, temp_dir)
                        logger.info(
                            "[Report Analysis] Uploaded report: extension=%s content_type=%s size=%s",
                            os.path.splitext(detected_filename)[1].lower(),
                            uploaded_file.content_type,
                            bytes_written,
                        )

                        analyzer = ReportAnalyzer(temp_dir=temp_dir)
                        result = await run_owned_thread(analyzer.analyze_file, temp_file_path)

                        if result:
                            result["report_name"] = extract_report_name_from_upload([uploaded_file])
                            tracker.complete()
                            _release_upload_checkpoint(tracker)
                            return JSONResponse(content={"success": True, "data": result, "mode": "upload"})

                        fallback_result = await run_owned_thread(analyzer.analyze_log_dir, temp_dir)
                        if fallback_result:
                            fallback_result["report_type"] = "log"
                            fallback_result["report_name"] = extract_report_name_from_upload([uploaded_file])
                            tracker.complete()
                            _release_upload_checkpoint(tracker)
                            return JSONResponse(content={"success": True, "data": fallback_result, "mode": "upload"})

                        logger.warning(
                            "[Report Analysis] Cannot parse uploaded report: extension=%s content_type=%s size=%s",
                            os.path.splitext(detected_filename)[1].lower(),
                            uploaded_file.content_type,
                            bytes_written,
                        )
                        tracker.fail("unparsed")
                        _release_upload_checkpoint(tracker)
                        return error_response(
                            "Cannot parse report file",
                            status_code=400,
                            message=f"无法解析上传文件：{uploaded_file.filename or 'unknown'}。请确认文件是 test_result.xml、包含 test_result.xml/host_log 的 ZIP/TAR/RAR 报告包，或选择报告文件夹上传。",
                        )

                    try:
                        staged = await stage_report_uploads(
                            all_files, temp_dir, allow_nested=True
                        )
                    except ReportUploadTooLargeError as exc:
                        return error_response(str(exc), 413)
                    except ValueError as exc:
                        return error_response(str(exc), 400)

                    # Analyze the *whole* uploaded bundle. The previous XML-only
                    # path discarded accompanying host_log files, so original
                    # ModuleListener timestamps could never reach the UI.
                    tracker = _begin_upload_parse(owner_id, actor_id, temp_dir)
                    paths = [path for path, _size in staged]
                    result = await run_owned_thread(
                        ReportAnalysisAgent(temp_dir=temp_dir).analyze_paths, paths
                    )
                    if result:
                        result["report_name"] = extract_report_name_from_upload(all_files)
                        if not result.get("analysis_sources", {}).get("test_result_xml"):
                            result["report_type"] = "log"
                        tracker.complete()
                        _release_upload_checkpoint(tracker)
                        return JSONResponse(content={"success": True, "data": result, "mode": "upload"})

                    tracker.fail("unparsed")
                    _release_upload_checkpoint(tracker)
                    return error_response(
                        "No valid test_result.xml or host_log",
                        status_code=400,
                        message=f"收到 {len(all_files)} 个文件，未找到可解析的测试报告或主机日志",
                    )
                except asyncio.CancelledError:
                    # Both upload staging and parse workers drain before this
                    # handler, so no worker still owns the temporary directory.
                    if tracker is not None:
                        tracker.cancel_after_exit()
                        _release_upload_checkpoint(tracker)
                    raise
                except Exception:
                    if tracker is not None:
                        tracker.fail("parse_failed")
                        _release_upload_checkpoint(tracker)
                    raise

    except ReportScanIncompleteError as exc:
        return error_response(str(exc), 413)
    except ApiError as exc:
        return exc.to_response()
    except Exception as e:
        logger.error("Report analysis failed: %s", redact_sensitive_text(e))
        return error_response("Report analysis failed", 500)


def _resolve_suite_log_dir(suite_path: str, rel_path: str, config) -> tuple[str, str | None]:
    """Resolve a browsed suite-relative path to an absolute log directory.

    Mirrors the path semantics of ``GET /api/test/suites/files`` so the
    "报告分析" button on a logs subfolder analyzes the exact folder the user
    sees. Returns ``(abs_path, error_message)``; on success error_message is
    None. Enforces that the resolved path stays inside the configured suites
    root (no ``..`` escape), so a malicious ``path`` cannot point elsewhere.
    """
    raw = (suite_path or "").replace("\\", "/").strip().rstrip("/")
    if not raw or not raw.startswith("/"):
        return "", "无效的测试套件路径"

    # suite_path 指向 tools 目录，其父目录为套件根目录。
    suite_root = raw[:-len("/tools")] if raw.endswith("/tools") else raw
    suite_root = os.path.realpath(os.path.expanduser(suite_root))

    rel = (rel_path or "").replace("\\", "/").strip().strip("/")
    parts = [p for p in rel.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        return "", "非法路径"

    base = (config.get("suites_path") or "").replace("\\", "/").strip().rstrip("/")
    if not base:
        # fail-closed：没有可对照的套件根目录时拒绝解析，绝不退化为
        # 无边界校验。
        return "", "尚未配置测试套件根目录"
    base = os.path.realpath(os.path.expanduser(base))
    if not (suite_root == base or suite_root.startswith(base + "/")):
        return "", "测试套件不在配置的套件目录内"

    abs_path = os.path.realpath(
        suite_root if not parts else f"{suite_root}/{'/'.join(parts)}"
    )
    if abs_path != suite_root and not abs_path.startswith(suite_root + os.sep):
        return "", "非法路径"
    return abs_path, None


def _suite_result_dir_for_log_dir(suite_path: str, log_dir: str) -> str | None:
    suite_root = (suite_path or "").replace("\\", "/").strip().rstrip("/")
    if suite_root.endswith("/tools"):
        suite_root = suite_root[:-len("/tools")]
    if not suite_root:
        return None
    normalized = os.path.normpath(log_dir)
    parts = normalized.split(os.sep)
    if "logs" not in parts:
        return None
    logs_index = parts.index("logs")
    if len(parts) <= logs_index + 1:
        return None
    timestamp = parts[logs_index + 1]
    if not re.match(r"^\d{4}\.\d{2}\.\d{2}_\d{2}\.\d{2}\.\d{2}(?:\.\d+)?(?:_\d+)?$", timestamp):
        return None
    candidate = os.path.join(suite_root, "results", timestamp)
    xml_path = os.path.join(candidate, "test_result.xml")
    return candidate if os.path.isfile(xml_path) else None


def _upload_tree_matches(directory: Path, digests: dict[str, str]) -> bool:
    return (
        directory.is_dir()
        and not directory.is_symlink()
        and compute_report_input_digests(directory) == digests
    )


def stage_upload_checkpoint(owner_id: str, temp_dir: str) -> tuple[str, str] | None:
    """Copy one upload into a directory that outlives the request scratch space.

    The request directory is deleted when the handler returns, so a checkpoint
    stored against it can never be reclaimed. The same bytes land in the same
    directory and use the same parse identity. An empty upload has no identity.
    """
    digests = compute_report_input_digests(temp_dir)
    if not digests:
        return None
    manifest = _manifest_sha256(digests)
    owner_key = hashlib.sha256(str(owner_id).encode("utf-8")).hexdigest()
    root = runtime_tmp_root() / "report-upload-checkpoints" / owner_key
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    durable = root / manifest
    if _upload_tree_matches(durable, digests):
        return f"upload:{manifest}", str(durable)
    incoming = root / f".{manifest}.{uuid4().hex}.incoming"
    try:
        shutil.copytree(temp_dir, incoming)
        try:
            incoming.rename(durable)
        except OSError:
            if _upload_tree_matches(durable, digests):
                return f"upload:{manifest}", str(durable)
            if durable.exists():
                shutil.rmtree(durable, ignore_errors=True)
            incoming.rename(durable)
    finally:
        if incoming.exists():
            shutil.rmtree(incoming, ignore_errors=True)
    return f"upload:{manifest}", str(durable)


def open_upload_parse(
    owner_id: str, actor_id: str, report_id: str, result_dir: str,
) -> ReportParseTracker:
    """Open an upload parse that the same bytes can reclaim after a crash.

    The checkpoint is recorded before parsing. The next upload of those bytes
    reclaims it and parses again.
    """
    tracker = ReportParseTracker(owner_id, actor_id, report_id, result_dir)
    tracker.open()
    if tracker.execution is not None and tracker.execution.status == "parsing":
        tracker.checkpoint(None, artifact_metadata={"upload_dir": result_dir})
    return tracker


def _begin_upload_parse(owner_id: str, actor_id: str, temp_dir: str) -> ReportParseTracker:
    staged = stage_upload_checkpoint(owner_id, temp_dir)
    if staged is None:
        tracker = ReportParseTracker(
            owner_id, actor_id, uuid4().hex, temp_dir, resumable_checkpoint=False,
        )
        tracker.open()
        return tracker
    report_id, durable = staged
    return open_upload_parse(owner_id, actor_id, report_id, durable)


def _release_upload_checkpoint(tracker: ReportParseTracker | None) -> None:
    """Drop a durable upload copy once its parse has reached a terminal state."""
    if tracker is None or not str(tracker.report_id).startswith("upload:"):
        return
    directory = Path(tracker.result_dir)
    root = runtime_tmp_root() / "report-upload-checkpoints"
    try:
        if directory.is_dir() and not directory.is_symlink() and root in directory.parents:
            shutil.rmtree(directory)
    except OSError:
        logger.exception("Unable to remove upload parse checkpoint")


def suite_log_report_id(abs_path: str) -> str:
    """Stable parse identity for one durable suite log directory."""
    digest = hashlib.sha256(os.path.realpath(abs_path).encode("utf-8")).hexdigest()
    return f"suite-log:{digest}"


def open_suite_log_parse(owner_id: str, actor_id: str, abs_path: str) -> ReportParseTracker:
    """Open the parse for a suite log directory that outlives this request.

    A fresh id cannot reclaim an interrupted read of the same directory.
    The checkpoint is recorded before the logs are read. The next analysis
    of this directory reclaims that checkpoint and reads the logs again.
    """
    tracker = ReportParseTracker(owner_id, actor_id, suite_log_report_id(abs_path), abs_path)
    tracker.open()
    if tracker.execution is not None and tracker.execution.status == "parsing":
        tracker.checkpoint(None, artifact_metadata={"suite_log_dir": abs_path})
    return tracker


@router.post("/api/reports/analyze-log-dir")
async def analyze_suite_log_dir(
    request: Request,
    suite_path: str = Form(...),
    path: str = Form(default=""),
):
    """递归分析套件浏览器选中的本地测试日志目录。

    这是文件级分析入口：路径边界由 _resolve_suite_log_dir 限定在配置的
    suites_path 内，与套件浏览器文件接口面向同一批已认证用户。手工在测
    试机上跑的 tradefed run 不会注册报告记录，因此这里不做报告库可见性
    校验（报告账号分区仍然约束报告列表/详情/下载/删除，见 ADR 0010）。
    """
    principal = require_authenticated_user_when_auth_required(request)
    if principal is not None and not require_permission_reports_read(principal):
        return error_response("reports.read required", 403)
    config = config_manager.load_config()
    abs_path, err = _resolve_suite_log_dir(suite_path, path, config)
    if err:
        return error_response(err, 400)

    if not os.path.isdir(abs_path):
        return error_response(
            "日志目录在 Web 服务器本地不可访问",
            400,
            message=(
                "该路径位于远程测试主机，Web 服务器无法直接读取。"
                "请将报告文件夹打包后通过上传模式分析。"
            ),
        )

    tracker = ReportParseTracker.inactive()
    try:
        if principal is not None:
            tracker = open_suite_log_parse(
                str(principal.resource_owner_id or ""),
                principal_actor_id(request),
                abs_path,
            )
        analyzer = ReportAnalyzer()
        result_dir = _suite_result_dir_for_log_dir(suite_path, abs_path)
        if result_dir:
            result = await run_owned_thread(
                analyzer.analyze_file,
                os.path.join(result_dir, "test_result.xml"),
            )
            if result:
                result["report_type"] = "xml"
                result["report_name"] = os.path.basename(result_dir.rstrip("/")) or "suite result"
                result["result_dir"] = result_dir
        else:
            result = await run_owned_thread(analyzer.analyze_log_dir, abs_path)
    except asyncio.CancelledError:
        tracker.cancel_after_exit()
        raise
    except ApiError as exc:
        tracker.fail("parse_failed")
        return exc.to_response()
    except Exception as e:
        tracker.fail("parse_failed")
        logger.error("[Report Analysis] Suite log-dir analysis failed: %s", redact_sensitive_text(e))
        return error_response("Report analysis failed", 500)

    if not result:
        tracker.fail("unparsed")
        return error_response(
            "未找到可分析的日志",
            400,
            message="所选目录下未找到 host_log_*.txt，无法解析报告。",
        )

    result.setdefault("report_type", "log")
    result.setdefault("report_name", os.path.basename(abs_path.rstrip("/")) or "suite log")
    try:
        tracker.complete()
    except ApiError as exc:
        tracker.fail("parse_failed")
        return exc.to_response()
    return JSONResponse(content={"success": True, "data": result, "mode": "suite_log_dir"})



@router.post("/api/reports/diagnose")
async def diagnose_report_failure(request: ReportDiagnosisRequest, http_request: Request):
    """Expose the shared diagnosis service through the existing API envelope."""
    from .diagnosis_service import ReportDiagnosisPermissionError, diagnose_report

    principal = require_authenticated_user(http_request)
    if not require_permission_reports_read(principal):
        return error_response(
            {"message": "Agent token scope 'reports.read' required", "scope_required": "reports.read"},
            status_code=403,
        )
    try:
        diagnosis = await diagnose_report(request, http_request)
        return success_response(diagnosis, message="Diagnosis complete")
    except HTTPException as exc:
        return error_response(str(exc.detail), status_code=exc.status_code)
    except ReportDiagnosisPermissionError:
        return error_response(
            {"message": "Agent token scope 'reports.read' required", "scope_required": "reports.read"},
            status_code=403,
        )
    except ApiError as exc:
        return exc.to_response()
    except Exception as e:
        database_error = sqlite_dependency_error(e)
        if database_error:
            return database_error.to_response()
        logger.error("Report diagnosis failed: %s", redact_sensitive_text(e), exc_info=True)
        return error_response("Report diagnosis failed", status_code=500)


@router.get("/api/reports/diagnosis/{diagnosis_id}")
async def get_report_diagnosis_receipt(diagnosis_id: str, request: Request):
    """Read a historical receipt, with current report permission rechecked."""
    from .diagnosis_service import ReportDiagnosisPermissionError, get_diagnosis_receipt

    try:
        return success_response(await get_diagnosis_receipt(diagnosis_id, request))
    except ApiError as exc:
        return exc.to_response()
    except HTTPException as exc:
        return error_response(str(exc.detail), status_code=exc.status_code)
    except ReportDiagnosisPermissionError:
        return error_response("reports.read required", status_code=403)


@router.delete("/api/reports/delete")
async def delete_report(
    request: Request,
    report_id: str = Query(default=""),
    timestamp: str = Query(default=""),
):
    """Delete test report (owner or admin only)."""
    principal = require_authenticated_user(request)
    # Report deletion is a human-operator write action — agent
    # tokens are refused outright (no agent scope covers destructive report
    # operations; MCP exposes no delete tool either).
    if getattr(request.state, "auth_method", None) == "agent_token":
        return error_response(
            {"message": "Agent tokens cannot delete reports", "agent_forbidden": True},
            status_code=403,
        )
    require_human_principal_when_auth_required(request)
    try:
        if not report_id and not timestamp:
            return error_response("report_id is required", 400)
        report = (
            test_report_db.get_report(
                report_id,
                owner_id=None if principal.role == "admin" else principal.resource_owner_id,
                include_all=principal.role == "admin",
            )
            if report_id and hasattr(test_report_db, "get_report")
            else get_accessible_report_by_timestamp(
                test_report_db, request, timestamp
            )
        )

        if not report:
            return error_response("Report not found", 404)

        if not can_access_report(request, report):
            logger.warning(
                "[DELETE] Permission denied: %s tried to delete report %s",
                principal_actor_id(request), timestamp,
            )
            return error_response("Report not found", 404)

        result_dir = report.get("result_dir")
        if result_dir and os.path.exists(result_dir):
            if not _is_safe_report_delete_dir(result_dir):
                logger.warning("[DELETE] Refusing unsafe report directory deletion")
                return error_response("Unsafe report directory, refusing to delete files", 400)
            try:
                await asyncio.to_thread(shutil.rmtree, result_dir)
                logger.info("Deleted report directory")
            except Exception as e:
                logger.error("Failed to delete report directory: %s", redact_sensitive_text(e))
                return error_response("Failed to delete report directory", 500)

        success = (
            test_report_db.delete_report_by_id(
                str(report.get("report_id")),
                owner_id=None if principal.role == "admin" else principal.resource_owner_id,
                include_all=principal.role == "admin",
            )
            if report.get("report_id") and hasattr(test_report_db, "delete_report_by_id")
            else test_report_db.delete_report(
                str(report.get("timestamp") or timestamp),
                owner_id=str(report.get("owner_id") or principal.resource_owner_id),
            )
        )
        if success:
            return success_response(message="Report deleted")
        else:
            return error_response("Failed to delete DB record", 500)

    except Exception as e:
        logger.error("Error deleting report: %s", redact_sensitive_text(e))
        return error_response("Failed to delete report", 500)


# ---- merged from uploads.py ----


MAX_REPORT_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024


class ReportUploadTooLargeError(ValueError):
    pass


async def stage_report_uploads(
    files: list[UploadFile],
    temp_dir: str,
    *,
    allow_nested: bool,
) -> list[tuple[str, int]]:
    staged = []
    total = 0
    for uploaded in files:
        if not uploaded.filename:
            continue
        remaining = MAX_REPORT_UPLOAD_BYTES - total
        if remaining <= 0:
            raise ReportUploadTooLargeError('上传文件总大小超过限制')
        path = safe_upload_target_path(
            temp_dir,
            uploaded.filename,
            allow_nested=allow_nested,
        )
        try:
            size = await save_upload_to_path(uploaded, path, remaining)
        except ValueError as exc:
            raise ReportUploadTooLargeError('上传文件总大小超过限制') from exc
        total += size
        staged.append((path, size))
    return staged


@router.get("/api/knowledgebase/search")
async def knowledgebase_search(
    request: Request,
    query: str = Query(..., min_length=1, max_length=256),
    limit: int = Query(8, ge=1, le=20),
):
    """Search the local Redmine-derived GMS knowledge base."""

    require_authenticated_user(request)
    try:
        kb = _get_knowledge_base(request)
        if not kb:
            return success_response({
                "query": query.strip(),
                "results": [],
                "count": 0,
            })
        results = await asyncio.to_thread(
            kb.search_similar,
            query.strip(),
            limit=limit,
        )
        return success_response({
            "query": query.strip(),
            "results": results,
            "count": len(results),
        })
    except Exception as exc:
        logger.error("Knowledge base search failed: %s", redact_sensitive_text(exc))
        return error_response("Knowledge base search failed", status_code=500)


@router.get("/api/knowledgebase/stats")
async def knowledgebase_stats(request: Request):
    """Return local Redmine-derived GMS knowledge base stats."""

    require_authenticated_user(request)
    try:
        kb = _get_knowledge_base(request)
        if not kb:
            return success_response({"stats": {"total": 0, "mature_cases": 0}})
        data = await asyncio.to_thread(lambda: kb.list_case_facts(limit=1))
        mature = await asyncio.to_thread(lambda: kb.list_mature_cases(limit=1))
        return success_response({
            "stats": {
                "total": data.get("total", 0),
                "mature_cases": mature.get("total", 0),
            }
        })
    except Exception as exc:
        logger.error("Knowledge base stats failed: %s", redact_sensitive_text(exc))
        return error_response("Knowledge base stats failed", status_code=500)
