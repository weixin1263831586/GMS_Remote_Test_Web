"""Read-only public documentation for explicit Vendor API property lookups."""

import re

from features.assistant.executor import executor
from features.assistant.session_log import _append_step
from features.knowledge import android_property_names


_VENDOR_API_URL = "https://source.android.com/docs/core/architecture/api-flags"
_VENDOR_PROPERTY_QUESTION = re.compile(
    r"(?:请)?(?:查询|说明|解释|介绍)?\s*"
    r"(?:Android\s*(?P<version>1[3-7])?(?:\s*QPR[1-3])?\s*(?:版本)?\s*)?"
    r"`?(?P<property>ro\.(?:board\.(?:first_api_level|api_level|api_frozen)|"
    r"vendor\.api_level|product\.first_api_level|llndk\.api_level))`?"
    r"\s*(?:的)?\s*(?:属性)?\s*(?:要求|定义|含义|是什么|如何设置|怎么设置)?[？?。]?",
    re.IGNORECASE,
)


async def lookup_vendor_property(session, request, message: str) -> str | None:
    """Return indexed excerpts with provenance, without calling a planning model."""
    match = _VENDOR_PROPERTY_QUESTION.fullmatch(message.strip())
    if not match:
        return None
    name = match["property"].lower()
    params = {"query": name, "sources": ["web_documents"], "limit": 8}
    if match["version"] and match["version"] != "13":
        params["android_api_level"] = int(match["version"]) + 20
    outcome = await executor.execute(session, request, "android_internals_search", params)
    if not outcome.success or not isinstance(outcome.data, dict):
        return None

    excerpts = []
    for row in (outcome.data.get("results") or [])[:8]:
        if not isinstance(row, dict) or (row.get("extra") or {}).get("status") != "indexed":
            continue
        snippet = str(row.get("snippet") or "")
        if name not in android_property_names(snippet):
            continue
        url = next((value for anchor in row.get("source_anchors") or [] if isinstance(anchor, dict)
                    and isinstance(value := anchor.get("url"), str) and value.split("#", 1)[0] == _VENDOR_API_URL), "")
        if not url:
            continue
        title = str(row.get("chapter") or "Vendor API level")
        revision = str(row.get("source_revision") or "")[:12]
        excerpts.append(f"**{title}**\n{snippet[:700]}\n来源 {url}" + (f"（索引修订 `{revision}`）" if revision else ""))

    if excerpts:
        _append_step(session, "公开 Android 属性检索", "done", f"取得 {len(excerpts)} 条精确匹配的 AOSP 文档摘录")
        return (f"规划模型暂时未完成，本轮使用公开 AOSP 索引查找 `{name}`。"
                "摘录的适用范围以各章节为准。\n\n" + "\n\n".join(excerpts))
    _append_step(session, "公开 Android 属性检索", "warning", "本地索引未命中当前 AOSP 属性原文")
    return (f"规划模型暂时未完成，本地公开索引也未命中 `{name}` 的 AOSP 原文。"
            "可按设备的 Android 版本核对 Vendor API level 对应章节。\n" + _VENDOR_API_URL)
