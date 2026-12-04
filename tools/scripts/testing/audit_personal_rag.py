"""Replay the five Rockchip knowledge questions against an isolated document store.

Run from the repository root with python -m tools.scripts.testing.audit_personal_rag.
The default lexical run requires no model; --hybrid uses the configured local models.
The guides are read from a pinned Git revision; the working tree does not track them.
Only aggregate diagnostics and section labels are printed, never document bodies.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from features.knowledge import evidence_bundle, personal_semantic
from features.knowledge.storage import KnowledgeStore
from tools.scripts._common import find_repo_root


ROOT = find_repo_root()
# Pinned public-guide source revision (the working tree no longer tracks these files).
GUIDE_COMMIT = '58092f3e2ec55f3b5cc63bcc83f8fb706853de20'
DOCUMENTS = {
    "gms": "Android_GMS_Developer_Guide_CN.md",
    "adv": "Rockchip_Developer_Guide_Android_Package_Registration_CN.md",
    "vba": "Rockchip_Developer_Guide_Android_VBA_CN.md",
}
CASES = (
    ("VBA机制", "vba", ("架构图与调用流程", "机制生效开关", "区域设置与切换")),
    ("安全补丁FTP服务器", "gms", ("资源下载渠道（FTP 服务器）", "安全补丁等级")),
    ("安全补丁等级查询", "gms", ("安全补丁等级",)),
    ("设备锁定命令", "gms", ("机器锁定与解锁",)),
    ("ADV问题怎么解决", "adv", ("问题含义与处理顺序", "导出并审核注册 CSV", "最终签名核对",
                         "Partner 提单", "注册结果确认", "BTS 复扫验收")),
)


def replay(store, owner, doc_ids, *, structured=False):
    rows = []
    for question, source, headings in CASES:
        started = time.perf_counter()
        if structured:
            mode = "overview" if question in {"VBA机制", "ADV问题怎么解决"} else "lookup"
            bundle = evidence_bundle.retrieve_personal_bundle(
                store, owner, question, mode=mode, exclude_document=lambda doc: False,
            )
            hits, status = bundle["items"], bundle["retrieval"]
            direct = bool(bundle.get("direct_reference"))
        else:
            hits, status = personal_semantic.retrieve_personal_contexts(
                store, owner, question, limit=8, exclude_document=lambda doc: False,
            )
            direct = False
        elapsed = round((time.perf_counter() - started) * 1000, 2)
        ranks = [index for index, hit in enumerate(hits, 1) if hit["doc_id"] == doc_ids[source]]
        matched = {
            heading for heading in headings
            if any(hit["doc_id"] == doc_ids[source]
                   and heading in hit.get("heading_path", "") for hit in hits)
        }
        rows.append({
            "question": question, "document_rank": min(ranks) if ranks else None,
            "required_sections": len(headings), "retrieved_sections": len(matched),
            "missing_sections": [heading for heading in headings if heading not in matched],
            "retrieval_ms": elapsed, "semantic_status": status.get("status"),
            "direct_literal": direct, "returned_passages": len(hits),
            "reranker_status": status.get("reranker"),
        })
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hybrid", action="store_true", help="Use configured local semantic index and reranker")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="gms-personal-rag-audit-") as temp:
        root = Path(temp)
        store = KnowledgeStore(root / "knowledge.sqlite3", root / "attachments")
        owner = "public-guide-fixture"
        space = store.default_space_id(owner)
        doc_ids = {}
        for key, filename in DOCUMENTS.items():
            body = subprocess.check_output(
                ["git", "show", f"{GUIDE_COMMIT}:docs/{filename}"],
                cwd=ROOT, text=True, encoding="utf-8",
            )
            title = body.splitlines()[0].lstrip("# ").strip()
            doc = store.create_doc(owner, space_id=space, title=title, content_md=body)
            doc_ids[key] = doc["doc_id"]
        # This is an isolated fixture of the repository's public guides. No
        # production owner, uploads or authorization records are modified.
        with (patch.object(personal_semantic, "policy_import_filter", return_value=lambda doc: False),
              patch.object(evidence_bundle, "policy_import_filter", return_value=lambda doc: False)):
            if args.hybrid:
                provider = personal_semantic.PersonalSemantic(store, owner)
                if provider.embedder is None:
                    raise RuntimeError("Configure the local personal knowledge embedding first")
                while True:
                    before = provider.status()
                    if before.get("coverage_complete"):
                        break
                    after = provider.sync(batch_size=128)
                    if after.get("indexed", 0) <= before.get("indexed", 0):
                        raise RuntimeError("No semantic index progress")
                baseline = replay(store, owner, doc_ids)
                rows = replay(store, owner, doc_ids, structured=True)
            else:
                with (patch.object(personal_semantic, "local_embedding", return_value=None),
                      patch.object(personal_semantic, "local_reranker", return_value=None)):
                    baseline = replay(store, owner, doc_ids)
                    rows = replay(store, owner, doc_ids, structured=True)
        total = sum(row["required_sections"] for row in rows)
        retrieved = sum(row["retrieved_sections"] for row in rows)
        print(json.dumps({
            "mode": "hybrid" if args.hybrid else "lexical",
            "baseline_document_hit_rate_at_8": sum(row["document_rank"] is not None for row in baseline) / len(baseline),
            "baseline_section_recall_at_8": sum(row["retrieved_sections"] for row in baseline) / total,
            "structured_document_hit_rate": sum(row["document_rank"] is not None for row in rows) / len(rows),
            "structured_section_recall": retrieved / total,
            "baseline": baseline, "structured": rows,
            "scope": "retrieval_only_not_answer_accuracy_or_end_to_end_latency",
        }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
