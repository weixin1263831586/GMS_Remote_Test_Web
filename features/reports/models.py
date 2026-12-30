"""Data models for parsed test reports."""

from dataclasses import dataclass, field
from typing import Any


@dataclass
class TestFailure:
    """测试失败信息数据类"""
    name: str
    reason: str
    module: str = '未知模块'
    stack_trace: str = ''
    raw_log: str = ''  # 原样保留匹配的 host_log FAILURE 块，供前端完整展示


@dataclass
class TestReport:
    """测试报告数据类"""
    test_type: str
    device: str
    suite_version: str      # 测试套件版本（如 16.1_r2）
    android_version: str    # Android版本（从 build_version_release 获取）
    start_time: str
    total: int
    pass_count: int
    fail_count: int
    pass_rate: str
    failures: list[TestFailure]
    modules_done: int | None = None
    modules_total: int | None = None
    module_errors: list[dict[str, str]] = field(default_factory=list)

    def to_api_dict(self) -> dict[str, Any]:
        """Serialize parsed report into the canonical summary/details/failures API envelope."""
        summary: dict[str, Any] = {
            "total": self.total,
            "pass": self.pass_count,
            "fail": self.fail_count,
            "pass_rate": self.pass_rate,
        }
        if self.modules_done is not None:
            summary["modules_done"] = self.modules_done
        if self.modules_total is not None:
            summary["modules_total"] = self.modules_total
        if self.module_errors:
            summary["module_errors"] = list(self.module_errors)
        return {
            "summary": summary,
            "details": {
                "test_type": self.test_type,
                "device": self.device,
                "suite_version": self.suite_version,
                "android_version": self.android_version,
                "start_time": self.start_time,
            },
            "failures": [
                {
                    "name": failure.name,
                    "reason": failure.reason,
                    "module": failure.module,
                    "stack_trace": failure.stack_trace,
                    "raw_log": failure.raw_log,
                }
                for failure in self.failures
            ],
        }
