"""Common deterministic evidence binding and conclusion policy."""
from __future__ import annotations

import re
from typing import Any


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


def confirmed_source_errors(gate: dict[str, Any], result: dict[str, Any] | None) -> list[str]:
    """Check reproducible source requirements for confirmed claims."""
    errors: list[str] = []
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
    return errors


def report_conclusion_gate(diagnosis: dict) -> dict:
    """Model output alone never independently verifies causality."""
    ai = diagnosis.get("ai_result") or {}
    root_cause = ai.get("root_cause") or ""
    missing = [ai["ai_error"]] if ai.get("ai_error") else []
    if diagnosis.get("source_version_status") in {"candidate", "unresolved"}:
        missing.append("Exact source revision not verified")
    if any(status in {"partial", "failed", "empty_or_unavailable"} for status in
           (diagnosis.get("evidence_collection") or {}).values()):
        missing.append("Evidence collection is incomplete or unavailable")
    if not root_cause and not missing:
        missing.append("no root cause available from AI or rule fallback")
    return {"status": "possible" if root_cause else "unknown", "missing_information": missing}
