"""Dedicated agent capability for GMS/CTS/VTS report attachment analysis."""

from __future__ import annotations

import logging
import os
import re
import shutil
import stat
import tarfile
import tempfile
import zipfile
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from foundation.archives import (
    UPLOAD_ARCHIVE_EXTENSIONS,
    copy_archive_member,
    safe_extract_member_path,
)
from foundation.processes import run_checked_command
from foundation.task_lifecycle import TaskResourceScope

from .host_parser import HostLogParser
from .models import TestReport
from .xml_parser import XMLReportParser


logger = logging.getLogger(__name__)


class ReportScanIncompleteError(ValueError):
    """The report attachment inventory was truncated and is not trustworthy."""


class ReportAnalysisAgent:
    """Analyze report attachments by recursively expanding containers and selecting useful artifacts."""

    _DEVICE_LOG_RE = re.compile(r"device_logcat_test.*\.txt$", re.IGNORECASE)
    _SOC_PATTERNS = (
        re.compile(r"\b(RK\d{4}[A-Za-z0-9]*)\b", re.IGNORECASE),
        re.compile(r"\bro\.board\.platform\s*[:=]\s*(rk\d{4}[A-Za-z0-9]*)\b", re.IGNORECASE),
        re.compile(r"\bro\.product\.board\s*[:=]\s*(RK\d{4}[A-Za-z0-9]*)\b", re.IGNORECASE),
    )
    _ANDROID_PATTERNS = (
        re.compile(r"\bbuild_version_release\s*[:=]\s*([A-Za-z0-9._-]+)", re.IGNORECASE),
        re.compile(r"\bro\.build\.version\.release\s*[:=]\s*([A-Za-z0-9._-]+)", re.IGNORECASE),
        re.compile(r"\bAndroid\s*([0-9]+(?:\.[0-9]+)?)\b", re.IGNORECASE),
    )
    _SUITE_PATTERNS = (
        re.compile(r"\bsuite_version\s*[:=]\s*([A-Za-z0-9._-]+)", re.IGNORECASE),
        re.compile(r"\bandroid-(?:cts|gts|vts)-([0-9]+(?:\.[0-9]+)?(?:_r\d+)?)\b", re.IGNORECASE),
    )
    _TEST_TYPE_PATTERNS = (
        re.compile(r"\b(android-)?(CTS|GTS|VTS|STS|ATS|XTS)\b", re.IGNORECASE),
    )

    def __init__(self, temp_dir: str | None = None, max_depth: int = 6, max_files: int = 2000):
        from foundation.config_paths import runtime_tmp_root

        self.temp_dir = temp_dir or str(runtime_tmp_root())
        self.max_depth = max_depth
        self.max_files = max_files
        self.xml_parser = XMLReportParser()
        self.host_log_parser = HostLogParser()
        self._incomplete_reason = ""

    def analyze_path(self, path: str) -> dict[str, Any] | None:
        """Analyze one file or directory path."""
        return self.analyze_paths([path])

    def analyze_paths(self, paths: Sequence[str]) -> dict[str, Any] | None:
        """Analyze one or more local files/directories as a single report bundle."""
        self._incomplete_reason = ""
        if os.path.isdir(self.temp_dir):
            workspace_parent = self.temp_dir
        else:
            # 传入的 workspace 根不存在时回落到运行时临时根，避免写到系统 /tmp。
            from foundation.config_paths import runtime_tmp_root

            workspace_parent = str(runtime_tmp_root())
        workspace = tempfile.mkdtemp(prefix="report_agent_", dir=workspace_parent)
        cleanup = TaskResourceScope("report-analysis")
        cleanup.defer("report workspace", lambda: shutil.rmtree(workspace))
        try:
            files: list[str] = []
            seen_archives: set[str] = set()
            for path in paths:
                if path and os.path.exists(path):
                    self._expand_entry(path, workspace, files, seen_archives, depth=0)
            if self._incomplete_reason:
                # A failure or XML report may sit outside the traversal budget.
                # Do not silently present the subset as a complete report.
                raise ReportScanIncompleteError(self._incomplete_reason)
            if not files:
                return None
            return self._analyze_expanded_files(files)
        finally:
            for step, error in cleanup.release():
                if not isinstance(error, Exception):
                    raise error
                logger.debug("Report cleanup failed (%s): %s", step, type(error).__name__)

    def _expand_entry(
        self,
        path: str,
        workspace: str,
        files: list[str],
        seen_archives: set[str],
        depth: int,
    ) -> None:
        if self._incomplete_reason:
            return
        if len(files) >= self.max_files:
            self._incomplete_reason = (
                f"报告扫描文件数量超过 {self.max_files} 个上限，结果不完整；"
                "请精简附件或分批分析，不要将部分结果当作完整报告"
            )
            return
        if depth > self.max_depth:
            self._incomplete_reason = (
                f"报告嵌套压缩包超过 {self.max_depth} 层上限，结果不完整；"
                "请解压或精简嵌套层级后重新分析"
            )
            logger.warning("Report archive nesting exceeds max_depth=%s", self.max_depth)
            return

        if os.path.isdir(path):
            for root, dirs, filenames in os.walk(path):
                dirs[:] = [d for d in dirs if d not in {"__MACOSX"}]
                for filename in filenames:
                    self._expand_entry(os.path.join(root, filename), workspace, files, seen_archives, depth)
                    if self._incomplete_reason:
                        return
            return

        if self._is_archive(path):
            archive_key = os.path.abspath(path)
            if archive_key in seen_archives:
                return
            seen_archives.add(archive_key)
            extract_dir = tempfile.mkdtemp(prefix=f"layer_{depth}_", dir=workspace)
            if self._extract_archive(path, extract_dir):
                self._expand_entry(extract_dir, workspace, files, seen_archives, depth + 1)
            return

        files.append(path)

    def _is_archive(self, path: str) -> bool:
        lower = path.lower()
        if lower.endswith(".zip"):
            return zipfile.is_zipfile(path)
        if lower.endswith((".tar", ".tar.gz", ".tgz", ".tar.bz2")):
            return tarfile.is_tarfile(path)
        if lower.endswith((".rar", ".7z")):
            return True
        return bool(lower.endswith(UPLOAD_ARCHIVE_EXTENSIONS))

    def _extract_archive(self, archive_path: str, target_dir: str) -> bool:
        lower = archive_path.lower()
        try:
            if lower.endswith(".zip"):
                self._extract_zip(archive_path, target_dir)
                return True
            if lower.endswith((".tar", ".tar.gz", ".tgz", ".tar.bz2")):
                self._extract_tar(archive_path, target_dir)
                return True
            if lower.endswith((".rar", ".7z")):
                self._extract_with_7z(archive_path, target_dir)
                return True
        except Exception as exc:
            logger.warning("Failed to extract report archive %s: %s", archive_path, exc)
        return False

    def _extract_zip(self, archive_path: str, target_dir: str) -> None:
        budget: dict[str, int] = {}
        with zipfile.ZipFile(archive_path, "r") as zf:
            for member in zf.infolist():
                mode = member.external_attr >> 16
                if stat.S_ISLNK(mode):
                    raise ValueError(
                        f"压缩包包含不安全符号链接: {member.filename}"
                    )
                target = safe_extract_member_path(target_dir, member.filename)
                if member.is_dir():
                    os.makedirs(target, exist_ok=True)
                    continue
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with zf.open(member) as src, open(target, "wb") as dst:
                    copy_archive_member(src, dst, budget)

    def _extract_tar(self, archive_path: str, target_dir: str) -> None:
        budget: dict[str, int] = {}
        with tarfile.open(archive_path, "r:*") as tf:
            for member in tf.getmembers():
                target = safe_extract_member_path(target_dir, member.name)
                if member.isdir():
                    os.makedirs(target, exist_ok=True)
                    continue
                if not member.isfile():
                    continue
                os.makedirs(os.path.dirname(target), exist_ok=True)
                src = tf.extractfile(member)
                if src:
                    with src, open(target, "wb") as dst:
                        copy_archive_member(src, dst, budget)

    def _extract_with_7z(self, archive_path: str, target_dir: str) -> None:
        command = "rar" if archive_path.lower().endswith(".rar") and shutil.which("rar") else "7z"
        if not shutil.which(command):
            raise RuntimeError(f"{command} command not found")
        from foundation.archives import preflight_system_archive as _preflight_system_archive

        _preflight_system_archive(archive_path, target_dir, command)
        args = [command, "x", "-y", archive_path, target_dir + os.sep] if command == "rar" else [
            command,
            "x",
            "-y",
            f"-o{target_dir}",
            archive_path,
        ]
        run_checked_command(args, timeout=120, check=True)
        # System rar/7z bypass the zip/tar safety layer; enforce the same
        # constraints post-extraction (symlinks, path traversal, bombs).
        from foundation.archives import enforce_post_extraction_safety as _enforce_post_extraction_safety
        _enforce_post_extraction_safety(target_dir)

    def _analyze_expanded_files(self, files: list[str]) -> dict[str, Any] | None:
        xml_report = self._parse_first_xml(files)
        host_logs = self._host_log_files(files)
        device_logs = self._device_log_files(files)
        host_reports = self._parse_host_logs(host_logs)

        report = xml_report or (host_reports[0] if host_reports else None)
        if not report:
            return None

        result = self._report_to_dict(report)
        if xml_report and xml_report.total == 0 and host_reports:
            result = self._report_to_dict(host_reports[0])
        elif xml_report and host_reports:
            # XML supplies canonical case data; host_log supplies the exact
            # timestamped FAILURE block. Preserve both without synthesizing logs.
            self._attach_original_host_logs(result["failures"], host_reports)

        self._enrich_details(result, files, host_reports)
        result["analysis_sources"] = {
            "test_result_xml": self._relative_sources(files, self._xml_files(files)),
            "failures_html": self._relative_sources(files, self._failure_html_files(files)),
            "test_result_html": self._relative_sources(files, self._result_html_files(files)),
            "host_logs": self._relative_sources(files, host_logs),
            "device_logs": self._relative_sources(files, device_logs),
        }
        failures_html = self._parse_failures_html_files(files)
        if failures_html["failures"]:
            result["failures_html"] = failures_html
        result["host_log_errors"] = self._extract_log_errors_from_files(host_logs, "host")
        result["device_log_errors"] = self._extract_log_errors_from_files(device_logs, "device")
        return result

    @staticmethod
    def _attach_original_host_logs(
        failures: list[dict[str, Any]], host_reports: list[TestReport],
    ) -> None:
        """Associate XML failures with unmodified host_log blocks by case name.

        Identical names can occur in multiple retries or modules. Never attach
        an arbitrary log when the matching raw evidence is ambiguous.
        """
        by_name: dict[str, list[Any]] = {}
        for host_report in host_reports:
            for host_failure in host_report.failures:
                if host_failure.raw_log:
                    by_name.setdefault(host_failure.name, []).append(host_failure)

        for failure in failures:
            candidates = by_name.get(str(failure.get("name") or ""), [])
            if not candidates:
                continue
            # A shared method name is insufficient to prove that a raw log
            # belongs to the XML module. Suite-level host tags (CTS/GTS/VTS)
            # remain valid when there is no detailed host module name.
            module = str(failure.get("module") or "")
            if module:
                exact = [item for item in candidates if item.module == module]
                if exact:
                    candidates = exact
                else:
                    generic = [
                        item for item in candidates
                        if str(item.module or "").casefold() in {
                            "", "unknown", "未知模块", "cts", "gts", "vts", "sts", "mts", "ats",
                        }
                    ]
                    if not generic:
                        continue
                    candidates = generic
            xml_reason = str(failure.get("reason") or "").strip()
            # A report can contain several retry attempts of the same case.
            # Prefer an attempt whose error text matches the XML failure.
            # Otherwise, never bind an unrelated retry just by test name.
            if xml_reason and xml_reason != "无失败原因":
                first_line = next((part.strip() for part in xml_reason.splitlines() if part.strip()), "")
                matching_reason = [
                    item for item in candidates
                    if (
                        first_line[:120] in item.reason
                        or (item.reason.splitlines()[0][:120] in xml_reason if item.reason else False)
                    )
                ]
                if not matching_reason:
                    continue
                candidates = matching_reason
            elif len(candidates) > 1:
                # More than one retry with no usable error fingerprint.
                continue
            # Several retries can share exactly the same failure. In that
            # case show the latest matching *real* host_log entry, not an
            # invented prefix or an empty XML-only stack.
            failure["raw_log"] = max(
                candidates,
                key=lambda item: (item.raw_log[:14] if re.match(
                    r"^\d{2}-\d{2} \d{2}:\d{2}:\d{2}", item.raw_log,
                ) else "", item.raw_log),
            ).raw_log

    def _parse_first_xml(self, files: list[str]) -> TestReport | None:
        for path in self._xml_files(files):
            report = self.xml_parser.parse_file(path)
            if report:
                return report
        return None

    def _parse_host_logs(self, host_logs: list[str]) -> list[TestReport]:
        reports = []
        for path in host_logs:
            try:
                content = Path(path).read_text(encoding="utf-8", errors="ignore")
            except Exception as exc:
                logger.debug("Failed to read host log %s: %s", path, exc)
                continue
            report = self.host_log_parser.parse_content(content, os.path.dirname(path))
            if report:
                reports.append(report)
        return reports

    def _xml_files(self, files: list[str]) -> list[str]:
        return sorted(
            [p for p in files if os.path.basename(p) == "test_result.xml"],
            key=lambda p: (0 if "/results/" in p.replace("\\", "/") else 1, len(p), p),
        )

    def _failure_html_files(self, files: list[str]) -> list[str]:
        return sorted([p for p in files if os.path.basename(p) == "test_result_failures_suite.html"])

    def _result_html_files(self, files: list[str]) -> list[str]:
        return sorted([p for p in files if os.path.basename(p) == "test_result.html"])

    def _host_log_files(self, files: list[str]) -> list[str]:
        return sorted([p for p in files if HostLogParser._is_host_log_filename(os.path.basename(p))])

    def _device_log_files(self, files: list[str]) -> list[str]:
        return sorted([p for p in files if self._DEVICE_LOG_RE.match(os.path.basename(p))])

    def _relative_sources(self, all_files: list[str], selected: Iterable[str]) -> list[str]:
        if not all_files:
            return []
        common = os.path.commonpath([os.path.abspath(p) for p in all_files])
        return [os.path.relpath(path, common).replace("\\", "/") for path in selected]

    def _parse_failures_html_files(self, files: list[str]) -> dict[str, Any]:
        failures: list[dict[str, str]] = []
        for path in self._failure_html_files(files):
            try:
                content = Path(path).read_text(encoding="utf-8", errors="ignore")
            except Exception as exc:
                logger.debug("Failed to read failures html %s: %s", path, exc)
                continue
            failures.extend(self._parse_failures_html(content))
        return {"failures": failures[:100]}

    def _parse_failures_html(self, html_content: str) -> list[dict[str, str]]:
        test_names = re.findall(r'<td class="testname">([^<]+)</td>', html_content)
        details_list = re.findall(r'<div class="details">([^<]*(?:<[^>]+>[^<]*</[^>]+>[^<]*)*)</div>', html_content, re.DOTALL)
        failures = []
        for index, test_name in enumerate(test_names[:100]):
            message = ""
            if index < len(details_list):
                message = re.sub(r"<[^>]+>", "", details_list[index])
                message = message.replace("&nbsp;", " ").replace("&#39;", "'").replace("&quot;", '"')
                message = " ".join(message.split())
            failures.append({"test_name": test_name.strip(), "message": message})
        return failures

    def _extract_log_errors_from_files(self, log_files: list[str], log_type: str) -> dict[str, Any]:
        errors: list[str] = []
        for path in log_files:
            try:
                content = Path(path).read_text(encoding="utf-8", errors="ignore")
            except Exception as exc:
                logger.debug("Failed to read %s log %s: %s", log_type, path, exc)
                continue
            errors.extend(self._extract_log_errors(content, log_type))
        unique = []
        seen = set()
        for error in errors:
            key = re.sub(r"\s+", " ", error).strip()
            if key and key not in seen:
                seen.add(key)
                unique.append(key[:800])
        return {"errors": unique[:50], "total_errors": len(unique)}

    def _extract_log_errors(self, log_content: str, log_type: str) -> list[str]:
        if log_type == "host":
            errors = re.findall(r"(?:FAILURE:|ASSUMPTION_FAILURE:|E/TestInvocation:|HarnessRuntimeException)[^\n]*(?:\n(?!\d{2}-\d{2} )[^\n]+){0,8}", log_content)
            if errors:
                return [err.strip() for err in errors]
            return [line.strip() for line in log_content.splitlines() if " fail:" in line.lower() or " error" in line.lower()][:20]

        lines = log_content.splitlines()
        blocks = []
        for index, line in enumerate(lines):
            if "FATAL EXCEPTION" in line or ("AndroidRuntime" in line and ("Exception" in line or "Error" in line)):
                blocks.append("\n".join(lines[index : min(index + 20, len(lines))]).strip())
        return blocks

    def _enrich_details(self, result: dict[str, Any], files: list[str], host_reports: list[TestReport]) -> None:
        details = result.setdefault("details", {})
        sampled_text = self._sample_text(files)
        details["android_version"] = details.get("android_version") or self._first_match(sampled_text, self._ANDROID_PATTERNS)
        details["suite_version"] = details.get("suite_version") or self._first_match(sampled_text, self._SUITE_PATTERNS)
        details["soc_platform"] = self._normalize_soc(self._first_match(sampled_text, self._SOC_PATTERNS))
        if not details.get("test_type"):
            details["test_type"] = self._detect_test_type(sampled_text, host_reports)

    def _sample_text(self, files: list[str]) -> str:
        interesting = self._xml_files(files) + self._host_log_files(files) + self._result_html_files(files)
        chunks = []
        for path in interesting[:20]:
            try:
                with open(path, "rb") as f:
                    chunks.append(f.read(256 * 1024).decode("utf-8", errors="ignore"))
            except Exception as exc:
                logger.debug("Failed to sample report text from %s: %s", path, exc)
                continue
        return "\n".join(chunks)

    def _first_match(self, text: str, patterns: Sequence[re.Pattern[str]]) -> str:
        for pattern in patterns:
            match = pattern.search(text or "")
            if match:
                return match.group(match.lastindex or 1)
        return ""

    def _normalize_soc(self, value: str) -> str:
        return value.upper() if value else ""

    def _detect_test_type(self, text: str, host_reports: list[TestReport]) -> str:
        for report in host_reports:
            if report.test_type and report.test_type != "UNKNOWN":
                return report.test_type
        value = self._first_match(text, self._TEST_TYPE_PATTERNS)
        if value:
            return value.upper().replace("ANDROID-", "")
        return "UNKNOWN"

    def _report_to_dict(self, report: TestReport) -> dict[str, Any]:
        return {
            "summary": {
                "total": report.total,
                "pass": report.pass_count,
                "fail": report.fail_count,
                "pass_rate": report.pass_rate,
            },
            "details": {
                "test_type": report.test_type,
                "device": report.device,
                "suite_version": report.suite_version,
                "android_version": report.android_version,
                "start_time": report.start_time,
            },
            "failures": [
                {
                    "name": failure.name,
                    "reason": failure.reason,
                    "module": failure.module,
                    "stack_trace": failure.stack_trace,
                    "raw_log": failure.raw_log,
                }
                for failure in report.failures
            ],
        }
