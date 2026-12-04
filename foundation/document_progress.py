"""Optional request-local progress for document decoders.

Events describe completed work in the current phase, never estimated time or
a fabricated whole-document percentage. No business or UI dependencies.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Callable

_sink: ContextVar[Callable | None] = ContextVar("document_progress_sink", default=None)

PHASES = frozenset({
    "preflight", "waiting_decoder", "converting", "reconciling",
    "exporting", "ocr_retry", "serializing", "reading", "extracting",
})


@contextmanager
def document_progress(sink):
    token = _sink.set(sink)
    try:
        yield
    finally:
        _sink.reset(token)


def emit_document_progress(phase, *, completed=None, total=None):
    if phase not in PHASES:
        return
    event = {"phase": phase}
    if type(total) is int and 0 < total and type(completed) is int and 0 <= completed <= total:
        event.update(completed=completed, total=total)
    sink = _sink.get()
    if sink is not None:
        sink(event)
