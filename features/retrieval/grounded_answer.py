"""Domain-neutral, bounded evidence/answer contract for single-pass Q&A.

Providers authorize and resolve passages; callers choose a model. The contract
checks literal citations, not semantic entailment or whole-corpus coverage.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

from .claim_values import claim_values_supported


@dataclass(frozen=True)
class AnswerEvidence:
    id: str
    reference: str
    revision: str
    title: str
    heading: str
    text: str
    document_id: str
    condition: str = ""
    source_url: str = ""
    android_version: str = ""
    background_only: bool = False
    license: str = ""

    def prompt_row(self):
        return {"id": self.id, "title": self.title, "section": self.heading, "text": self.text,
                **({"condition": self.condition} if self.condition else {}),
                **({"android_version": self.android_version} if self.android_version else {}),
                **({"background_only": True} if self.background_only else {})}


def collect_answer_evidence(items, *, max_chars=24000, limit=18):
    evidence = []
    seen = set()
    remaining = max_chars
    for item in items:
        if not isinstance(item, dict):
            continue
        ref, rev, text = (item.get(key) for key in ("reference", "source_revision", "snippet"))
        if not all(isinstance(value, str) and value for value in (ref, rev, text)):
            continue
        if not isinstance(item.get("doc_id"), str) or (ref, rev) in seen:
            continue
        # Never silently cut a selected passage.
        if len(text) > remaining:
            continue
        evidence.append(AnswerEvidence(
            f"E{len(evidence) + 1}", ref, rev, str(item.get("title") or "")[:300],
            str(item.get("heading_path") or "")[:400], text, item["doc_id"],
            str(item.get("condition") or "")[:3500], str(item.get("source_url") or "")[:1200],
            str(item.get("android_version") or "")[:20],
            item.get("background_only") is True, str(item.get("license") or "")[:300],
        ))
        seen.add((ref, rev))
        remaining -= len(text)
        if len(evidence) >= limit:
            break
    return evidence


_COMMAND_LINE = re.compile(r"^\s*(?:\$\s+)?(?:adb|fastboot|getprop|setprop|settings|wm|am|pm|cmd|input|dumpsys|svc|logcat)\b")
_STS_TOPIC = re.compile(r"(?:查询\s*)?sts\s*(?:测试\s*)?命令(?:是什么)?[？?。]?", re.IGNORECASE)
_STS_PLAN = re.compile(r"(?<![a-z0-9_/.-])run[ \t]+sts(?:[-_][a-z0-9]+)*(?![a-z0-9_-])", re.IGNORECASE)
_LINK = re.compile(r"""\b(?:https?|ftp)://[^\s<>"'`\[\]，。；、！？：“”]+""", re.IGNORECASE)


def _links(text):
    links = set()
    for match in _LINK.finditer(text):
        url = match[0].rstrip(".,;!?")
        # Unwrap Markdown or prose delimiters while preserving balanced URL parentheses.
        while url.endswith(")") and url.count(")") > url.count("("):
            url = url[:-1]
        links.add(url)
    return links


def is_sts_command_lookup(question):
    """Match a general STS plan lookup without a platform or version qualifier."""
    return bool(_STS_TOPIC.fullmatch(question))


def sts_plan_commands(text):
    """Return literal Tradefed STS plan prefixes, preserving source spelling."""
    return list(dict.fromkeys(_STS_PLAN.findall(text)))


def commands_supported(statement, quotes):
    # Validate explicit Android command strings, not prose or output lines.
    blocks = re.findall(r"\x60{3,}[^\r\n]*\r?\n([\s\S]*?)\x60{3,}", statement)
    remainder = re.sub(r"\x60{3,}[^\r\n]*\r?\n[\s\S]*?\x60{3,}", "", statement)
    blocks.extend(re.findall(r"\x60([^\x60\r\n]+)\x60", remainder))
    blocks.append(re.sub(r"\x60[^\x60\r\n]+\x60", "", remainder))
    originals = "\n".join(quotes)
    if not set(sts_plan_commands(statement)) <= set(sts_plan_commands(originals)):
        return False
    for block in blocks:
        for line in block.splitlines():
            command = line.strip().removeprefix("$ ").strip()
            if _COMMAND_LINE.match(line) or _STS_PLAN.match(command):
                boundary = r"(?=$|[\x60\r\n。；，;,!?)]|\.(?![\w.-]))"
                if not re.search(r"(?<![\w./-])" + re.escape(command) + boundary, originals):
                    return False
    return True


