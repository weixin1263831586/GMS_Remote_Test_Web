"""Unit tests for the unified ``foundation.ai`` model infrastructure."""

from __future__ import annotations

import unittest
from unittest.mock import Mock

from foundation.ai import (
    API_FORMAT_ANTHROPIC,
    API_FORMAT_OPENAI,
    CompletionRequest,
    ModelGateway,
    ProviderCircuitBreaker,
    build_chat_request,
    build_vision_messages,
    clear_transport_caches,
    is_strict_local_url,
    models_endpoint_url,
    normalize_provider_error,
    probe_models_endpoint,
    provider_catalog,
    resolve_auth_required,
    resolve_direct_mode,
)
from foundation.ai.transport import post_chat


def _json_response(status_code: int, payload: dict):
    resp = Mock()
    resp.status_code = status_code
    resp.json.return_value = payload
    resp.text = str(payload)
    return resp


class FoundationAIGatewayTests(unittest.TestCase):
    def setUp(self) -> None:
        clear_transport_caches()

    def tearDown(self) -> None:
        clear_transport_caches()

    def test_strict_local_url_and_auto_direct(self):
        self.assertTrue(is_strict_local_url("http://127.0.0.1:11434"))
        self.assertTrue(is_strict_local_url("http://localhost:8000/v1"))
        self.assertTrue(is_strict_local_url("http://172.16.14.50:3000"))
        self.assertTrue(is_strict_local_url("http://192.168.1.20:3000"))
        self.assertFalse(is_strict_local_url("https://example.invalid"))
        self.assertFalse(is_strict_local_url("http://user:pass@127.0.0.1:8000"))
        self.assertFalse(is_strict_local_url("http://127.0.0.1:8000?token=1"))

        self.assertTrue(resolve_direct_mode({"base_url": "http://192.168.1.20:3000"}))
        self.assertFalse(resolve_direct_mode({"base_url": "https://api.example.com/v1"}))
        self.assertFalse(resolve_direct_mode({"base_url": "http://192.168.1.20:3000", "direct": False}))

    def test_auth_required_preserves_fail_closed_and_supports_auto(self):
        local_default = {"base_url": "http://127.0.0.1:11434", "model": "qwen"}
        local_auto = {**local_default, "auth_required": "auto"}
        remote_auto = {"base_url": "https://api.example.com", "model": "m", "auth_required": "auto"}

        self.assertTrue(resolve_auth_required("ollama", local_default))
        self.assertFalse(resolve_auth_required("ollama", local_auto))
        self.assertTrue(resolve_auth_required("remote", remote_auto))

    def test_provider_catalog_honors_primary_and_fallback_order(self):
        ai_cfg = {
            "enabled": True,
            "primary_provider": "p2",
            "fallback_providers": ["p3"],
            "providers": {
                "p1": {"enabled": True, "base_url": "http://127.0.0.1:8001", "model": "m1"},
                "p2": {"enabled": True, "base_url": "http://127.0.0.1:8002", "model": "m2"},
                "p3": {"enabled": True, "base_url": "http://127.0.0.1:8003", "model": "m3"},
                "p4": {"enabled": False, "base_url": "http://127.0.0.1:8004", "model": "m4"},
            },
        }
        order, _ = provider_catalog(ai_cfg)
        self.assertEqual(order, ["p2", "p3", "p1"])

    def test_thinking_rejection_is_cached_to_avoid_second_round_trip(self):
        cfg = {
            "enabled": True,
            "base_url": "http://127.0.0.1:8000",
            "model": "llama-3",
            "auth_required": False,
        }
        url, headers, data, fmt = build_chat_request(
            "local_llama",
            cfg,
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=128,
        )
        self.assertIn("disable_thinking", data)

        session = Mock()
        session.post.side_effect = [
            _json_response(400, {"error": {"message": "extra_forbidden: disable_thinking"}}),
            _json_response(200, {"choices": [{"message": {"content": "ok"}}]}),
        ]
        session.close = Mock()
        post_chat(url, headers, data, fmt, session_factory=lambda **kw: session)
        self.assertEqual(session.post.call_count, 2)

        # Second call for the same (origin, model) with cache enabled skips non-standard thinking keys.
        _, _, data2, _ = build_chat_request(
            "local_llama",
            cfg,
            messages=[{"role": "user", "content": "hi again"}],
            max_tokens=128,
            use_thinking_cache=True,
        )
        self.assertNotIn("disable_thinking", data2)
        self.assertEqual(data2.get("reasoning_effort"), "low")

    def test_circuit_breaker_skips_open_provider_during_failover(self):
        breaker = ProviderCircuitBreaker(failure_threshold=2, open_ttl=30.0)
        ai_cfg = {
            "enabled": True,
            "primary_provider": "primary_local",
            "fallback_providers": ["backup_local"],
            "providers": {
                "primary_local": {
                    "enabled": True,
                    "base_url": "http://127.0.0.1:8001",
                    "model": "m1",
                    "auth_required": False,
                },
                "backup_local": {
                    "enabled": True,
                    "base_url": "http://127.0.0.1:8002",
                    "model": "m2",
                    "auth_required": False,
                },
            },
        }
        calls: list[str] = []

        def fake_post(url, headers, data, api_format, **kw):
            calls.append(url)
            if "8001" in url:
                return _json_response(503, {"error": "overloaded"})
            return _json_response(200, {"choices": [{"message": {"content": '{"ok": true}'}}]})

        gw = ModelGateway(ai_cfg, circuit_breaker=breaker, post_fn=fake_post)
        r1 = gw.complete_json(CompletionRequest(user_prompt="1", profile="structured_json", required_keys=("ok",)))
        r2 = gw.complete_json(CompletionRequest(user_prompt="2", profile="structured_json", required_keys=("ok",)))
        self.assertTrue(r1.success and r1.fallback_used and r1.data == {"ok": True})
        self.assertTrue(r2.success and r2.fallback_used)
        self.assertTrue(breaker.is_open("primary_local"))

        calls.clear()
        r3 = gw.complete_json(CompletionRequest(user_prompt="3", profile="structured_json", required_keys=("ok",)))
        self.assertTrue(r3.success)
        self.assertEqual(r3.provider, "backup_local")
        self.assertEqual(len(calls), 1)
        self.assertIn("8002", calls[0])

    def test_vision_messages_and_models_probe(self):
        anthropic_msgs = build_vision_messages(
            "desc",
            ["data:image/png;base64,AAAA"],
            api_format=API_FORMAT_ANTHROPIC,
            system_prompt="sys",
        )
        self.assertEqual(anthropic_msgs[-1]["content"][1]["type"], "image")
        openai_msgs = build_vision_messages(
            "desc",
            ["data:image/png;base64,AAAA"],
            api_format=API_FORMAT_OPENAI,
        )
        self.assertEqual(openai_msgs[-1]["content"][1]["type"], "image_url")

        self.assertEqual(models_endpoint_url("http://127.0.0.1:11434"), "http://127.0.0.1:11434/v1/models")
        self.assertEqual(models_endpoint_url("http://127.0.0.1:11434/v1/chat/completions"), "http://127.0.0.1:11434/v1/models")

        cfg = {
            "enabled": True,
            "providers": {
                "ollama": {
                    "enabled": True,
                    "base_url": "http://127.0.0.1:11434",
                    "model": "qwen2.5",
                    "auth_required": "auto",
                }
            },
        }
        fake_session = Mock()
        fake_session.get.return_value = _json_response(200, {"data": [{"id": "qwen2.5"}]})
        fake_session.close = Mock()
        probed = probe_models_endpoint(cfg, "ollama", session_factory=lambda **kw: fake_session)
        self.assertTrue(probed["available"])
        self.assertEqual(probed["probe_mode"], "models")
        self.assertEqual(probed["discovered_models"], ["qwen2.5"])

    def test_normalize_provider_error_redacts_and_formats(self):
        msg = normalize_provider_error("glm_local: quota exceeded")
        self.assertIn("本地模型额度已用尽", msg)
        auth_msg = normalize_provider_error("remote: 401 Unauthorized")
        self.assertIn("鉴权失败", auth_msg)

    def test_openai_and_anthropic_native_tool_calling_normalization(self):
        tools = [{
            "type": "function",
            "function": {
                "name": "call_tool",
                "description": "Invoke tool",
                "parameters": {"type": "object", "properties": {"tool": {"type": "string"}}},
            },
        }]
        openai_cfg = {
            "enabled": True,
            "primary_provider": "oa",
            "providers": {"oa": {"enabled": True, "base_url": "http://127.0.0.1:8010/v1", "model": "gpt", "auth_required": False}},
        }
        anthropic_cfg = {
            "enabled": True,
            "primary_provider": "ant",
            "providers": {"ant": {"enabled": True, "base_url": "https://api.anthropic.com", "model": "claude", "api_key": "k-test"}},
        }

        captured = []

        def fake_openai(url, headers, data, api_format, **kw):
            captured.append((api_format, data))
            return _json_response(200, {
                "choices": [{
                    "finish_reason": "tool_calls",
                    "message": {
                        "content": None,
                        "tool_calls": [{
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "call_tool", "arguments": '{"tool":"devices_list","params":{}}'},
                        }],
                    },
                }],
            })

        def fake_anthropic(url, headers, data, api_format, **kw):
            captured.append((api_format, data))
            return _json_response(200, {
                "stop_reason": "tool_use",
                "content": [{
                    "type": "tool_use",
                    "id": "tu_1",
                    "name": "call_tool",
                    "input": {"tool": "test_preflight_check", "params": {"test_type": "gts"}},
                }],
            })

        oa_resp = ModelGateway(openai_cfg, post_fn=fake_openai).complete(
            CompletionRequest(user_prompt="check", tools=tools, tool_choice="auto")
        )
        self.assertTrue(oa_resp.success)
        self.assertEqual(len(oa_resp.tool_calls), 1)
        self.assertEqual(oa_resp.tool_calls[0]["name"], "call_tool")
        self.assertEqual(oa_resp.tool_calls[0]["arguments"], {"tool": "devices_list", "params": {}})
        self.assertEqual(captured[0][1]["tool_choice"], "auto")

        ant_resp = ModelGateway(anthropic_cfg, post_fn=fake_anthropic).complete(
            CompletionRequest(user_prompt="check", tools=tools, tool_choice="auto")
        )
        self.assertTrue(ant_resp.success)
        self.assertEqual(len(ant_resp.tool_calls), 1)
        self.assertEqual(ant_resp.tool_calls[0]["arguments"]["tool"], "test_preflight_check")
        self.assertIn("input_schema", captured[1][1]["tools"][0])
        self.assertEqual(captured[1][1]["tool_choice"], {"type": "auto"})


if __name__ == "__main__":
    unittest.main()
