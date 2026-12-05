"""报告诊断 → DiagnosisReadModel 投影（统一读模型）。

``diagnose_report_failure`` 的编排结果是 reports 域原生的平铺 dict
（ai_result / source_search_results / knowledge_base_results /
system_background_results / suite_target / mainline_exemptions ...）。
本适配器在 serve 时刻把它投影成 ``foundation.diagnosis_read_model``
的 canonical 形状：CLI / MCP / Assistant 消费 ``read_model`` 章节，
Web 仍直接渲染原生字段，两套形状不再各自演化。

证据分层遵循 ADR 0014：内部案例与源码锚点是 evidence，外部 Android
机制知识永远是 background（``evidence_level`` 为 background 盖章，
``anchor_status`` 承载锚点核验三态），不得
进入 conclusion。
"""

from __future__ import annotations

from typing import Any

from foundation.diagnosis_read_model import (
    build_conclusion,
    build_diagnosis_read_model,
    build_failure_cluster_stub,
)
from foundation.failure_identity import failure_identity


def _code_search_reference(hit: dict[str, Any]) -> str:
    path = str(hit.get("path") or "").strip()
    line = str(hit.get("line") or "").strip()
    if path and line:
        return f"{path}:{line}"
    return path or line


def _failure_identity_for(diagnosis: dict[str, Any]) -> dict[str, Any] | None:
    """从报告失败上下文派生公共确定性指纹。异常输入降级为 None。"""
    suite_target = diagnosis.get("suite_target") or {}
    suite = ""
    if isinstance(suite_target, dict):
        suite = str(
            suite_target.get("suite") or suite_target.get("suite_name")
            or suite_target.get("name") or ""
        )
    try:
        return failure_identity(
            [{
                "module": diagnosis.get("module") or "",
                "name": diagnosis.get("test_name") or "",
                "reason": diagnosis.get("error_message") or diagnosis.get("stack_trace") or "",
            }],
            suite=suite,
            android_version=str(diagnosis.get("android_version") or ""),
        )
    except Exception:
        return None


def read_model_from_report_diagnosis(diagnosis: dict[str, Any] | None) -> dict[str, Any] | None:
    """把 ``diagnose_report_failure`` 的编排结果投影为 canonical 读模型。"""
    if not isinstance(diagnosis, dict) or not diagnosis:
        return None
    ai_result = diagnosis.get("ai_result") or {}
    if not isinstance(ai_result, dict):
        ai_result = {}

    # evidence：AI 根因证据 + 源码锚点 + Mainline 豁免。
    evidence: list[dict[str, Any]] = []
    for item in ai_result.get("root_cause_evidence") or []:
        if isinstance(item, dict):
            evidence.append({**item, "kind": "ai_evidence"})
        elif item:
            evidence.append({"kind": "ai_evidence", "fact": str(item)})
    for hit in diagnosis.get("source_search_results") or []:
        if not isinstance(hit, dict):
            continue
        evidence.append({
            "kind": "source_anchor",
            "source": "codesearch",
            "reference": _code_search_reference(hit),
            "fact": hit.get("snippet") or hit.get("content") or hit.get("text") or "",
        })
    for item in diagnosis.get("mainline_exemptions") or []:
        if isinstance(item, dict):
            evidence.append({
                "kind": "mainline_exemption",
                "source": "mainline",
                "reference": str(item.get("issue_id") or item.get("id") or item.get("url") or ""),
                "fact": item.get("reason") or item.get("summary") or item.get("title") or "",
            })
        elif item:
            evidence.append({"kind": "mainline_exemption", "fact": str(item)})
    for patch in diagnosis.get("mainline_security_patches") or []:
        if isinstance(patch, dict):
            cve = str(patch.get("cve_id") or "")
            module = str(patch.get("mainline_module") or "")
            note = str(patch.get("version_note") or "")
            label = str(patch.get("release_label") or "")
            evidence.append({
                "kind": "mainline_security_patch",
                "source": "mainline",
                "reference": cve,
                "fact": f"{cve} → {module}（{label}）{(': ' + note) if note else ''}".strip(),
            })
        elif patch:
            evidence.append({"kind": "mainline_security_patch", "fact": str(patch)})

    for entry in diagnosis.get("linked_evidence") or []:
        for signal in entry.get("signals") or []:
            evidence.append({
                "kind": "linked_event_candidate",
                "source": entry.get("source"),
                "reference": f"{entry.get('reference')}:{signal.get('line')}",
                "fact": str(signal.get("kind") or "") + " (not attributed to this testcase)",
            })
        if entry.get("source") == "redmine_snapshot":
            evidence.append({
                "kind": "linked_passage_candidate", "source": "redmine_snapshot",
                "reference": entry.get("reference"), "fact": "Retained issue passage candidate",
            })
    identity = _failure_identity_for(diagnosis)
    root_cause = ai_result.get("root_cause") or ""
    # Model success alone is not independent root-cause verification.
    status = "possible" if root_cause else "unknown"
    missing = [ai_result["ai_error"]] if ai_result.get("ai_error") else []
    if diagnosis.get("source_version_status") in {"candidate", "unresolved"}:
        missing.append("Exact source revision not verified")
    if any(status in {"partial", "failed", "empty_or_unavailable"} for status in
           (diagnosis.get("evidence_collection") or {}).values()):
        missing.append("Evidence collection is incomplete or unavailable")
    if not root_cause and not missing:
        missing = ["no root cause available from AI or rule fallback"]

    return build_diagnosis_read_model(
        producer="reports.diagnose",
        subject={
            "test_name": str(diagnosis.get("test_name") or ""),
            "module": str(diagnosis.get("module") or ""),
            "report_name": str(diagnosis.get("report_name") or ""),
            "failure_index": diagnosis.get("failure_index"),
            "android_version": str(diagnosis.get("android_version") or ""),
        },
        failure_identity=identity,
        evidence=evidence,
        background=diagnosis.get("system_background_results"),
        similar_cases=[
            {**case, "kind": "internal_case"} if isinstance(case, dict) else case
            for case in (diagnosis.get("knowledge_base_results") or [])
        ],
        failure_cluster=build_failure_cluster_stub(identity),
        conclusion=build_conclusion(
            summary=diagnosis.get("summary"),
            root_cause=root_cause,
            status=status,
            risk="high" if diagnosis.get("mainline_exempt") else "",
            missing_information=missing,
            provider={
                "model": ai_result.get("ai_model") or "",
                "provider": ai_result.get("ai_provider") or "",
                "fallback_used": bool(ai_result.get("ai_fallback_used")),
                "attempted": ai_result.get("ai_providers_attempted") or [],
            },
        ),
        recommended_actions=ai_result.get("suggestions"),
    )
