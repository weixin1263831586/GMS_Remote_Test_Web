"""Report failure analysis uses the shared completion budget and result."""

from unittest.mock import Mock

from features.reports.failure_analysis import ReportFailureAnalyzer


def _analyzer():
    return ReportFailureAnalyzer({
        "enabled": True,
        "primary_provider": "local",
        "providers": {
            "local": {
                "enabled": True,
                "base_url": "http://127.0.0.1:9",
                "model": "m",
                "api_key": "k",
                "api_format": "openai",
                "max_tokens": 8000,
            },
            "remote": {
                "enabled": True,
                "base_url": "https://example.invalid",
                "model": "remote",
                "api_key": "k",
                "api_format": "openai",
            },
        },
    })


def test_truncated_reasoning_uses_the_shared_result_and_budget():
    analyzer = _analyzer()
    seen = {}

    def post(_url, _headers, data, _api_format, **_kwargs):
        seen["max_tokens"] = data["max_tokens"]
        return Mock(status_code=200, json=lambda: {
            "choices": [{
                "finish_reason": "length",
                "message": {
                    "content": "",
                    "reasoning": 'notes {"root_cause": "cache", "analysis": "stale entry"}',
                },
            }],
        })

    analyzer._post_chat = post
    result = analyzer.analyze_test_failure("Example", "testCase", "boom", auto_fetch_source=False)
    assert seen["max_tokens"] == 8000
    assert result["success"] is True
    assert result["status"] == "truncated"
    assert result["truncated"] is True
    assert result["root_cause"].endswith("cache")
    assert "stale entry" in result["analysis"]


def test_stop_does_not_call_the_provider_or_fail_over():
    analyzer = _analyzer()
    analyzer._post_chat = Mock(side_effect=AssertionError("posted"))
    result = analyzer.analyze_test_failure(
        "Example", "testCase", "boom", auto_fetch_source=False, stop=lambda: True,
    )
    assert result["status"] == "stopped"
    assert result["success"] is False
    analyzer._post_chat.assert_not_called()
