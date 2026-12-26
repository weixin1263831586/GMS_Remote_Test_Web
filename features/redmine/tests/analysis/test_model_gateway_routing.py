"""Redmine model calls must use the shared model gateway, not a private transport."""

from __future__ import annotations

import unittest
from unittest import mock

from features.redmine.analysis import ai as ai_module
from features.redmine.analysis.ai import IssueModelAnalysis
from foundation.ai import ModelCallStoppedError


class _Response:
    def __init__(self, status_code=200, payload=None, text=''):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def json(self):
        return self._payload


class ModelGatewayRoutingTests(unittest.TestCase):
    def setUp(self):
        self.analysis = IssueModelAnalysis(ai_analyzer_factory=None)

    def _call(self, provider, response=None):
        captured = {}

        def fake_post(url, headers, data, api_format, timeout=60, **kwargs):
            captured.update(url=url, headers=headers, data=data, api_format=api_format, timeout=timeout)
            return response if response is not None else _Response()

        with mock.patch.object(ai_module, 'post_chat', fake_post):
            text = self.analysis.call_model_raw('primary', provider, 'prompt')
        return text, captured

    def test_anthropic_provider_uses_gateway_endpoint_and_key_header(self):
        provider = {
            'api_format': 'anthropic',
            'base_url': 'https://model.example/api',
            'model': 'glm-5',
            'api_key': 'secret-key',
        }
        response = _Response(payload={'content': [{'type': 'text', 'text': 'answer'}]})

        text, captured = self._call(provider, response)

        self.assertEqual('answer', text)
        self.assertEqual(2400, captured['data']['max_tokens'])
        self.assertEqual('https://model.example/api/v1/messages', captured['url'])
        self.assertEqual('anthropic', captured['api_format'])
        self.assertEqual('secret-key', captured['headers']['x-api-key'])
        self.assertNotIn('Authorization', captured['headers'])
        self.assertEqual('glm-5', captured['data']['model'])
        self.assertEqual([{'role': 'user', 'content': 'prompt'}], captured['data']['messages'])

    def test_openai_provider_keeps_bearer_credentials_and_endpoint(self):
        provider = {
            'api_format': 'openai',
            'base_url': 'https://model.example/v1',
            'model': 'gpt-x',
            'api_key': 'secret-key',
        }
        response = _Response(payload={'choices': [{'message': {'content': 'answer'}}]})

        text, captured = self._call(provider, response)

        self.assertEqual('answer', text)
        self.assertEqual('https://model.example/v1/chat/completions', captured['url'])
        self.assertEqual('Bearer secret-key', captured['headers']['Authorization'])
        self.assertEqual('gpt-x', captured['data']['model'])

    def test_missing_credential_returns_empty_without_request(self):
        provider = {
            'api_format': 'openai',
            'base_url': 'https://model.example/v1',
            'model': 'gpt-x',
            'auth_required': True,
        }

        text, captured = self._call(provider)

        self.assertEqual('', text)
        self.assertEqual({}, captured)

    def test_unknown_response_shape_is_rejected_by_shared_parser(self):
        provider = {
            'api_format': 'openai',
            'base_url': 'https://model.example/v1',
            'model': 'gpt-x',
            'api_key': 'secret-key',
        }

        text, _captured = self._call(provider, _Response(payload={'unexpected': True}))

        # Unrecognized provider payloads must not become analysis text.
        self.assertEqual('', text)

    def test_incomplete_provider_config_skips_the_call(self):
        text, captured = self._call({'api_key': 'secret-key'})

        self.assertEqual('', text)
        self.assertEqual({}, captured)

    def test_provider_max_tokens_caps_the_shared_budget(self):
        provider = {
            'api_format': 'openai',
            'base_url': 'https://model.example/v1',
            'model': 'gpt-x',
            'api_key': 'secret-key',
            'max_tokens': 1000,
        }
        response = _Response(payload={'choices': [{'message': {'content': 'answer'}, 'finish_reason': 'stop'}]})

        text, captured = self._call(provider, response)

        self.assertEqual('answer', text)
        self.assertEqual(1000, captured['data']['max_tokens'])

    def test_http_error_returns_empty_without_raising(self):
        provider = {
            'api_format': 'openai',
            'base_url': 'https://model.example/v1',
            'model': 'gpt-x',
            'api_key': 'secret-key',
        }
        response = _Response(status_code=502, payload={'error': {'message': 'down'}}, text='down')

        text, captured = self._call(provider, response)

        self.assertEqual('', text)
        self.assertIn('url', captured)

    def test_stop_skips_the_request(self):
        provider = {
            'api_format': 'openai',
            'base_url': 'https://model.example/v1',
            'model': 'gpt-x',
            'api_key': 'secret-key',
        }

        with mock.patch.object(ai_module, 'post_chat', mock.Mock()) as post:
            text = self.analysis.call_model_raw('primary', provider, 'prompt', stop=lambda: True)
        self.assertEqual('', text)
        post.assert_not_called()

    def test_unconfirmed_stop_records_status_without_claiming_reclaimed(self):
        provider = {
            'api_format': 'openai',
            'base_url': 'https://model.example/v1',
            'model': 'gpt-x',
            'api_key': 'secret-key',
        }
        with mock.patch.object(
            ai_module,
            'post_chat',
            side_effect=ModelCallStoppedError(exited=False),
        ):
            raw = self.analysis.call_model_raw('primary', provider, 'prompt', stop=lambda: False)
            self.assertEqual('', raw)
            self.assertFalse(self.analysis.last_stop_confirmed)
            self.assertEqual('stop_unconfirmed', self.analysis.last_call_status)
            self.assertEqual(1, self.analysis.unconfirmed_stops)

            parsed = self.analysis._call_model(mock.Mock(), 'primary', provider, 'prompt', stop=lambda: False)
        self.assertFalse(parsed['success'])
        self.assertTrue(parsed['stopped'])
        self.assertFalse(parsed['exit_confirmed'])
        self.assertTrue(parsed['unconfirmed_exit'])
        self.assertEqual('stop_unconfirmed', parsed['status'])


if __name__ == '__main__':
    unittest.main()
