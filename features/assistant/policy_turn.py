"""Plan public CDD reads and hand protected Partner queries to the browser."""

import asyncio
import re
from urllib.parse import urlsplit

from features.gms import policy_android_versions, policy_followup_target, policy_lookup_target

from .session_log import _append_step, append_gms_policy_lookup


_CDD = re.compile(r"\bCDD\b|source\.android\.com/docs/compatibility", re.I)
_PARTNER = re.compile(r"\b(?:GMS|VSR|MADA|EDLA)\b|docs\.partner\.android\.com", re.I)
_COMPARE = re.compile(r"对比|比较|区别|差异|分别|compare|differences?|versus|\bvs\b", re.I)
_PUBLIC_TOKEN = re.compile(r"POL-[0-9a-f]{24}")
_QUERY_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_.-]*")
_QUERY_STOP = {"android", "cdd", "gms", "vsr", "edla", "mada", "compare", "difference", "differences", "vs",
               "and", "with", "between", "for", "what", "are", "requirements", "policy"}


def is_policy_comparison(question):
    return bool(_CDD.search(question) and _PARTNER.search(question) and _COMPARE.search(question))


def comparison_target(question):
    if not is_policy_comparison(question):
        return ""
    target = policy_lookup_target(_CDD.sub("", question))
    return target if target.startswith("section:") else ""


def session_policy_followup(session, question):
    """Use only the immediately preceding assistant turn, including restored transcripts."""
    messages = session.get("messages") or []
    if messages and messages[-1].get("role") == "user" and messages[-1].get("content") == question:
        messages = messages[:-1]
    if not messages or messages[-1].get("role") != "assistant":
        return "", False
    data = messages[-1].get("data") or {}
    target = policy_followup_target(data.get("gms_policy_lookup"), question)
    return target, bool(target and data.get("gms_policy_with_cdd"))


def _public_query(question, target):
    if target.startswith("section:feature:"):
        return target.removeprefix("section:feature:").split(";", 1)[0]
    words = [word for word in _QUERY_WORD.findall(question) if word.casefold() not in _QUERY_STOP]
    if words:
        return " ".join(words)[:200]
    if target.startswith("section:topic:"):
        return target.removeprefix("section:topic:").split(";", 1)[0]
    return ""


def _rows(outcome):
    return (outcome.data.get("results") or []) if outcome.success and isinstance(outcome.data, dict) else []


async def _cdd_excerpts(session, request, execute, query, version):
    params = {"sources": ["web_documents"], "cdd_only": True}
    if version:
        if not version.isdecimal() or int(version) < 14:
            return []
        params["android_api_level"] = int(version) + 20
    hits = _rows(await execute(session, request, "android_internals_search", {**params, "query": query, "limit": 6}))
    terms = set(_QUERY_WORD.findall(query.casefold())) - _QUERY_STOP
    refs = list(dict.fromkeys(row["source_path"] for row in hits if isinstance(row, dict)
                             and isinstance(row.get("source_path"), str) and _PUBLIC_TOKEN.fullmatch(row["source_path"])
                             and terms.intersection(_QUERY_WORD.findall(str(row.get("snippet") or "").casefold()))))[:3]
    reads = await asyncio.gather(*(execute(session, request, "android_internals_search",
                                           {**params, "query": ref, "limit": 1}) for ref in refs))
    excerpts = []
    for ref, outcome in zip(refs, reads):
        for row in _rows(outcome):
            if not isinstance(row, dict) or row.get("token") != ref or row.get("kind") != "cdd":
                continue
            original, url = row.get("original"), row.get("url")
            if not isinstance(original, str) or not original or not isinstance(url, str):
                continue
            if (urlsplit(url).netloc != "source.android.com" or not url.startswith("https://")
                    or not terms.intersection(_QUERY_WORD.findall(original.casefold()))):
                continue
            if version and str(row.get("android_version")) != version:
                continue
            condition = row.get("condition") or ""
            if len(original) + len(condition) > 3500:
                continue
            section = str(row.get("requirement_id") or row.get("section") or "CDD 条款")
            header = f"**Android {row['android_version']} · {section}**\n"
            quoted = "\n".join(f"> {line}" for line in (condition + "\n" + original).strip().splitlines())
            excerpts.append(f"{header}{quoted}\n\n[公开 CDD 原文]({url})")
    return excerpts


async def append_policy_reply(session, request, question, target, *, execute, compare=False):
    """Retrieve public excerpts only. The protected result is read by the human UI."""
    if not compare:
        append_gms_policy_lookup(session, target)
        return
    query = _public_query(question, target)
    versions = policy_android_versions(question) or [None]
    lines = ["**公开 Android CDD**"]
    if query:
        results = await asyncio.gather(*(_cdd_excerpts(session, request, execute, query, version)
                                         for version in versions[:3]))
        for version, excerpts in zip(versions, results):
            lines.extend(excerpts or [f"未在公开索引中找到可核对的{' Android ' + version if version else ''} CDD 条款。"])
    else:
        lines.append("请提供要对比的功能名称或 CDD 条款号。")
    if len(versions) > 3:
        lines.append("本轮展示前三个指定版本，请分批查询其余版本。")
    if session.get("status") == "cancelled":
        return
    _append_step(session, "公开 CDD 来源核对", "done", "已按请求范围单独读取公开规范索引。")
    lines.extend(["**Google Partner 政策**", "下方读取授权原文。各来源按条款及适用条件分别判断。"])
    append_gms_policy_lookup(session, target, public_comparison="\n\n".join(lines))
