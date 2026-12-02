"""Runtime Evidence Gate：用真实 tool trace 校验晨报取证要求。

history_checked 等字段目前主要靠模型自报
（bool("false") == True 的静默转换更是直接放水）。本模块从 kkagent
stream-json 轨迹里统计**真实发生**的 MCP 调用，把 evidence 判定从
Prompt Policy 升级成 Runtime Policy：

- issue_fetched / journals_checked：对应工具必须真实成功调用过；
- attachments_checked：快照里带附件时必须列出附件；
- distinct_history_search_count / history_checked：强制 2 个不同历史查询；
- history_checked 字段由运行时覆写，模型自报值被丢弃。
- similar_issues：每个 ID 必须来自成功的历史检索或 issue fetch 结果。
"""

from __future__ import annotations

import re
from typing import Any

from .trace import KkAgentTrace, expected_module, module_matches


# Prompt 要求 2-4 次独立历史检索；运行时下限 2 次。
MIN_HISTORY_SEARCHES = 2

# 测试类失败（CTS/VTS/GTS/STS/LTP/ITS）subject 的关键词：命中即要求至少
# 一次成功的源码级取证调用（gms_rt_sdk_* / gms_rt_apk_*），否则"内核缺
# 补丁"式根因方向无法与"上游行为变更 + 测试期望过时"区分开。
TEST_FAILURE_SUBJECT_KEYWORDS = (
    "CTS", "VTS", "GTS", "STS", "LTP", "ITS", "MTBF",
)
# Match suite tokens or Android-style test classes, not "UNITS"/"VISITS".
_TEST_SUITE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:CTS|VTS|GTS|STS|LTP|ITS|MTBF)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_TEST_SUITE_CLASS_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:Cts|Vts|Gts|Sts|Ltp|Its)[A-Z][A-Za-z0-9_]*"
    r"|(?<![A-Za-z0-9])(?:CTS|VTS|GTS|STS|LTP|ITS|MTBF)(?=[A-Z][a-z])",
)

EVIDENCE_GATE_JSON_KEY = "evidence_gate"


def result_analysis_mode(result: Any) -> str:
    """历史结果 → "triage" / "diagnostic"。

    优先读取持久化的 evidence_gate.analysis_mode；无 gate 的历史结果按
    triage 的特征标记（root_cause 为空/占位且 root_cause_type 为 unknown）
    判定，其余视为 diagnostic。
    """
    if not isinstance(result, dict):
        return "triage"
    gate = result.get(EVIDENCE_GATE_JSON_KEY)
    if isinstance(gate, dict) and gate.get("analysis_mode"):
        return "triage" if gate.get("analysis_mode") == "triage" else "diagnostic"
    root_cause = str(result.get("root_cause") or "").strip()
    if root_cause in {"", "未进行深度诊断"} and result.get("root_cause_type", "unknown") == "unknown":
        return "triage"
    return "diagnostic"


def is_test_failure_subject(entry: dict[str, Any]) -> bool:
    """快照 subject 是否命中测试套件类失败（决定源码取证门禁是否生效）。"""
    subject = str(entry.get("subject") or "")
    return bool(_TEST_SUITE_TOKEN_RE.search(subject) or _TEST_SUITE_CLASS_RE.search(subject))


