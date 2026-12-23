from __future__ import annotations

import logging
import os
import re

from .models import TestFailure, TestReport


logger = logging.getLogger(__name__)

class HostLogParser:
    """HostLog解析器 - 统一处理CTS/VTS/GTS等测试套件的host_log分析"""

    def parse_log_dir(self, log_dir: str) -> TestReport | None:
        """解析日志目录"""
        try:
            host_log_path = self._find_host_log(log_dir)
            if not host_log_path:
                return None

            with open(host_log_path, encoding='utf-8', errors='ignore') as f:
                log_content = f.read()

            return self._parse_log_content(log_content, log_dir)
        except Exception as e:
            logger.error(f"HostLog解析失败: {e}")
            return None

    def parse_content(self, log_content: str, log_dir: str = '') -> TestReport | None:
        """解析已读取的host_log内容。"""
        try:
            return self._parse_log_content(log_content, log_dir)
        except Exception as e:
            logger.error(f"HostLog内容解析失败: {e}")
            return None

    # 主机日志文件名前缀按优先级排序，数值越小越优先。
    _HOST_LOG_PREFIXES = (
        'host_log_',
        'invoc_complete_host_log_',
        'end_host_log_',
        'host_log',
    )

    @classmethod
    def _is_host_log_filename(cls, filename: str) -> bool:
        """Check whether a filename matches any known host-log convention."""
        lower = filename.lower()
        return (lower.endswith(('.txt', '.log')) or lower == 'host_log') and any(
            lower.startswith(p) for p in cls._HOST_LOG_PREFIXES
        )

    def _find_host_log(self, log_dir: str) -> str | None:
        """查找host_log文件"""
        candidates = []
        for root, _dirs, files in os.walk(log_dir):
            for file in files:
                if self._is_host_log_filename(file):
                    candidates.append(os.path.join(root, file))
        if not candidates:
            return None

        def priority(path: str) -> tuple:
            name = os.path.basename(path).lower()
            for idx, prefix in enumerate(self._HOST_LOG_PREFIXES):
                if name.startswith(prefix):
                    return (idx, name)
            return (len(self._HOST_LOG_PREFIXES), name)

        return sorted(candidates, key=priority)[0]

    def _parse_log_content(self, log_content: str, log_dir: str) -> TestReport | None:
        """解析日志内容"""
        test_type = self._extract_test_type(log_content, log_dir)

        device = self._extract_device_info(log_content)

        android_version = self._extract_android_version(log_content)
        suite_version = "Unknown"

        start_time = self._extract_start_time(log_content, log_dir)

        failures = self._extract_failures(log_content)

        total, pass_count, fail_count = self._generate_summary(log_content)

        # 如果统计信息不准确，使用实际提取的失败数修正
        if len(failures) > fail_count:
            fail_count = len(failures)
            total = pass_count + fail_count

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
            failures=failures
        )

    def _extract_test_type(self, log_content: str, log_dir: str) -> str:
        """提取测试类型"""
        dir_name = os.path.basename(log_dir).lower()
        lower_content = log_content.lower()
        for pattern, label in (
            (r'cts[-_]on[-_]gsi', 'CTS-ON-GSI'),
            (r'gts[-_]interactive', 'GTS-INTERACTIVE'),
            (r'gts[-_]root', 'GTS-ROOT'),
            (r'\bapts\b', 'APTS'),
        ):
            if re.search(pattern, dir_name) or re.search(pattern, lower_content):
                return label
        for suite in ('CTS', 'VTS', 'GTS', 'STS'):
            if suite.lower() in dir_name:
                return suite
        for suite in ('VTS', 'CTS', 'GTS', 'STS'):
            if re.search(rf'(?:\b|android-){suite.lower()}\b', lower_content):
                return suite
        return 'UNKNOWN'

    def _extract_device_info(self, log_content: str) -> str:
        """提取设备信息"""
        # 查找设备序列号
        match = re.search(r'Device\s+([A-Z0-9_]+)', log_content)
        if match:
            return match.group(1)

        # 查找设备名称
        match = re.search(r'on device\s+[\'"]?([A-Za-z0-9_]+)', log_content)
        if match:
            return match.group(1)

        match = re.search(r'\b([A-Za-z0-9_]+)\s+running\s+\d+\s+modules?:', log_content)
        if match:
            return match.group(1)

        return 'Unknown'

    def _extract_android_version(self, log_content: str) -> str:
        """提取测试套件版本（如 VTS 16_r3）"""
        # 优先从测试套件路径提取版本（如 android-vts-16_r3）
        match = re.search(r'android-(?:vts|cts|gts)-(\d+(?:_\d+)?)', log_content)
        if match:
            return match.group(1)

        # 其次从 ro.build.version.sdk 提取
        match = re.search(r'ro\.build\.version\.sdk[=:](\d+)', log_content)
        if match:
            return match.group(1)

        return ''

    def _extract_start_time(self, log_content: str, log_dir: str) -> str:
        """提取开始时间"""
        dir_name = os.path.basename(log_dir)
        match = re.search(r'(\d{4}\.\d{2}\.\d{2}_\d{2}\.\d{2}\.\d{2})', dir_name)
        if match:
            return match.group(1)

        lines = log_content.split('\n')
        for line in lines[:10]:
            match = re.search(r'(\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})', line)
            if match:
                return match.group(1)

        return 'Unknown'

    # 新的 Tradefed 时间戳行表示上一段多行失败内容结束。
    _NEW_LOG_LINE_RE = re.compile(r'^\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\b')

    @classmethod
    def _is_new_log_line(cls, line: str) -> bool:
        return bool(cls._NEW_LOG_LINE_RE.match(line))

    def _extract_failures(self, log_content: str) -> list[TestFailure]:
        """提取失败信息"""
        failures = []
        lines = log_content.split('\n')

        current_module = 'vts'  # 默认模块名
        detailed_module = None  # 详细模块名(如 VtsHalBluetoothTargetTest)

        i = 0

        while i < len(lines):
            line = lines[i]

            # 检测模块开始 - 提取详细模块名
            if 'TestInvocation: Starting invocation for' in line:
                match = re.search(r"Starting invocation for '(\w+)'", line)
                if match:
                    current_module = match.group(1)

            # 检测ModuleListener.testRunStarted行，获取详细模块名
            if 'ModuleListener.testRunStarted(' in line:
                match = re.search(r'ModuleListener\.testRunStarted\((\w+),', line)
                if match:
                    detailed_module = match.group(1)

            # 从FAILURE行提取模块名（备用方案）
            if '] PerInstance/' in line or '] ' in line:
                # 解析带设备和模块前缀的 fail 行。
                module_match = re.search(r'\[\d+/\d+\s+\w+\s+(\w+(?:Target)?)\s+\w+\]', line)
                if module_match:
                    detailed_module = module_match.group(1)

            if 'FAILURE:' in line or 'ASSUMPTION_FAILURE:' in line:
                failure_lines = [line]
                j = i + 1

                # 收集后续行，直到遇到下一条新的日志条目。失败体本身可能跨多行
                # 且包含空行（如 SELinux genfscon 报告分多段输出），所以不能仅凭
                # 空行截断；真正的边界是下一行重新出现 "MM-DD HH:MM:SS L/Tag:" 前缀。
                while j < len(lines):
                    next_raw = lines[j]
                    next_line = next_raw.strip()
                    # 空行属于失败体内部，跳过空行判定继续收集。
                    if not next_line:
                        failure_lines.append(next_raw)
                        j += 1
                        continue
                    # 停止条件：遇到新的 FAILURE/ASSUMPTION_FAILURE，或一条新的
                    # 带时间戳前缀的日志行（新条目开始），或明显的结构边界。
                    if ('FAILURE:' in next_line or
                        self._is_new_log_line(next_raw) or
                        next_line.startswith('TestInvocation: Starting invocation')):
                        break
                    failure_lines.append(next_raw)
                    j += 1

                # 去掉尾部误收集的空行
                while failure_lines and not failure_lines[-1].strip():
                    failure_lines.pop()

                full_failure_text = '\n'.join(failure_lines)

                module_to_use = detailed_module or current_module

                if 'ASSUMPTION_FAILURE:' in line:
                    failure = self._parse_assumption_failure(full_failure_text, module_to_use)
                else:
                    failure = self._parse_failure_line(full_failure_text, module_to_use)

                if failure:
                    failures.append(failure)

                # 跳过已处理的行
                i = j - 1

            i += 1

        return failures

    def _parse_failure_line(self, line: str, module: str) -> TestFailure:
        """解析失败行（支持多行失败信息）"""
        test_name = 'Unknown'
        reason = ''
        stack_trace = ''

        # 分离reason和stack_trace
        lines = line.split('\n')

        # 提取测试信息 - 优先从FAILURE行提取
        # 尝试多种格式
        # 格式1: ClassName#MethodName (最常见)
        # 格式2: PerInstance/ClassName#MethodName/instance_id (VTS格式)
        # 格式3: module.ClassName#methodName

        failure_line = lines[0]

        # 匹配完整的测试名称（包括PerInstance/前缀和instance后缀）
        # 兼容包含实例参数和 HAL 服务名的 VTS 用例。
        full_test_match = re.search(r'(\w+(?:/\w+)*?)/(\w+)#\w+[/\w]*', failure_line)
        if full_test_match:
            # 提取完整路径
            test_path = failure_line[full_test_match.start():]
            # 提取到fail:或FAILURE:之前的部分
            for marker in [' fail:', ' FAILURE:', '\n']:
                if marker in test_path:
                    test_path = test_path.split(marker)[0]
                    break
            test_name = test_path.strip()

            # 移除模块名前缀（如果有）
            # ModuleListener格式: "ModuleName Test/Class#Method" 需要移除 "ModuleName "
            if module and test_name.startswith(module + ' '):
                test_name = test_name[len(module + ' '):]
            # 也处理常见的Target后缀模块名
            elif module and test_name.startswith(module.replace('Target', '') + ' '):
                test_name = test_name[len(module.replace('Target', '') + ' '):]
            # 通用模式：移除开头的任何单词+空格（如果它看起来像模块名）
            else:
                # 检查是否以类似模块名的词开头后跟空格
                parts = test_name.split(None, 1)
                if len(parts) == 2 and '/' in parts[1]:
                    # 第二部分包含斜杠，很可能是真正的测试名称
                    test_name = parts[1]
        else:
            # 回退到简单格式: ClassName#methodName
            test_match = re.search(r'([\w.]+)#(\w+(?:\[.*?\])?)', failure_line)
            if test_match:
                test_name = f"{test_match.group(1)}#{test_match.group(2)}"
            elif '/' in failure_line:
                parts = failure_line.split('/')
                if len(parts) >= 2:
                    tail_tokens = parts[-1].split()
                    if tail_tokens:
                        test_name = f"{parts[-2].strip()}#{tail_tokens[0].strip()}"

        if 'FAILURE:' in lines[0]:
            parts = lines[0].split('FAILURE:', 1)
            if len(parts) > 1:
                reason = parts[1].strip()
        elif ' fail:' in lines[0]:
            parts = lines[0].split(' fail:', 1)
            if len(parts) > 1:
                reason = parts[1].strip()

        # 如果有多行信息，将第二行及以后的内容追加到reason中
        # 失败信息可能包含 Value、Actual、Expected 等多行内容。
        if len(lines) > 1:
            additional_info = '\n'.join(lines[1:]).strip()
            if additional_info:
                reason = reason + '\n' + additional_info if reason else additional_info

        # stack_trace 保留完整的原始信息（用于深度分析）
        if len(lines) > 1:
            stack_trace = '\n'.join(lines[1:]).strip()
        else:
            # 单行失败信息全部保存在 reason 中。
            stack_trace = ''

        return TestFailure(
            name=test_name,
            reason=reason,
            module=module,
            stack_trace=stack_trace,
            raw_log=line
        )

    def _parse_assumption_failure(self, line: str, module: str) -> TestFailure:
        """解析假设失败（支持多行失败信息）"""
        test_name = 'Unknown'
        reason = ''
        stack_trace = ''

        # 提取测试信息
        test_match = re.search(r'([\w.]+)#(\w+(?:\[.*?\])?)', line)
        if test_match:
            test_name = f"{test_match.group(1)}#{test_match.group(2)}"

        # 分离reason和stack_trace
        lines = line.split('\n')
        if 'ASSUMPTION_FAILURE:' in lines[0]:
            parts = lines[0].split('ASSUMPTION_FAILURE:', 1)
            if len(parts) > 1:
                reason = parts[1].strip()

        # 如果有多行信息，将第二行及以后的内容追加到reason中
        if len(lines) > 1:
            additional_info = '\n'.join(lines[1:]).strip()
            if additional_info:
                reason = reason + '\n' + additional_info if reason else additional_info
            stack_trace = '\n'.join(lines[1:]).strip()
        else:
            stack_trace = ''

        return TestFailure(
            name=test_name,
            reason=reason,
            module=module,
            stack_trace=stack_trace
        )

    def _generate_summary(self, log_content: str) -> tuple[int, int, int]:
        """生成测试摘要"""
        total = 0
        passed = 0
        failed = 0

        # 统计每个模块的结果
        matches = re.finditer(
            r'(\w+(?:\.\w+)*) completed in \d+ ms\. (\d+) passed, (\d+) failed, (\d+) not executed',
            log_content
        )

        for match in matches:
            module_passed = int(match.group(2))
            module_failed = int(match.group(3))
            passed += module_passed
            failed += module_failed
            total += module_passed + module_failed

        return total, passed, failed
