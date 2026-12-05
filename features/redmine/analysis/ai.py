"""Model-backed issue analysis and shared model execution."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import Callable
from typing import Any

import requests

from features.kkagent import build_chat_request, parse_response_text, post_chat
from features.redmine.analysis import AI_MODEL_MAX_TOKENS, AI_MODEL_TIMEOUT, _truncate
from features.redmine.config import config_manager
from foundation import runtime_env


logger = logging.getLogger(__name__)


class IssueModelAnalysis:
    def __init__(self, ai_analyzer_factory: Callable[..., Any] | None):
        self.ai_analyzer_factory = ai_analyzer_factory
        self._ai_config_cache: dict[str, Any] | None = None

    async def summarize_issue(self, issue_payload: dict[str, Any], failures: list[dict[str, Any]], references: list[dict[str, Any]]) -> dict[str, Any]:
        config = self.load_config()
        if self.ai_analyzer_factory is None:
            return {"success": False, "error": "AI model not configured"}
        analyzer = self.ai_analyzer_factory(config)
        provider_name = analyzer.get_primary_provider()
        if not provider_name:
            return {"success": False, "error": "AI model not configured"}
        provider = config.get("providers", {}).get(provider_name, {})
        prompt = self._build_ai_prompt(issue_payload, failures, references)
        try:
            return await asyncio.to_thread(self._call_model, analyzer, provider_name, provider, prompt)
        except Exception as exc:
            return {"success": False, "error": str(exc)}

    def load_config(self) -> dict[str, Any]:
        if self._ai_config_cache is not None:
            return self._ai_config_cache

        config = config_manager.load_config().get("ai_models", {}) or {}
        env_base_url = os.getenv("ANTHROPIC_BASE_URL", "").strip()
        env_model = os.getenv("ANTHROPIC_MODEL", "").strip()
        env_token = runtime_env.anthropic_auth_token()
        if not (env_base_url or env_model or env_token):
            self._ai_config_cache = config
            return config

        provider = dict((config.get("providers") or {}).get(config.get("primary_provider") or "", {}))
        provider.update({
            "name": "GLM-5.1 Local",
            "enabled": True,
            "api_format": "anthropic",
        })
        if env_base_url:
            provider["base_url"] = env_base_url
        if env_model:
            provider["model"] = env_model
        if env_token:
            provider["api_key"] = env_token

        result = {
            **config,
            "enabled": True,
            "primary_provider": "env_anthropic",
            "providers": {"env_anthropic": provider},
        }
        self._ai_config_cache = result
        return result

    def _call_model(self, analyzer: Any, provider_name: str, provider: dict[str, Any], prompt: str) -> dict[str, Any]:
        """Call the AI model and parse the structured seven-field JSON response."""
        raw = self.call_model_raw(provider_name, provider, prompt)
        try:
            match = re.search(r"\{.*\}", raw, re.S)
            result = json.loads(match.group(0) if match else raw)
            if isinstance(result, str):
                result = json.loads(result)
            # Handle nested summary in old format
            if isinstance(result.get("summary"), str) and result["summary"].lstrip().startswith("{"):
                nested = json.loads(result["summary"])
                nested["success"] = True
                nested["provider"] = provider_name
                return nested
            result["success"] = True
            result["provider"] = provider_name
            return result
        except Exception:
            return {"success": False, "provider": provider_name, "summary": raw[:1200], "reply_draft": ""}

    def call_model_raw(self, provider_name: str, provider: dict[str, Any], prompt: str) -> str:
        """Return one prompt's raw model text through the shared model gateway.

        Endpoint, credential header, payload and the thinking-control fallback
        come from ``features.kkagent`` so Redmine analysis cannot drift from the
        gateway other model callers use; the response text is parsed by the same
        shared parser. The provider chain is resolved by the caller, which owns
        failover.
        """
        base_url = provider.get("base_url") or ""
        model = provider.get("model") or ""
        if not base_url or not model:
            return ""
        try:
            url, headers, data, api_format = build_chat_request(
                provider_name,
                provider,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=AI_MODEL_MAX_TOKENS,
            )
        except ValueError as exc:
            # auth_headers reports an unconfigured credential by name only.
            logger.error("[RedmineAgent] model provider unavailable: %s", exc)
            return ""

        try:
            response = post_chat(url, headers, data, api_format, timeout=AI_MODEL_TIMEOUT)
        except requests.exceptions.RequestException as exc:
            logger.error("[RedmineAgent] model request failed: %s", exc)
            return ""
        if response.status_code != 200:
            logger.error("[RedmineAgent] model HTTP %s: %s", response.status_code, response.text[:300])
            return ""
        try:
            payload = response.json()
        except ValueError:
            logger.error("[RedmineAgent] model response is not JSON")
            return ""
        return parse_response_text(payload, api_format)

    def _build_ai_prompt(self, issue_payload: dict[str, Any], failures: list[dict[str, Any]], references: list[dict[str, Any]]) -> str:
        journals = issue_payload.get("journals_json") or []
        journals_text = "\n".join(
            f"[{j.get('created_on', '')}] {j.get('user', '')}: {j.get('notes', '')}"
            for j in journals[-5:]
        )[:2000]

        ref_text = "\n".join(
            f"- #{r.get('issue_id')} ({r.get('similarity_level', '')} 相似度{r.get('score', 0)}) {r.get('subject', '')} | {r.get('reason', '')}"
            for r in (references or [])[:5]
        )

        return f"""你是 Rockchip FAE 团队的 Android GMS/CTS/VTS/GTS 问题分析专家。
