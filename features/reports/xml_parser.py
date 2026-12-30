from __future__ import annotations

import logging

from lxml import etree

from foundation.tradefed.report_type import report_test_type

from .models import TestFailure, TestReport


logger = logging.getLogger(__name__)


# Reports are untrusted. Allow large reports without expanding entities or accessing the network.
_LXML_PARSER = etree.XMLParser(
    remove_blank_text=True,
    huge_tree=True,
    recover=True,
    resolve_entities=False,
    no_network=True,
)


class XMLReportParser:
    """XML报告解析器 - 统一处理test_result.xml解析"""

    def parse_file(self, xml_path: str) -> TestReport | None:
        """解析XML文件"""
        try:
            tree = etree.parse(xml_path, _LXML_PARSER)
            root = tree.getroot()

            return self._parse_root(root)
        except Exception as e:
            logger.error(f"XML解析失败: {e}")
            return None

    def parse_content(self, xml_content: str) -> TestReport | None:
        """解析XML内容字符串"""
        try:
            root = etree.fromstring(xml_content.encode('utf-8'), _LXML_PARSER)

            return self._parse_root(root)
        except Exception as e:
            logger.error(f"XML内容解析失败: {e}")
            return None

    def _parse_root(self, root) -> TestReport | None:
        """解析XML根节点"""
        test_type = self._get_test_type(root)
        device = self._get_device_info(root)
        suite_version = self._get_suite_version(root)
        android_version = self._get_android_version(root)
        start_time = self._get_start_time(root)

        total, pass_count, fail_count = self._get_summary(root)
        modules_done, modules_total = self._get_module_counts(root)
        module_errors = self._parse_module_errors(root)

        failures = self._parse_failures(root)

        pass_rate = f"{(pass_count / total * 100):.2f}%" if total > 0 else "0%"

        return TestReport(
            test_type=test_type,
            device=device,
            suite_version=suite_version,
            android_version=android_version,
            start_time=start_time,
            total=total,
            pass_count=pass_count,
            fail_count=fail_count,
            pass_rate=pass_rate,
            failures=failures,
            modules_done=modules_done,
            modules_total=modules_total,
            module_errors=module_errors,
        )

    @staticmethod
    def _first_attr(element, *names: str) -> str:
        """Return the first non-empty attribute value from *names*, or ''."""
        for name in names:
            val = element.get(name)
            if val:
                return val
        return ''

    def _get_test_type(self, root) -> str:
        build = root.find('.//Build')
        return report_test_type(root.attrib, build.attrib if build is not None else {}) or 'GTS'

    def _get_device_info(self, root) -> str:
        """获取设备信息"""
        val = self._first_attr(root, 'devices')
        if val:
            return val
        build = root.find('.//Build')
        if build is not None:
            return self._first_attr(build, 'device_serial', 'serial')
        return '未知设备'

    def _get_suite_version(self, root) -> str:
        """获取测试套件版本（suite_version，如 16.1_r2）"""
        val = self._first_attr(root, 'suite_version', 'version')
        if val:
            return val
        build = root.find('.//Build')
        if build is not None:
            return self._first_attr(build, 'suite_version', 'version')
        return ''

    def _get_android_version(self, root) -> str:
        """获取Android版本（build_version_release）"""
        val = self._first_attr(root, 'build_version_release', 'android_version', 'AndroidVersion')
        if val:
            return val
        build = root.find('.//Build')
        if build is not None:
            return self._first_attr(build, 'build_version_release')
        return ''

    def _get_start_time(self, root) -> str:
        """获取开始时间"""
        return self._first_attr(root, 'start_display', 'end_display', 'start_time', 'StartTime') or '未知时间'

    def _get_summary(self, root) -> tuple[int, int, int]:
        """获取摘要统计信息"""
        summary = root.find('.//Summary')
        if summary is not None:
            passed = int(summary.get('pass', summary.get('Passed', 0)))
            failed = int(summary.get('failed', summary.get('Failed', 0)))
            total = passed + failed
            return total, passed, failed

        # 如果没有Summary，手动统计
        return self._count_tests(root)

    @staticmethod
    def _parse_non_negative_int(raw: str | None) -> int | None:
        if raw is None or raw == '':
            return None
        try:
            value = int(raw)
        except ValueError:
            return None
        return value if value >= 0 else None

    def _get_module_counts(self, root) -> tuple[int | None, int | None]:
        """提取 <Summary> 中的模块完成进度（modules_done / modules_total）。"""
        summary = root.find('.//Summary')
        if summary is None:
            return None, None
        done = self._parse_non_negative_int(summary.get('modules_done'))
        total = self._parse_non_negative_int(summary.get('modules_total'))
        return done, total

    def _parse_module_errors(self, root, *, limit: int = 20) -> list[dict[str, str]]:
        """提取未完成或带模块级 <Reason> 异常的 <Module> 记录。"""
        errors: list[dict[str, str]] = []
        for module in root.iter('Module'):
            done_attr = (module.get('done') or '').strip().lower()
            reason_elem = module.find('Reason')
            reason = ''
            if reason_elem is not None:
                reason = (reason_elem.get('message') or reason_elem.text or '').strip()
            if done_attr != 'false' and not reason:
                continue
            entry = {
                'module': (module.get('name') or '未知模块').strip(),
                'abi': (module.get('abi') or '').strip(),
                'reason': reason[:500] or 'module did not finish (done=false)',
            }
            errors.append(entry)
            if len(errors) >= limit:
                break
        return errors

    def _count_tests(self, root) -> tuple[int, int, int]:
        """手动统计测试用例"""
        total = 0
        passed = 0
        failed = 0
        for tc in root.iter('Test'):
            total += 1
            result = tc.get('result', 'pass').lower()
            if result == 'pass':
                passed += 1
            elif result == 'fail':
                failed += 1
        return total, passed, failed

    def _parse_failures(self, root) -> list[TestFailure]:
        """解析失败的测试用例"""
        failures = []

        for test_case in root.iter('Test'):
            result_attr = test_case.get('result', test_case.get('Result', 'pass'))
            outcome = test_case.get('outcome', test_case.get('Outcome', ''))

            if result_attr.lower() == 'fail' or outcome.lower() == 'fail':
                module_name = self._get_module_name(test_case)

                test_name = self._get_test_name(test_case)

                reason, stack_trace = self._get_failure_info(test_case)

                full_reason = self._combine_reason_stack(reason, stack_trace)

                failures.append(TestFailure(
                    name=test_name,
                    reason=full_reason,
                    module=module_name,
                    stack_trace=stack_trace
                ))

        return failures

    def _get_module_name(self, test_case) -> str:
        """获取测试所属模块"""
        current = test_case
        while current is not None:
            current = current.getparent()
            if current is None:
                break
            if current.tag == 'Module':
                return current.get('name', '未知模块')
        return '未知模块'

    def _get_test_name(self, test_case) -> str:
        """获取测试用例完整名称"""
        test_name = test_case.get('name', '未知用例')

        # 如果是Test节点，尝试组合完整名称
        if test_case.tag == 'Test':
            parent = test_case.getparent()
            if parent is not None and parent.tag == 'TestCase':
                class_name = parent.get('name', '')
                if class_name and test_name:
                    return f"{class_name}#{test_name}"

        return test_name

    def _get_failure_info(self, test_case) -> tuple[str, str]:
        """获取失败信息"""
        reason = ''
        stack_trace = ''

        failure = test_case.find('Failure')
        if failure is None:
            failure = test_case.find('.//Failure')
        if failure is not None:
            reason = failure.get('message', '')
            if failure.text:
                stack_trace = failure.text.strip()

        if not reason:
            error = test_case.find('Error')
            if error is None:
                error = test_case.find('.//Error')
            if error is not None:
                reason = error.get('message', '')
                if error.text:
                    stack_trace = error.text.strip()

        if not stack_trace:
            stack_elem = test_case.find('.//StackTrace')
            if stack_elem is not None and stack_elem.text:
                stack_trace = stack_elem.text.strip()

        return reason or '无失败原因', stack_trace

    def _combine_reason_stack(self, reason: str, stack_trace: str) -> str:
        """组合失败原因和堆栈，避免重复"""
        if not stack_trace:
            return reason

        stack_lines = stack_trace.strip().split('\n')
        if stack_lines and stack_lines[0].strip() == reason.strip():
            return stack_trace

        if reason in stack_trace:
            return stack_trace

        return f"{reason}\n\n{stack_trace}"


