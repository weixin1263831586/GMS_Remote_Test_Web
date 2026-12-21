"""
报告管理 - 核心业务逻辑

特性:
- 报告内容分析
- 失败用例提取
"""

import logging
import os
import re
from typing import Any

from foundation.config_paths import runtime_tmp_root
from foundation.error_model import ApiError

from .analysis_agent import ReportAnalysisAgent, ReportScanIncompleteError
from .display import report_display_name, tradefed_result_folder_name
from .downloads import _contained_log_dir, _report_suite_root
from .host_parser import HostLogParser
from .repository import test_report_db
from .task_contract import DEVICE_LOG_VERSION, PARSER_VERSION, ReportParseTracker, _sha256_file


logger = logging.getLogger(__name__)


class TestReportManager:
    """
    测试报告管理器

    特性:
    - 报告内容分析
    - 失败用例提取
    """

    def __init__(self):
        """初始化报告管理器"""
        self.test_report_db = test_report_db
        self.host_log_parser = HostLogParser()

    def analyze_report(
        self,
        report_timestamp: str,
        *,
        report_id: str = '',
        owner_id: str | None = None,
        include_all: bool = False,
        actor_id: str = '',
        task_owner_id: str = '',
    ) -> dict[str, Any] | None:
        """Analyze a persisted test report under an explicit tracked Actor execution."""
        if not str(actor_id or '').strip():
            raise ApiError.forbidden('Report parse requires an explicit acting principal')
        return self._analyze_report_impl(
            report_timestamp,
            report_id=report_id,
            owner_id=owner_id,
            include_all=include_all,
            actor_id=actor_id,
            task_owner_id=task_owner_id,
            tracked=True,
        )

    def parse_report_untracked(
        self,
        report_timestamp: str,
        *,
        report_id: str = '',
        owner_id: str | None = None,
        include_all: bool = False,
    ) -> dict[str, Any] | None:
        """Pure isolated report parse for offline tools and unit tests without TaskRegistry."""
        return self._analyze_report_impl(
            report_timestamp,
            report_id=report_id,
            owner_id=owner_id,
            include_all=include_all,
            tracked=False,
        )

    def _analyze_report_impl(
        self,
        report_timestamp: str,
        *,
        report_id: str = '',
        owner_id: str | None = None,
        include_all: bool = False,
        actor_id: str = '',
        task_owner_id: str = '',
        tracked: bool = True,
    ) -> dict[str, Any] | None:
        """Shared report bundle parsing core for tracked and untracked callers."""
        tracker = ReportParseTracker.inactive()
        try:
            report = (
                self.test_report_db.get_report(
                    report_id,
                    owner_id=owner_id,
                    include_all=include_all,
                )
                if report_id and hasattr(self.test_report_db, 'get_report')
                else self.test_report_db.get_report_by_timestamp(
                    report_timestamp,
                    owner_id=owner_id,
                    include_all=include_all,
                )
            )
            if not report:
                logger.warning(f'Report not found: {report_timestamp}')
                return None
            report_timestamp = str(report.get('timestamp') or report_timestamp)
            display_name = report_display_name(report)

            result_dir = report.get('result_dir')
            if not result_dir or not os.path.exists(result_dir):
                logger.warning(f'Report directory not found: {result_dir}')
                return None

            related_paths = [result_dir]
            android_suite_dir = os.path.dirname(os.path.dirname(result_dir))
            run_folder = (
                tradefed_result_folder_name(
                    display_name,
                    report.get('source_timestamp'),
                    report_timestamp,
                )
                or report_timestamp
            )
            log_dir_candidate = os.path.join(android_suite_dir, 'logs', run_folder)
            if os.path.exists(log_dir_candidate):
                related_paths.append(log_dir_candidate)

            summary_content = ''
            log_dir = None
            inv_dir = None
            inv_summary = os.path.join(result_dir, 'invocation_summary.txt')
            if os.path.exists(inv_summary):
                try:
                    with open(inv_summary, encoding='utf-8', errors='replace') as f:
                        summary_content = f.read()
                except Exception as e:
                    logger.error(f'Error reading invocation summary: {e}')

            # LOG DIRECTORY 同时供主机日志和错误提取使用。
            if summary_content:
                log_dir_match = re.search(r'LOG DIRECTORY\s*:\s*(/[^\s]+)', summary_content)
                if log_dir_match:
                    # Summary text is untrusted: the declared directory is
                    # only honored inside the report suite root (prefers the
                    # recorded suite_path, falls back to the trusted
                    # result_dir layout); anything else is ignored.
                    log_dir = _contained_log_dir(report, result_dir, log_dir_match.group(1).strip())
                    if log_dir and os.path.isdir(log_dir):
                        inv_dirs = [
                            d
                            for d in os.listdir(log_dir)
                            if d.startswith('inv_') and os.path.isdir(os.path.join(log_dir, d))
                        ]
                        if inv_dirs:
                            # inv_* 本身也可能是指向套件根外的 symlink：
                            # realpath 后仍须收容在套件根内，否则忽略。
                            confined_inv = _contained_log_dir(
                                report,
                                result_dir,
                                os.path.join(log_dir, inv_dirs[0]),
                            )
                            if confined_inv:
                                inv_dir = confined_inv

            extra_input_paths = list(related_paths[1:])
            if inv_dir and inv_dir not in extra_input_paths:
                extra_input_paths.append(inv_dir)

            tracker = (
                ReportParseTracker.inactive()
                if not tracked
                else ReportParseTracker(
                    str(task_owner_id or report.get('owner_id') or owner_id or ''),
                    str(actor_id or ''),
                    str(report.get('report_id') or report_timestamp),
                    str(result_dir),
                    input_paths=extra_input_paths,
                    parser_version=PARSER_VERSION,
                    device_log_version=DEVICE_LOG_VERSION,
                )
            )
            tracker.open()

            result = ReportAnalysisAgent(temp_dir=str(runtime_tmp_root())).analyze_paths(related_paths)
            if not result:
                logger.error('Failed to analyze report bundle')
                tracker.fail('unparsed')
                return None

            analysis = {
                'report_name': display_name,
                'summary': result.get('summary', {}),
                'details': {
                    'device': result.get('details', {}).get('device', ''),
                    'suite_version': result.get('details', {}).get('suite_version', ''),
                    'android_version': result.get('details', {}).get('android_version', ''),
                    'start_time': result.get('details', {}).get('start_time', ''),
                    'test_type': result.get('details', {}).get('test_type', ''),
                    'soc_platform': result.get('details', {}).get('soc_platform', ''),
                },
                'failures': result.get('failures', []),
            }

            for key in ('analysis_sources', 'failures_html', 'host_log_errors', 'device_log_errors'):
                if key in result:
                    analysis[key] = result[key]

            tracker.checkpoint(
                analysis.get('summary') or {},
                artifact_metadata={
                    'failure_count': len(analysis.get('failures') or []),
                    'sources': sorted((analysis.get('analysis_sources') or {}).keys())
                    if isinstance(analysis.get('analysis_sources'), dict)
                    else [],
                },
            )

            # 如果 XML 显示 0 个测试，从 host_log 中提取模块执行失败信息
            if analysis['summary'].get('total', 0) == 0 and not result.get('failures'):
                logger.info('No tests found in XML, checking host_log for module failures')
                if inv_dir:
                    log_result = self.host_log_parser.parse_log_dir(inv_dir)
                    if log_result:
                        analysis['summary']['total'] = log_result.total
                        analysis['summary']['pass'] = log_result.pass_count
                        analysis['summary']['failed'] = log_result.fail_count
                        analysis['failures'] = [
                            {'name': f.name, 'reason': f.reason, 'module': f.module} for f in log_result.failures
                        ]
                        logger.info(f'Extracted {len(log_result.failures)} module failures from host_log')

            failures_html = os.path.join(result_dir, 'test_result_failures_suite.html')
            if os.path.exists(failures_html):
                try:
                    with open(failures_html, encoding='utf-8', errors='replace') as f:
                        failures_content = f.read()
                    analysis['failures_html'] = self._parse_failures_html(failures_content)
                except Exception as e:
                    logger.error(f'Error parsing failures HTML: {e}')

            if inv_dir:
                # 单次遍历收集所有日志文件；单文件级的 symlink 出根
                # （realpath 解析）同样跳过，纵深防御。
                suite_root = _report_suite_root(report, result_dir)
                host_log_path = None
                device_log_path = None
                for f in os.listdir(inv_dir):
                    if suite_root:
                        resolved = os.path.realpath(os.path.join(inv_dir, f))
                        if resolved != suite_root and not resolved.startswith(suite_root + os.sep):
                            continue
                    if f.startswith('host_log') and f.endswith('.txt'):
                        host_log_path = os.path.join(inv_dir, f)
                    elif f.startswith('device_logcat_test') and f.endswith('.txt'):
                        device_log_path = os.path.join(inv_dir, f)

                if host_log_path:
                    try:
                        with open(host_log_path, encoding='utf-8', errors='replace') as f:
                            host_log_content = f.read()
                        analysis['host_log_errors'] = self._extract_log_errors(host_log_content, 'host')
                    except Exception as e:
                        logger.error(f'Error reading host log: {e}')

                if device_log_path:
                    from pathlib import Path

                    tracker.begin_device_log(
                        artifact_metadata={
                            'device_log_name': os.path.basename(device_log_path),
                            'device_log_sha256': _sha256_file(Path(device_log_path)),
                        }
                    )
                    try:
                        with open(device_log_path, encoding='utf-8', errors='replace') as f:
                            device_log_content = f.read()
                        analysis['device_log_errors'] = self._extract_log_errors(device_log_content, 'device')
                    except Exception as e:
                        logger.error(f'Error reading device log: {e}')

            tracker.complete(
                artifact_metadata={
                    'failure_count': len(analysis.get('failures') or []),
                    'has_host_log_errors': bool(analysis.get('host_log_errors')),
                    'has_device_log_errors': bool(analysis.get('device_log_errors')),
                }
            )
            return analysis
        except ReportScanIncompleteError:
            tracker.fail('incomplete')
            raise
        except ApiError:
            tracker.fail('registration')
            raise
        except Exception as e:
            tracker.fail('parse_failed')
            logger.error(f'Error analyzing report: {e}')
            return None

    def analyze_report_by_id(
        self,
        report_id: str,
        *,
        owner_id: str | None = None,
        include_all: bool = False,
        actor_id: str = '',
        task_owner_id: str = '',
    ) -> dict[str, Any] | None:
        """Analyze one exact durable report record."""

        return self.analyze_report(
            '',
            report_id=report_id,
            owner_id=owner_id,
            include_all=include_all,
            actor_id=actor_id,
            task_owner_id=task_owner_id,
        )

    def _parse_failures_html(self, html_content: str) -> dict[str, Any]:
        """解析失败用例 HTML"""
        try:
            failures = []
            test_name_pattern = r'<td class="testname">([^<]+)</td>'
            test_names = re.findall(test_name_pattern, html_content)

            details_pattern = r'<div class="details">(.*?)</div>'
            details_list = re.findall(details_pattern, html_content, re.DOTALL)

            for i, test_name in enumerate(test_names[:50]):
                failure_msg = ''
                if i < len(details_list):
                    failure_msg = re.sub(r'<[^>]+>', '', details_list[i])
                    failure_msg = failure_msg.replace('&nbsp;', ' ').replace('&#39;', "'").replace('&quot;', '"')
                    failure_msg = ' '.join(failure_msg.split())

                if failure_msg or 'failed' in test_name.lower():
                    failures.append({'test_name': test_name.strip(), 'message': failure_msg})

            return {'failures': failures}
        except Exception as e:
            logger.error(f'Error parsing failures HTML: {e}')
            return {'failures': []}

    def _extract_log_errors(self, log_content: str, log_type: str) -> dict[str, Any]:
        """从日志中提取错误"""
        try:
            stack_traces = []

            if log_type == 'host':
                # 提取 ModuleListener FAILURE 块
                module_listener_pattern = r'(?:\d{2}-\d{2} \d{2}:\d{2}:\d{2}) I/ModuleListener:.*?FAILURE:.*?(?=\n\d{2}-\d{2} \d{2}:\d{2}:\d{2}|$)'
                blocks = re.findall(module_listener_pattern, log_content, re.MULTILINE | re.DOTALL)
                stack_traces.extend(blocks[:5])

                # 提取 ConsoleReporter 失败
                console_pattern = r'(?:\d{2}-\d{2} \d{2}:\d{2}:\d{2}) I/ConsoleReporter:.*?fail:.*?(?=\n\d{2}-\d{2} \d{2}:\d{2}:\d{2}|$)'
                matches = re.findall(console_pattern, log_content, re.MULTILINE)
                stack_traces.extend(matches[:5])

                # 提取 HarnessRuntimeException
                harness_pattern = r'HarnessRuntimeException\[[A-Z_]+\|\d+\|[A-Z_]+\]:\s*([^\n]+)'
                harness_errors = re.findall(harness_pattern, log_content)
                for err in harness_errors[:3]:
                    stack_traces.append(f'Module execution failed: {err.strip()}')

                # 提取一般性 TestInvocation 错误
                if not stack_traces:
                    invocation_errors = re.findall(r'E/TestInvocation: ([^\n]+)', log_content)
                    stack_traces.extend([f'Test invocation error: {err.strip()}' for err in invocation_errors[:2]])

            elif log_type == 'device':
                # 提取 FATAL EXCEPTION（限制搜索范围，避免大文件超时）
                lines = log_content.split('\n')
                fatal_lines = [i for i, line in enumerate(lines) if 'FATAL EXCEPTION' in line]
                for idx in fatal_lines[:3]:
                    # 收集异常堆栈（最多 20 行）
                    block = '\n'.join(lines[idx : min(idx + 20, len(lines))])
                    if block.strip():
                        stack_traces.append(block[:500])

            seen = set()
            unique_errors = []
            for error in stack_traces[:50]:
                error_key = re.sub(r'\s+', ' ', error).strip()
                if error_key not in seen and len(error_key) > 50:
                    seen.add(error_key)
                    unique_errors.append(error_key[:800])

            return {'errors': unique_errors, 'total_errors': len(unique_errors)}
        except Exception as e:
            logger.error(f'Error extracting log errors: {e}')
            return {'errors': [], 'total_errors': 0}


test_report_manager = TestReportManager()