请分析以下 Redmine 问题并返回结构化 JSON。

## 问题信息
Redmine: #{issue_payload.get('issue_id')} {issue_payload.get('subject')}
描述:
{_truncate(issue_payload.get('description') or '', 3000)}

## 附件报告失败项
{json.dumps(failures[:10], ensure_ascii=False)[:8000]}

## 历史参考单
{ref_text or '暂无'}

## 历史沟通记录
{journals_text or '暂无'}

---

请严格按以下JSON格式返回（不要markdown标记，不要解释文字，直接返回JSON）：

{{
  "title": "简洁中文标题（含平台、Android版本、模块名、失败用例）",
  "problem_description": "问题现象的中文描述：客户报告了什么、什么场景下触发、什么设备/平台上",
  "error_info": "提取的核心报错信息，保留原始英文。长报错堆栈用```代码块包裹，包含异常类型、关键错误消息、堆栈中的失败位置",
  "error_analysis": "根因分析：为什么会触发此错误，底层机制是什么，与什么配置或代码相关",
  "solution": "具体的解决步骤（编号列表），包含文件路径和验证命令。shell命令用```shell代码块包裹（命令行$前缀），配置修改用```xml或```diff代码块",
  "patch_direction": "补丁方向。如涉及文件修改，必须用unified diff格式包裹在```diff代码块中，示例:\\n```diff\\n--- a/path/to/file\\n+++ b/path/to/file\\n@@ -1,4 +1,4 @@\\n-旧内容\\n+新内容\\n```\\n如涉及shell命令，用```shell代码块（$前缀）。XML配置用```xml代码块",
  "reference_redmine": [
    {{"issue_id": 12345, "reason": "同模块同失败原因，已解决"}}
  ]
}}

分析要点：
1. 从失败项的 module 和 name 中识别测试模块和用例
2. 从 reason/stack_trace 中提取实际的异常类型和触发点
3. 结合问题描述中客户提到的文件路径（如 config_user_types.xml）分析
4. 从参考单中找出同模块或同失败模式的已解决问题
5. patch_direction 要给出具体的文件路径和修改内容，不要笼统说"修改配置"
6. reference_redmine 从上面的历史参考单中选择确实相关的，并说明为什么相关
7. 代码块格式：diff内容用```diff（必须有--- a/file, +++ b/file, @@...@@, -/+行），shell命令用```shell（$前缀），XML配置用```xml，纯报错堆栈用```
"""
