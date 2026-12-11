import unittest
from unittest.mock import Mock, patch

from features.kkagent import UniversalAIAnalyzer
from features.reports import ReportFailureAnalyzer


def _completion_session(post):
    session = Mock()
    session.post = post
    session.close = Mock()
    return session


class ProviderRoutingTests(unittest.TestCase):
    def test_rag_local_route_never_uses_remote_named_local_or_fallback(self):
        analyzer = UniversalAIAnalyzer({
            "enabled": True, "primary_provider": "fake_local",
            "providers": {
                "fake_local": {"enabled": True, "base_url": "https://example.invalid", "model": "remote"},
                "private": {"enabled": True, "base_url": "http://192.168.1.20:3000",
                            "model": "fixture", "auth_required": False, "api_key": "fixture"},
            },
        })
        self.assertIsNone(analyzer.rag_local_provider("fake_local"))
        self.assertEqual(analyzer.rag_local_provider(), "private")
        with patch("features.kkagent.analyzer.post_chat") as post:
            post.return_value.status_code = 302
            result = analyzer.generate_local_rag("document", system_prompt="test", provider_name="private")
            self.assertFalse(result["success"])
            post.assert_called_once()
            self.assertFalse(post.call_args.kwargs["allow_redirects"])
            self.assertTrue(post.call_args.kwargs["direct"])
            self.assertTrue(post.call_args.args[0].startswith("http://192.168.1.20:3000/"))
        with patch("features.kkagent.analyzer.post_chat") as post:
            self.assertFalse(analyzer.generate_local_rag(
                "document", system_prompt="test", provider_name="fake_local")["success"])
            post.assert_not_called()

    def test_provider_status_distinguishes_enabled_from_ready_and_available(self):
        analyzer = UniversalAIAnalyzer({
            'enabled': True,
            'primary_provider': 'remote',
            'providers': {
                'private_model': {
                    'name': 'Private model',
                    'enabled': True,
                    'base_url': 'http://172.31.8.4:3000',
                    'model': 'local-model',
                    'api_key': '',
                },
                'remote': {
                    'enabled': True,
                    'base_url': 'https://example.invalid',
                    'model': 'remote-model',
                    'api_key': 'configured-token',
                },
            },
        })

        with patch.dict('os.environ', {'GMS_LOCAL_AI_API_KEY': ''}, clear=False):
            statuses = {
                item['provider']: item for item in analyzer.get_provider_statuses()
            }

        self.assertTrue(statuses['private_model']['local'])
        self.assertEqual(statuses['private_model']['state'], 'credential_missing')
        self.assertFalse(statuses['private_model']['credential_configured'])
        self.assertIsNone(statuses['private_model']['available'])
        self.assertEqual(statuses['remote']['state'], 'ready_to_probe')

    def test_probe_checks_only_requested_provider_without_fallback(self):
        analyzer = UniversalAIAnalyzer({
            'enabled': True,
            'providers': {
                'glm_local': {
                    'enabled': True,
                    'base_url': 'http://127.0.0.1:3000',
                    'model': 'local-model',
                    'auth_required': False,
                },
                'remote': {
                    'enabled': True,
                    'base_url': 'https://example.invalid',
                    'model': 'remote-model',
                    'api_key': 'configured-token',
                },
            },
        })

        with patch.object(
            analyzer,
            '_generate_with_provider',
            return_value={'success': True, 'content': 'OK'},
        ) as request:
            result = analyzer.probe_provider('glm_local')

        self.assertTrue(result['available'])
        self.assertEqual(result['state'], 'available')
        request.assert_called_once()
        self.assertEqual(request.call_args.args[0], 'glm_local')

    def test_probe_error_does_not_expose_embedded_credentials(self):
        analyzer = UniversalAIAnalyzer({
            'enabled': True,
            'providers': {
                'glm_local': {
                    'enabled': True,
                    'base_url': 'http://127.0.0.1:3000',
                    'model': 'local-model',
                    'auth_required': False,
                },
            },
        })

        with patch.object(
            analyzer,
            '_generate_with_provider',
            return_value={
                'success': False,
                'error': 'Bearer provider-secret api_key=provider-key',
            },
        ):
            result = analyzer.probe_provider('glm_local')

        self.assertNotIn('provider-secret', result['error'])
        self.assertNotIn('provider-key', result['error'])

    def test_generate_prefers_local_then_fails_over(self):
        analyzer = UniversalAIAnalyzer({
            'enabled': True,
            'providers': {
                'glm_local': {'enabled': True},
                'remote': {'enabled': True},
            },
        })

        def call(provider, *_args, **_kwargs):
            if provider == 'glm_local':
                return {'success': False, 'error': 'quota exceeded'}
            return {'success': True, 'content': 'fallback response'}

        with patch.object(
            analyzer,
            '_generate_with_provider',
            side_effect=call,
        ) as request:
            result = analyzer.generate(
                'hello',
                preferred_provider='glm_local',
            )

        self.assertTrue(result['success'])
        self.assertEqual(result['provider'], 'remote')
        self.assertEqual(result['content'], 'fallback response')
        self.assertTrue(result['fallback_used'])
        self.assertEqual(result['attempted_providers'], ['glm_local', 'remote'])
        self.assertIn('quota exceeded', result['provider_errors'][0])
        self.assertEqual(
            [item.args[0] for item in request.call_args_list],
            ['glm_local', 'remote'],
        )

    def test_generate_does_not_report_untried_backup_provider(self):
        analyzer = UniversalAIAnalyzer({
            'enabled': True,
            'providers': {
                'glm_local': {'enabled': True},
                'remote': {'enabled': True},
            },
        })

        with patch.object(
            analyzer,
            '_generate_with_provider',
            return_value={'success': True, 'content': 'local response'},
        ) as request:
            result = analyzer.generate('hello', preferred_provider='glm_local')

        self.assertTrue(result['success'])
        self.assertEqual(result['attempted_providers'], ['glm_local'])
        request.assert_called_once()

    def test_failure_analysis_prefers_local_then_fails_over(self):
        analyzer = ReportFailureAnalyzer({
            'enabled': True,
            'primary_provider': 'remote',
            'providers': {
                'glm_local': {
                    'enabled': True,
                    'base_url': 'http://172.16.0.2:3000',
                    'model': 'local-model',
                },
                'remote': {
                    'enabled': True,
                    'base_url': 'https://example.invalid',
                    'model': 'remote-model',
                },
            },
        })

        def call(provider, *_args, **_kwargs):
            if provider == 'glm_local':
                return {'success': False, 'error': 'quota exceeded'}
            return {
                'success': True,
                'root_cause': 'remote diagnosis',
                'analysis': 'details',
                'suggestions': ['fix'],
            }

        with patch.object(analyzer, '_call_aimodel', side_effect=call) as request:
            result = analyzer.analyze_test_failure(
                'ExampleTest', 'testFailure', 'assertion failed',
                auto_fetch_source=False,
                preferred_provider='glm_local',
            )

        self.assertTrue(result['success'])
        self.assertEqual(result['provider'], 'remote')
        self.assertTrue(result['fallback_used'])
        self.assertIn('quota exceeded', result['provider_errors'][0])
        self.assertEqual(
            [item.args[0] for item in request.call_args_list],
            ['glm_local', 'remote'],
        )

    def test_always_thinking_model_retries_with_reasoning_effort(self):
        """GLM-5.x 拒绝关闭思考时，去掉开关参数并改用 reasoning_effort=low 重试。"""
        analyzer = UniversalAIAnalyzer({
            'enabled': True,
            'providers': {
                'glm_local': {
                    'enabled': True,
                    'base_url': 'http://172.16.14.248:3000',
                    'model': 'GLM-5.2',
                    'api_key': 'k',
                    'api_format': 'openai',
                },
            },
        })

        class _Response:
            def __init__(self, status_code, payload):
                self.status_code = status_code
                self._payload = payload

            def json(self):
                return self._payload

        rejected = _Response(400, {
            'error': {'message': '该模型始终思考，不支持关闭思考；请使用 low、high 或 max。'},
        })
        accepted = _Response(200, {
            'choices': [{'message': {'content': '总结内容'}}],
        })

        posts = Mock(side_effect=[rejected, accepted])
        with patch(
            'features.kkagent.http_client.create_http_session',
            return_value=_completion_session(posts),
        ):
            result = analyzer.generate('生成周报', preferred_provider='glm_local')

        self.assertTrue(result['success'], result)
        self.assertEqual(result['content'], '总结内容')
        self.assertEqual(posts.call_count, 2)
        retry_payload = posts.call_args_list[1].kwargs['json']
        for key in ('disable_thinking', 'skip_reasoning', 'enable_thinking'):
            self.assertNotIn(key, retry_payload)
        self.assertEqual(retry_payload['reasoning_effort'], 'low')

    def test_regular_bad_request_does_not_retry_with_reasoning_effort(self):
        analyzer = UniversalAIAnalyzer({
            'enabled': True,
            'providers': {
                'glm_local': {
                    'enabled': True,
                    'base_url': 'http://172.16.14.248:3000',
                    'model': 'GLM-5.2',
                    'api_key': 'k',
                    'api_format': 'openai',
                },
            },
        })

        class _Response:
            status_code = 400

            def json(self):
                return {'error': {'message': 'invalid model'}}

        posts = Mock(return_value=_Response())
        with patch(
            'features.kkagent.http_client.create_http_session',
            return_value=_completion_session(posts),
        ):
            result = analyzer.generate('hello', preferred_provider='glm_local')

        self.assertFalse(result['success'])
        self.assertIn('API错误', result['provider_errors'][0])
        self.assertEqual(posts.call_count, 1)


if __name__ == '__main__':
    unittest.main()