def parse_grounded_answer(raw, evidence):
    """Parse an answer and retain statements supported by the exact-evidence checks."""
    if not isinstance(raw, str) or len(raw) > 40000:
        return [], []
    try:
        raw = raw.strip()
        if raw.startswith("```json") and raw.endswith("```"):
            raw = raw[7:-3].strip()
        result = json.loads(raw)
    except (ValueError, TypeError):
        return [], []
    return validate_grounded_answer(result, evidence)


def validate_grounded_answer(result, evidence):
    if not isinstance(result, dict):
        return [], []
    by_id = {item.id: item for item in evidence}
    claims = []
    for row in (result.get("claims") if isinstance(result.get("claims"), list) else [])[:12]:
        if not isinstance(row, dict):
            continue
        statement = row.get("statement")
        citations = row.get("citations")
        if not isinstance(statement, str) or not statement.strip() or len(statement) > 1200:
            continue
        if not isinstance(citations, list) or not 1 <= len(citations) <= 4:
            continue
        checked = []
        for cite in citations:
            if not isinstance(cite, dict) or not isinstance(cite.get("id"), str):
                break
            item = by_id.get(cite["id"])
            quote = cite.get("quote")
            if (not item or not isinstance(quote, str) or not 4 <= len(quote) <= 900
                    or (quote not in item.text and quote not in item.condition)):
                break
            checked.append((item, quote))
        quotes = [quote for _, quote in checked]
        cited_links = _links("\n".join((*quotes, *(item.source_url for item, _ in checked))))
        if (len(checked) == len(citations) and commands_supported(statement, quotes)
                and _links(statement) <= cited_links
                and claim_values_supported(statement, quotes,
                                           conditions=[item.condition for item, _ in checked if item.condition],
                                           versions=[item.android_version for item, _ in checked if item.android_version],
                                           policy=any(item.source_url for item, _ in checked))):
            claims.append((statement.strip(), checked))
    gaps = result.get("unresolved")
    gaps = [value.strip()[:300] for value in gaps[:5] if isinstance(value, str) and value.strip()] if isinstance(gaps, list) else []
    return claims, _user_facing_gaps(gaps)


# Gaps describe what the cited documents do not answer. Pipeline internals
# (context, retrieval, index, model) and personal data the reader never
# supplied must not surface as "open questions".
_INTERNAL_GAP = re.compile(
    r"上下文|证据|索引|检索|模型|引用文本|可引用|片段|复述|"
    r"evidence|retrieval|index|context window|snippet|quoted text|"
    # "you did not provide X" restates the question rather than the document.
    r"^(?:未|没有|并未|也没)\s*(?:提供|给出|列出|单列)",
    re.IGNORECASE,
)
MAX_GAPS = 2
MAX_GAP_CHARS = 120


def _user_facing_gaps(gaps):
    kept = []
    for gap in gaps:
        text = re.sub(r"^\s*(?:待确认|说明|注)[:：]\s*", "", gap).strip().rstrip("；;。 ")
        if not text or _INTERNAL_GAP.search(text):
            continue
        if len(text) > MAX_GAP_CHARS:
            cut = max(text.rfind(mark, 0, MAX_GAP_CHARS) for mark in "，,；;。")
            text = (text[:cut] if cut > 20 else text[:MAX_GAP_CHARS]).rstrip("，,；;。 ") + "…"
        if text not in kept:
            kept.append(text)
        if len(kept) >= MAX_GAPS:
            break
    return kept
