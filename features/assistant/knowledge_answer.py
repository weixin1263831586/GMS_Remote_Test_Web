"""Bind a planner's knowledge claims to the evidence returned by authorized tools."""

import asyncio
import re
from urllib.parse import urlsplit

from foundation.retrieval import collect_answer_evidence, validate_grounded_answer
from foundation.security.redaction import redact_sensitive_data


KNOWLEDGE_TOOLS = frozenset({"knowledge_search", "knowledge_ask", "android_internals_search"})
_POLICY_REFERENCE = re.compile(r"POL-[0-9a-f]{24}")
_VERIFIED_CONCLUSION = re.compile(r"\b(?:must|required|confirmed root cause)\b|强制|必须|已确认.{0,8}根因|根因(?:已确认|是|为)", re.I)


def knowledge_rows(tool, data, params):
    """Keep provenance-bearing text, excluding outlines, stale results and restricted URLs."""
    if not isinstance(data, dict):
        return []
    if tool == "knowledge_search":
        return [{**row, "space_id": params.get("space_id")} for row in (data.get("items") or [])[:10]
                if isinstance(row, dict) and row.get("doc_id") and row.get("snippet")]
    if tool != "android_internals_search":
        return []
    rows = []
    for row in (data.get("results") or [])[:10]:
        if not isinstance(row, dict) or not isinstance(row.get("extra"), dict):
            continue
        if row.get("source") == "android_internals":
            if (not params.get("cdd_only") and row.get("evidence_level") == "background"
                    and row.get("source_revision") and row.get("license") and row.get("snippet")):
                rows.append({"doc_id": "", "reference": row.get("source_path"), "source_revision": row["source_revision"],
                             "title": row.get("title"), "heading_path": row.get("chapter"), "snippet": row["snippet"],
                             "background_only": True, "license": row["license"], "search_query": params.get("query"),
                             "search_api_level": params.get("android_api_level"), "search_limit": params.get("limit", 5)})
            continue
        extra = row["extra"]
        ref = row.get("source_path") or ""
        url = extra.get("source_url") or ""
        if (not isinstance(ref, str) or not _POLICY_REFERENCE.fullmatch(ref)
                or not isinstance(url, str) or extra.get("status") != "indexed"
                or (row.get("current_revision") and row["current_revision"] != row.get("source_revision"))):
            continue
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc != "source.android.com" or not parsed.path.startswith("/docs/"):
            continue
        rows.append({"doc_id": "", "reference": ref, "source_revision": row.get("source_revision"),
                     "snippet": row.get("original") or row.get("snippet"), "title": row.get("title"),
                     "heading_path": row.get("chapter") or row.get("section"), "source_url": url,
                     "condition": extra.get("applicability_context") or extra.get("condition"),
                     "android_version": row.get("android_version") or extra.get("android_version") or row.get("applicable_versions"),
                     "cdd_only": extra.get("source_kind") == "cdd"})
    return rows


def planner_evidence(observations):
    """Assign E IDs once from the same bounded inventory used at answer validation."""
    by_reference = {}
    for observation in reversed(observations):
        for row in observation.get("knowledge_rows") or []:
            key = (row.get("reference"), row.get("source_revision"))
            existing = by_reference.get(key)
            if existing is None or len(str(row.get("snippet") or "")) > len(str(existing.get("snippet") or "")):
                by_reference[key] = row
    evidence = collect_answer_evidence(by_reference.values(), limit=12, max_chars=14000)
    return evidence, by_reference


async def verified_planner_answer(session, request, decision, evidence, rows, *, execute):
    claims, gaps = validate_grounded_answer(decision, evidence)
    claims = [(statement, citations) for statement, citations in claims if not (
        any(item.background_only for item, _ in citations) and _VERIFIED_CONCLUSION.search(statement))]
    if not claims:
        return "", {}
    sources = {item.id: item for _, citations in claims for item, _ in citations}

    async def is_current(item):
        row = rows[(item.reference, item.revision)]
        if item.document_id:
            tool = "knowledge_search"
            params = {"q": "read:" + item.reference, "limit": 1}
            if row.get("space_id"):
                params["space_id"] = row["space_id"]
        elif item.background_only:
            tool = "android_internals_search"
            if not row["search_query"] or row["search_query"].startswith("analyze:"):
                return False
            params = {"query": row["search_query"], "sources": ["android_internals"], "limit": row["search_limit"],
                      **({"android_api_level": row["search_api_level"]} if row["search_api_level"] else {})}
        else:
            tool = "android_internals_search"
            params = {"query": item.reference, "sources": ["web_documents"], "limit": 1,
                      "cdd_only": row["cdd_only"]}
        result = await execute(session, request, tool, params)
        if not result.success:
            return False
        candidates = knowledge_rows(tool, redact_sensitive_data(result.data), params)

        def matches(candidate):
            if (candidate["source_revision"] != item.revision
                    or item.document_id != candidate["doc_id"]
                    or item.text not in (candidate.get("snippet") or "")):
                return False
            # A read: passage continues past the matched range, so a knowledge
            # row is identified by its document, revision and literal text.
            if item.document_id:
                return True
            return (candidate["reference"] == item.reference
                    and item.condition == str(candidate.get("condition") or "")[:3500])

        return any(matches(candidate) for candidate in candidates)

    active = await asyncio.gather(*(is_current(item) for item in sources.values()))
    current = {key for key, valid in zip(sources, active) if valid}
    published = [(statement, citations) for statement, citations in claims
                 if all(item.id in current for item, _ in citations)]
    if not published:
        return "", {}
    if isinstance(decision.get("claims"), list) and len(claims) < len(decision["claims"]):
        gaps.append("部分结论缺少可核对的原文或适用条件。")
    if len(published) < len(claims):
        gaps.append("部分来源已变化，相关结论需要重新查询。")
    return format_knowledge_answer(published, gaps)


def format_knowledge_answer(claims, gaps):
    sources = {}
    for _, citations in claims:
        for item, _ in citations:
            sources.setdefault(item.id, item)
    numbers = {key: number for number, key in enumerate(sources, 1)}
    lines = [("**机制背景** " if all(item.background_only for item, _ in citations) else "")
             + statement + ("\n\n" if statement.rstrip().endswith(("|", "```")) else " ") + " ".join(
        f"[{number}]" for number in dict.fromkeys(numbers[item.id] for item, _ in citations))
        for statement, citations in claims]
    if gaps:
        lines.append("**待确认** " + "；".join(gaps))
    if sources:
        lines.append("**来源**\n" + "\n".join(
            f"- [{numbers[key]}] {item.title} · {item.heading}" for key, item in sources.items()))
    metadata = [{"doc_id": item.document_id, "title": item.title, "heading": item.heading,
                 "reference": item.reference, "revision": item.revision, "source_url": item.source_url,
                 **({"license": item.license, "background_only": True} if item.background_only else {})}
                for item in sources.values()]
    body = re.sub(r"\*{0,3}REDACTED\*{0,3}", "请查阅授权原文", "\n\n".join(lines))
    return body, {"knowledge_route": "reviewed", "knowledge_sources": metadata}
