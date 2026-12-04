"""GMS_LOG_LEVEL parsing."""

import logging

from foundation.log_setup import _CorrelatedFormatter, correlated_logs, resolve_log_level


def test_resolve_log_level_accepts_names_aliases_and_numbers(capsys):
    assert resolve_log_level('debug') == logging.DEBUG
    assert resolve_log_level(' WARN ') == logging.WARNING
    assert resolve_log_level('fatal') == logging.CRITICAL
    assert resolve_log_level('20') == logging.INFO
    assert resolve_log_level(None) == logging.INFO
    assert resolve_log_level('   ') == logging.INFO
    assert resolve_log_level('nope') == logging.INFO
    assert 'Unknown GMS_LOG_LEVEL' in capsys.readouterr().err


def test_log_trace_is_scoped_and_untrusted_ids_cannot_inject_lines():
    formatter = _CorrelatedFormatter(logging.Formatter('%(message)s'))
    event = logging.LogRecord('ssh', logging.INFO, __file__, 1, 'command finished', (), None)
    assert formatter.format(event) == 'command finished'
    with correlated_logs('web-request', 'web-trace'):
        assert formatter.format(event) == 'command finished [request_id=web-request trace_id=web-trace]'
        with correlated_logs('command', 'trace\ninjected'):
            assert formatter.format(event) == 'command finished [request_id=command trace_id=command]'
        assert 'trace_id=web-trace' in formatter.format(event)
    assert formatter.format(event) == 'command finished'