def bind_claims(
    result: dict[str, Any], ledger: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """把模型声称的 evidence 条目绑定回真实证据 ID。

    每条声称的 evidence 用 source/reference/fact 拼接成可匹配文本，与 ledger
    每条证据的引用 token（issue/artifact/snapshot id、路径、查询词）做包含
    匹配，返回每条 claim 绑定的 evidence_id 列表。空 refs 的 ledger 条目
    不参与匹配，避免"匹配一切"。
    """
    bindings: list[dict[str, Any]] = []
    for item in result.get("evidence") or []:
        if not isinstance(item, dict):
            continue
        haystack = " ".join(
            str(item.get(key) or "") for key in ("source", "reference", "fact")
        ).lower()
        bound: list[str] = []
        for entry in ledger:
            tokens = [str(ref).lower() for ref in entry.get("refs") or [] if str(ref)]
            matched = False
            for token in tokens:
                if not token:
                    continue
                if token.isdigit() or token.lstrip("#").isdigit():
                    # 数字引用按数字边界匹配：#1000 不得被子串匹配误绑到
                    # #100 的证据（伪造/笔误引用不应算「已证实」）；不带
                    # # 的裸数字引用也按同样边界匹配，防止反向漏绑。
                    digits = token.lstrip("#")
                    if re.search(rf"(?<!\d){digits}(?!\d)", haystack):
                        matched = True
                        break
                elif token in haystack:
                    matched = True
                    break
            if matched:
                bound.append(str(entry["evidence_id"]))
        bindings.append({
            "reference": str(item.get("reference") or "")[:120],
            "evidence_ids": bound,
        })
    return bindings


def evaluate_evidence_gate(
    trace: KkAgentTrace, entry: dict[str, Any]
) -> dict[str, Any]:
    """从轨迹推导取证事实；绝不读取模型自报的 history_checked。

    所有取证判定都按 ``target_issue_id`` 归属——分析
    #100 时，对相似工单 #200 的 journals/attachments 调用不能当作 #100
    自己已取证。归属依据为调用输入的 issue_id/snapshot_id 与返回结构里
    的 snapshot_id/artifact_id 关联（见 ``_targets_current``）。
    """
    target_issue_id = _positive_int(entry.get("issue_id"))
    successful = trace.successful_tool_names()
    history_count = trace.history_search_count
    distinct_history_count = trace.distinct_history_search_count
    attachment_count = 0
    try:
        attachment_count = int(entry.get("attachment_count") or 0)
    except (TypeError, ValueError):
        attachment_count = 0

    def _targets_current(call: Any) -> bool:
        """单次调用是否针对当前 issue（逐条判断，不做全局归属兜底）。

        归属依据（按优先级）：
        1. 输入显式带 issue_id；
        2. 输入/输出携带当前 issue 的 snapshot_id（issue_fetch 返回过）；
        3. artifact_read 的 artifact_id 由针对当前 issue 的 attachments
           调用列出过。
        """
        if not target_issue_id:
            return True  # 无目标 issue 时保持旧行为
        for raw in (call.tool_input.get("issue_id"), call.tool_input.get("issue")):
            if _positive_int(raw) == target_issue_id:
                return True
        snapshots = _snapshot_issue_ids(trace, target_issue_id)
        if snapshots:
            if str(call.tool_input.get("snapshot_id") or "") in snapshots:
                return True
            if any(sid in snapshots for sid in call.snapshot_ids):
                return True
        artifact_id = str(call.tool_input.get("artifact_id") or "").strip()
        if artifact_id and artifact_id in current_artifact_ids:
            return True
        return False

    current_artifact_ids: set[str] = set()
    if target_issue_id:
        snapshots = _snapshot_issue_ids(trace, target_issue_id)
        for call in trace.tool_calls:
            if not (call.succeeded and "redmine_attachments" in call.tool_name):
                continue
            if str(call.tool_input.get("snapshot_id") or "") in snapshots or any(
                _positive_int(call.tool_input.get(key)) == target_issue_id
                for key in ("issue_id", "issue")
            ):
                current_artifact_ids.update(call.all_artifact_ids)
    attachment_calls = [
        call
        for call in trace.tool_calls
        if call.succeeded and "redmine_attachments" in call.tool_name
        and _targets_current(call)
    ]
    attachment_manifest_parsed = any(
        call.attachment_manifest_parsed for call in attachment_calls
    )
    listed_attachment_count = max(
        [call.attachment_count for call in attachment_calls] + [0]
    )
    unread_text_artifact_ids = sorted(
        trace.listed_text_artifact_ids(attachment_calls)
        - trace.read_artifact_ids()
    )
    # "读过 4096 首窗" ≠ "日志覆盖完整"：已读过但没有任何
    # coverage-complete 搜索覆盖的 artifact 单独列出，供报告与修复提示
    # 区分"读过"与"看全"。coverage_complete=true 表示整次扫描覆盖了快照
    # 的全部候选文本（含零命中附件），因此针对当前 issue 的覆盖完整搜索
    # 解除全部已列附件的 window-only 提示；部分覆盖（饱和截断）只覆盖
    # matches 里实际引用的 artifact。
    full_coverage_search = any(
        call.succeeded
        and "artifact_search" in call.tool_name
        and call.search_coverage_complete
        and _targets_current(call)
        for call in trace.tool_calls
    )
    covered_artifacts = trace.search_covered_artifact_ids() | trace.downloaded_artifact_ids()
    window_read_only_artifact_ids = sorted(
        trace.listed_text_artifact_ids(attachment_calls)
        & trace.read_artifact_ids()
        - covered_artifacts
    ) if not full_coverage_search else []
    # 快照里的 attachment_count 可能因旧缓存/预采集降级而是 0，但实时
    # attachments manifest 已经列出了附件。此时不能让 ``count == 0``
    # 短路整个门禁，否则 ready/partial 文本附件即使一个都没读也会被标成
    # completed。以两侧观测到的最大值作为真实下限。
    expected_attachment_count = max(attachment_count, listed_attachment_count)
    attachments_checked = expected_attachment_count == 0 or (
        bool(attachment_calls)
        and attachment_manifest_parsed
        and listed_attachment_count >= expected_attachment_count
        and not unread_text_artifact_ids
    )
    test_failure_subject = is_test_failure_subject(entry)
    reference_calls = [(index, call) for index, call in enumerate(trace.tool_calls, 1)
                       if "redmine_references" in call.tool_name and _targets_current(call)]
    reference_checks = [{**call.reference_lookup, "evidence_id": f"EV-{index:03d}"}
                        for index, call in reference_calls if call.succeeded and call.reference_lookup]
    reference_refs = list(dict.fromkeys(ref for check in reference_checks for ref in check.get("references", [])))
    source_evidence_tool_count = trace.source_evidence_tool_count
    reproducible_source_evidence_count = trace.reproducible_source_evidence_count
    module = expected_module(entry)
    mismatched_source_calls = [call for call in trace.tool_calls if call.succeeded
                               and call.source_evidence_valid and not module_matches(call, trace, module)]
    relevant_source_count = source_evidence_tool_count - len(mismatched_source_calls)
    reproducible_source_evidence_count -= sum(call.source_reproducible is True for call in mismatched_source_calls)
    # 部署未配置任何 SDK 源时降级放行：模型会尝试 sdk/apk 取证并收到
    # "source 未配置"的失败，此时强制 gate 只会系统性烧光轮次。降级依据
    # 是部署事实（entry 注入的 runtime hint），不是模型自报。hint 缺失
    # 按 fail-safe 处理（视为要求取证）；只有显式 False 才降级。
    triage = entry.get("analysis_mode") == "triage"
    source_evidence_required = not triage and test_failure_subject and (
        entry.get("sdk_sources_available") is not False
    )
    return {
        "analysis_mode": "triage" if triage else "diagnostic",
        "official_reference_required": bool(entry.get("_reference_lookup_required")) or bool(
            re.search(r"CVE-\d{4}-\d{4,7}", str(entry.get("subject") or ""), re.I)
        ),
        "official_reference_attempted": bool(reference_calls),
        "official_reference_checks": reference_checks,
        "official_reference_refs": reference_refs,
        "history_search_required": not triage,
        "issue_fetched": any(
            ("redmine_issue_fetch" in name or "redmine_issue" in name)
            for name in successful
        ) and (
            not target_issue_id
            # issue_fetch 必须针对当前 issue（相似单的 fetch 不算数）：
            # 命中输入 issue_id，或返回结构里出现当前 issue_id。
            or any(
                call.succeeded
                and "redmine_issue_fetch" in call.tool_name
                and (
                    any(
                        _positive_int(call.tool_input.get(key)) == target_issue_id
                        for key in ("issue_id", "issue")
                    )
                    or target_issue_id in set(call.evidence_issue_ids)
                )
                for call in trace.tool_calls
            )
        ),
        "journals_checked": any(
            "redmine_journals" in name for name in successful
        ) and (
            not target_issue_id
            or any(
                call.succeeded
                and "redmine_journals" in call.tool_name
                and _targets_current(call)
                for call in trace.tool_calls
            )
        ),
        "test_failure_subject": test_failure_subject,
        "source_evidence_required": source_evidence_required,
        "source_evidence_tool_count": source_evidence_tool_count,
        "source_attempt_count": sum(any(marker in call.tool_name for marker in (
            "sdk_search", "sdk_read", "apk_resolve", "apk_analyze", "apk_source", "apk_search",
        )) for call in trace.tool_calls),
        "source_module": module,
        "relevant_source_evidence_count": relevant_source_count,
        "mismatched_source_tool_ids": [call.tool_call_id for call in mismatched_source_calls],
        "reproducible_source_evidence_count": reproducible_source_evidence_count,
        "source_evidence_checked": (
            not source_evidence_required or relevant_source_count >= 1
        ),
        "attachments_listed": bool(attachment_calls),
        "attachment_manifest_parsed": attachment_manifest_parsed,
        "listed_attachment_count": listed_attachment_count,
        "unread_text_artifact_ids": unread_text_artifact_ids,
        "window_read_only_artifact_ids": window_read_only_artifact_ids,
        "attachments_checked": attachments_checked,
        "history_search_count": history_count,
        "distinct_history_search_count": distinct_history_count,
        "history_checked": distinct_history_count >= MIN_HISTORY_SEARCHES,
        "allowed_similar_issue_ids": sorted(
            issue_id
            for issue_id in trace.evidenced_issue_ids()
            if issue_id != _positive_int(entry.get("issue_id"))
        ),
        "evidence_ledger": [
            {
                "evidence_id": item["evidence_id"],
                "kind": item["kind"],
                "reproducible": item["reproducible"],
            }
            for item in trace.evidence_ledger()
        ],
        "session_id": trace.session_id,
        "tool_call_count": len(trace.tool_calls),
    }


def _positive_int(value: Any) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed > 0 else 0


def _snapshot_issue_ids(trace: KkAgentTrace, target_issue_id: int) -> set[str]:
    """当前 issue 的 issue_fetch 调用返回过的 snapshot_id 集合。"""
    target = _positive_int(target_issue_id)
    if not target:
        return set()
    ids: set[str] = set()
    for call in trace.tool_calls:
        if not (call.succeeded and "redmine_issue_fetch" in call.tool_name):
            continue
        if any(
            _positive_int(call.tool_input.get(key)) == target
            for key in ("issue_id", "issue")
        ):
            ids.update(call.snapshot_ids)
    return ids


def gate_errors(
    gate: dict[str, Any], result: dict[str, Any] | None = None
) -> list[str]:
    """Gate 未满足的可读错误列表（作为 resume 修复的输入）。"""
    errors: list[str] = []
    if gate.get("official_reference_required") and not gate.get("official_reference_attempted"):
        errors.append("official references were not checked; call gms_rt_redmine_references on this issue's snapshot")
    report = str((result or {}).get("detailed_report") or "")
    refs = gate.get("official_reference_refs") or []
    checks = gate.get("official_reference_checks") or []

    def cited(check, references):
        evidence_id = str(check.get("evidence_id") or "")
        return any(str(ref) in report for ref in references) or bool(
            evidence_id and re.search(rf"(?<![A-Za-z0-9_-]){re.escape(evidence_id)}(?![A-Za-z0-9_-])", report)
        )

    source_checks = [(check, name, source) for check in checks
                     for name, source in (check.get("sources") or {}).items() if source.get("references")]
    if report and refs and not source_checks and not (
        any(cited(check, check.get("references") or []) for check in checks)
        or any(str(ref) in report for ref in refs)
    ):
        errors.append("official Mainline/Critical Fix references matched but were omitted; "
                      "discuss applicability and cite an observed reference token or source URL")
    for check, name, source in source_checks:
        if report and not cited(check, source["references"]):
            citation = check.get("evidence_id") or "an observed reference token or source URL"
            errors.append(f"official {name} references were omitted; discuss applicability and cite {citation}")
    if not gate.get("issue_fetched"):
        errors.append("issue was not fetched (gms_rt_redmine_issue_fetch missing)")
    if not gate.get("journals_checked"):
        errors.append("journals were not checked (gms_rt_redmine_journals missing)")
    if not gate.get("attachments_checked"):
        if not gate.get("attachments_listed"):
            errors.append(
                "issue has attachments but gms_rt_redmine_attachments was never called"
            )
        elif not gate.get("attachment_manifest_parsed"):
            errors.append("attachment manifest result was not structured JSON")
        elif gate.get("unread_text_artifact_ids"):
            # artifact_id 来自不可信 Redmine 附件清单；拼接前清洗换行/控
            # 制字符，防止把 findings 渲染成新的 prompt 指令行（注入面）。
            cleaned = ", ".join(
                "".join(
                    ch for ch in str(value) if ch.isprintable() and ch not in "\n\r\t"
                )[:80]
                for value in gate["unread_text_artifact_ids"]
            )
            errors.append("text attachments were listed but not read: " + cleaned)
        else:
            errors.append("attachment manifest contained fewer items than the issue snapshot")
    elif gate.get("window_read_only_artifact_ids"):
        # 读过首窗 ≠ 看过全文（attachments_checked 已通过，仅提示性 error
        # 进入 resume 修复输入）：日志尾部（进程死亡/LMKD 等）尚未取证。
        cleaned = ", ".join(
            "".join(
                ch for ch in str(value) if ch.isprintable() and ch not in "\n\r\t"
            )[:80]
            for value in gate["window_read_only_artifact_ids"]
        )
        errors.append(
            "text attachments were only window-read (first 4KiB), not "
            "coverage-completely searched: " + cleaned
            + " — run gms_rt_redmine_artifact_search (or _batch) covering "
            "these artifacts, or read the remaining windows"
        )
    count = int(gate.get("distinct_history_search_count") or 0)
    if gate.get("history_search_required", True) and count < MIN_HISTORY_SEARCHES:
        errors.append(
            f"history search only used {count} distinct successful query/queries; "
            f"at least {MIN_HISTORY_SEARCHES} distinct history searches are required"
        )
    qualified_unknown = gate.get("source_limitation_acknowledged") is True
    if gate.get("source_evidence_required") and not gate.get("source_evidence_checked") and not qualified_unknown:
        errors.append(
            "test-suite failure: no successful source-level evidence call was made "
            "(gms_rt_sdk_* or gms_rt_apk_*); the kernel-missing-patch vs "
            "upstream-behavior-change directions must be distinguished with source "
            "evidence before claiming a root cause"
        )
        if gate.get("mismatched_source_tool_ids"):
            errors.append("source calls resolved a different module; inspect the exact failing module, not a nearby APK/JAR")
    if isinstance(result, dict):
        if (
            result.get("root_cause_type") == "confirmed"
            and not gate.get("reproducible_source_evidence_count")
        ):
            errors.append(
                "root_cause_type=confirmed requires at least one reproducible "
                "source-level evidence call (local-git provider, "
                "reproducible=true); dynamic code-search index evidence "
                "(reproducible=false) cannot alone confirm a root cause — "
                "downgrade to 'likely' or obtain pinned-commit evidence"
            )
        elif result.get("root_cause_type") == "confirmed":
            # Claim 级绑定：轨迹里存在可复现源码证据还不够，
            # 模型声称的 evidence 必须真的引用了其中一条——否则"源码证据 A
            # + 无关根因 B"仍会被全局计数误判为已证实。
            reproducible_ids = {
                str(item.get("evidence_id"))
                for item in gate.get("evidence_ledger") or []
                if item.get("reproducible") is True
            }
            bindings = gate.get("claim_bindings") or []
            bound_to_reproducible = any(
                set(binding.get("evidence_ids") or []) & reproducible_ids
                for binding in bindings
            )
            if reproducible_ids and bindings and not bound_to_reproducible:
                errors.append(
                    "root_cause_type=confirmed claims evidence but none of the "
                    "cited evidence references the reproducible source call; "
                    "cite the source path/query of the reproducible evidence "
                    "in evidence[].reference, or downgrade to 'likely'"
                )
    if isinstance(result, dict):
        if gate.get("analysis_mode") == "triage":
            if result.get("root_cause_type") != "unknown":
                errors.append("daily triage must leave root_cause_type unknown; request separate diagnosis")
            if result.get("similar_issues"):
                errors.append("daily triage must not include historical case diagnoses")
            if len(str(result.get("detailed_report") or "")) > 300:
                errors.append("daily triage detailed_report must be at most 300 characters")
        allowed = {
            _positive_int(value)
            for value in gate.get("allowed_similar_issue_ids") or []
        }
        claimed = {
            _positive_int(item.get("issue_id"))
            for item in result.get("similar_issues") or []
            if isinstance(item, dict)
        }
        unsupported = sorted(value for value in claimed if value and value not in allowed)
        if unsupported:
            errors.append(
                "similar issue IDs are not present in successful history/fetch evidence: "
                + ", ".join(str(value) for value in unsupported)
            )
    return errors


def apply_gate(result: dict[str, Any], gate: dict[str, Any]) -> None:
    """把运行时判定写回结果：history_checked 覆写 + gate 存档。"""
    result["history_checked"] = bool(gate.get("history_checked"))
    result[EVIDENCE_GATE_JSON_KEY] = gate


def gate_and_errors(
    trace: KkAgentTrace, entry: dict[str, Any], result: dict[str, Any],
    *, reviewed_claims: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """一次性：评估 gate → 绑定 claim → 写回 result → 返回 (gate, errors)。"""
    gate = evaluate_evidence_gate(trace, entry)
    # This argument is supplied only after Controller validation. Model-owned
    # JSON fields named analysis_review/claims cannot authorize a weaker gate.
    gate["source_limitation_acknowledged"] = bool(
        gate.get("source_evidence_required") and not gate.get("source_evidence_checked")
        and gate.get("source_attempt_count", 0) > 0 and reviewed_claims
        and not any(item.get("category") in {"root_cause", "responsibility"}
                    and item.get("claim_type") == "supported" for item in reviewed_claims)
    )
    # Claim ↔ Evidence Ledger 绑定：把模型声称的 evidence
    # 绑定回稳定证据 ID，随 gate 一起存档；confirmed 级结论的引用必须
    # 命中可复现源码证据，而不是仅"轨迹里存在过一次"（gate_errors）。
    gate["claim_bindings"] = bind_claims(result, trace.evidence_ledger())
    apply_gate(result, gate)
    return gate, gate_errors(gate, result)


__all__ = [
    "EVIDENCE_GATE_JSON_KEY",
    "MIN_HISTORY_SEARCHES",
    "TEST_FAILURE_SUBJECT_KEYWORDS",
    "apply_gate",
    "bind_claims",
    "evaluate_evidence_gate",
    "gate_and_errors",
    "gate_errors",
    "is_test_failure_subject",
    "result_analysis_mode",
]
