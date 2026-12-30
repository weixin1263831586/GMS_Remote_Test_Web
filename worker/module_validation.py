"""Tradefed 模块名校验与失败原因识别（fail-fast）。

模块校验职责：
- 接单后、执行前校验模块名在 ``testcases/`` 下存在（精确或大小写
  不敏感匹配），不匹配则拒绝任务并附模糊候选（避免无效任务占用设备租约
  与队列，走完 tradefed 初始化约 4 秒才失败）。
- tradefed ``No matched tradefed modules`` 时结构化透传错误，
  而不是让平台把根因掩盖成 ``process exited with N``。
"""

from __future__ import annotations

import difflib
import logging
import re
from pathlib import Path

from foundation.task_runtime.execution_spec import SUITE_CONFIG_EXTENSIONS


logger = logging.getLogger("gms-worker")

# tradefed stdout 中 0 模块匹配的特征行。
_NO_MATCHED_MODULES_RE = re.compile(
    r"No matched tradefed modules from the given modules:\s*\[(.+?)\]"
)


def list_suite_modules(suite_tools_path: str | Path) -> list[str]:
    """列出套件的可用模块名（testcases/ 下的模块目录与 *.config / *.configv2 文件）。"""
    testcases = Path(suite_tools_path).parent / "testcases"
    if not testcases.is_dir():
        return []
    modules: set[str] = set()
    try:
        for entry in testcases.iterdir():
            if entry.is_dir():
                modules.add(entry.name)
                continue
            lower = entry.name.lower()
            for ext in SUITE_CONFIG_EXTENSIONS:
                if lower.endswith(ext):
                    modules.add(entry.name[: -len(ext)])
                    break
    except OSError:
        return []
    return sorted(modules)


def fuzzy_match_candidates(
    module: str,
    modules: list[str],
    max_candidates: int = 8,
) -> list[str]:
    """模糊候选：子串匹配优先，其次编辑距离最近邻。"""
    lowered = module.lower()
    substring = [name for name in modules if lowered in name.lower()]
    if substring:
        return substring[:max_candidates]
    return difflib.get_close_matches(module, modules, n=max_candidates, cutoff=0.4)


def validate_module_name(
    module: str,
    suite_tools_path: str | Path,
    *,
    max_candidates: int = 8,
) -> str | None:
    """校验模块名；不匹配时返回含候选的错误信息，匹配返回 None。

    匹配规则：精确 → 大小写不敏感（命中时仅返回提示，调用方可用修正名
    放行）。套件无 testcases 目录（布局不同或未解压完整）时跳过校验，
    让 tradefed 自己给出结论，避免误杀合法任务。
    """
    module = str(module or "").strip()
    if not module:
        return None
    testcases = Path(suite_tools_path).parent / "testcases"
    if not testcases.is_dir():
        logger.debug(
            "testcases dir not found for %s; skip module validation",
            suite_tools_path,
        )
        return None
    modules = list_suite_modules(suite_tools_path)
    if module in modules:
        return None
    lowered = {name.lower(): name for name in modules}
    case_match = lowered.get(module.lower())
    if case_match:
        # 大小写不敏感存在同名模块：不是错误，返回提示供调用方修正后放行。
        logger.info(
            "module name case mismatch: %s -> %s (corrected)", module, case_match
        )
        return None
    candidates = fuzzy_match_candidates(module, modules, max_candidates)
    hint = ", ".join(candidates) if candidates else "(无相近模块)"
    return f"module not found in suite: {module}. 相近候选模块: {hint}"


def detect_no_matched_modules(stdout: str) -> str | None:
    """从 tradefed stdout 识别 0 模块匹配错误，返回结构化错误信息。

    未命中返回 None。识别 ``No matched tradefed modules`` 并结构化透传，
    让任务失败原因直达 "module not found in suite"。当 ats-console 执行
    .configv2 / non-tradefed（Mobly）模块时，也会先打印 skippable 的
    ``No matched tradefed modules`` 再继续运行并输出 ``RESULT DIRECTORY``，
    此时不误判为模块不存在。
    """
    text = str(stdout or "")
    if "RESULT DIRECTORY" in text:
        return None
    match = _NO_MATCHED_MODULES_RE.search(text)
    if not match:
        return None
    requested = match.group(1).strip()
    return f"module not found in suite: tradefed matched 0 modules ({requested})"
