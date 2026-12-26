"""Logging configuration and correlation for Controller and Worker processes."""

from __future__ import annotations

import functools
import logging
import re
import sys
from contextlib import contextmanager
from contextvars import ContextVar, copy_context

from foundation.config.runtime_env import env_get


_ALIASES = {
    'WARN': 'WARNING',
    'FATAL': 'CRITICAL',
}

request_correlation: ContextVar[tuple[str, str] | None] = ContextVar('request_correlation', default=None)
_LOG_ID = re.compile(r'[A-Za-z0-9_.:-]{1,128}')


def call_in_context(func, /, *args, **kwargs):
    """Bind the caller's contextvars for one ``run_in_executor`` job.

    ``asyncio.to_thread`` already copies the context. ``run_in_executor`` does
    not, so only those call sites use this wrapper.
    """
    context = copy_context()
    return functools.partial(context.run, func, *args, **kwargs)


@contextmanager
def correlated_logs(request_id: str, trace_id: str):
    """Attach validated identifiers for the duration of a request or queued command."""
    request_id = request_id if _LOG_ID.fullmatch(request_id) else ''
    trace_id = trace_id if _LOG_ID.fullmatch(trace_id) else request_id
    token = request_correlation.set((request_id, trace_id) if trace_id else None)
    try:
        yield
    finally:
        request_correlation.reset(token)


class _CorrelatedFormatter(logging.Formatter):
    def __init__(self, formatter: logging.Formatter):
        super().__init__()
        self._formatter = formatter

    def format(self, record: logging.LogRecord) -> str:
        line = self._formatter.format(record)
        correlation = request_correlation.get()
        if not correlation:
            return line
        request_id, trace_id = correlation
        first, newline, continuation = line.partition('\n')
        return f'{first} [request_id={request_id} trace_id={trace_id}]{newline}{continuation}'


def resolve_log_level(raw: str | None, *, default: int = logging.INFO) -> int:
    """Map ``GMS_LOG_LEVEL`` to a logging level.

    Accepts standard level names, the ``WARN`` / ``FATAL`` aliases, and a
    non-negative integer. Blank input uses ``default``. An unknown value
    falls back to INFO and writes one warning to stderr.
    """

    text = str(raw or '').strip().upper()
    if not text:
        return default
    level = getattr(logging, _ALIASES.get(text, text), None)
    if isinstance(level, int):
        return level
    try:
        numeric = int(text)
    except ValueError:
        numeric = -1
    if numeric >= 0:
        return numeric
    print(f'Unknown GMS_LOG_LEVEL {raw!r}; using INFO', file=sys.stderr)
    return default


def configure_stderr_logging(raw: str | None = None) -> int:
    """Apply ``GMS_LOG_LEVEL`` even when the root logger already has a handler.

    ``basicConfig`` ignores ``level`` once any handler exists (uvicorn imports
    the app that way). Setting the root level afterwards keeps the flag
    effective without replacing handlers the server already installed.
    """

    if raw is None:
        raw = env_get('GMS_LOG_LEVEL', 'INFO')
    level = resolve_log_level(raw)
    logging.basicConfig(
        level=level,
        stream=sys.stderr,
        format='%(asctime)s %(levelname)s %(name)s %(message)s',
    )
    root = logging.getLogger()
    root.setLevel(level)
    for handler in root.handlers:
        if type(handler) is logging.StreamHandler and handler.stream is sys.stderr and (
            handler.formatter is None or type(handler.formatter) is logging.Formatter
        ):
            handler.setFormatter(_CorrelatedFormatter(handler.formatter or logging.Formatter()))
    return level
