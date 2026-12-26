"""android_internals_search 工具链路回归（ADR 0014 version-aware 补全）。

覆盖两条评审发现的断裂：

1. tool schema 缺 ``android_api_level``（API/CLI/MCP 均支持而 assistant 缺）；
2. ``_build_call_kwargs`` 只绑定 ``req``/``body`` 形参，而
   ``external_api.search_external`` 的请求体形参名是 ``payload``，
   经 executor_ref 直调必现缺参。
"""

from __future__ import annotations

import unittest

from fastapi import Depends

from features.assistant.executor import ActionExecutor
from features.assistant.tools import knowledge_agent_tools
from foundation.web.error_model import ApiError


def _tool():
    return next(t for t in knowledge_agent_tools() if t.name == "android_internals_search")


class AndroidInternalsToolSchemaTests(unittest.TestCase):
    def test_short_display_name_keeps_full_retrieval_contract(self):
        tool = _tool()
        self.assertEqual(tool.display_name, "搜索外部知识源")
        self.assertIn("POL-", tool.description)
        self.assertIn("原条款", tool.description)
        query = next(param for param in tool.params if param["name"] == "query")
        self.assertIn("compare:", query["desc"])

    def test_policy_prompt_separates_go_from_low_ram(self):
        from features.assistant.project_agent import _PROTOCOL

        self.assertIn("query 使用该完整 POL- 引用", _PROTOCOL)
        self.assertIn("不能仅凭 isLowRamDevice()", _PROTOCOL)

    def test_schema_exposes_android_api_level(self):
        params = {p["name"]: p for p in _tool().params}
        self.assertIn("android_api_level", params)
        self.assertEqual(params["android_api_level"]["type"], "integer")
        self.assertFalse(params["android_api_level"]["required"])


class BuildCallKwargsBindingTests(unittest.TestCase):
    """executor_ref 直调 search_external 时 payload 形参必须绑定为请求模型。"""

    def setUp(self):
        import importlib

        self.executor = ActionExecutor()
        self._func = importlib.import_module(
            "features.knowledge.external_api"
        ).search_external

    def test_payload_bound_with_android_api_level(self):
        kwargs = self.executor._build_call_kwargs(
            self._func, _tool(), None,
            {"query": "lmkd", "limit": 3, "android_api_level": 36},
        )
        payload = kwargs["payload"]
        self.assertEqual(payload.android_api_level, 36)
        self.assertEqual(payload.limit, 3)

    def test_payload_defaults_without_optional_params(self):
        kwargs = self.executor._build_call_kwargs(
            self._func, _tool(), None, {"query": "binder"},
        )
        payload = kwargs["payload"]
        self.assertIsNone(payload.android_api_level)
        self.assertEqual(payload.sources, [])

    def test_payload_rejects_out_of_range_api_level(self):
        from pydantic import ValidationError

        with self.assertRaises(ValidationError):
            self.executor._build_call_kwargs(
                self._func, _tool(), None,
                {"query": "anr", "android_api_level": 5000},
            )

    def test_caller_cannot_supply_dependency_parameter(self):
        def guarded(_admin=Depends(lambda _request: None)):
            return _admin

        with self.assertRaises(ApiError) as exc:
            self.executor._build_call_kwargs(
                guarded, _tool(), object(), {"_admin": None},
            )
        self.assertEqual(exc.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main()
