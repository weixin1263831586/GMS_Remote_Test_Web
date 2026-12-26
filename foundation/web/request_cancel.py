"""Cooperative cancellation for request-scoped blocking work.

A route that hands blocking work to a worker thread keeps running after the
client goes away unless something translates the disconnect into a signal the
worker can observe. This helper performs that translation once, so every model
call reached from a request can be stopped by the same predicate instead of
each route inventing its own watcher.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from foundation.task_runtime.tasks import run_owned_task, run_periodic


logger = logging.getLogger(__name__)
POLL_INTERVAL_SECONDS = 0.5


class RequestCancellation:
    """Thread-safe stop predicate fed by a client-disconnect watcher."""

    __slots__ = ("_stopped", "_watcher", "_watcher_request")

    def __init__(self) -> None:
        self._stopped = False
        self._watcher: asyncio.Task | None = None
        self._watcher_request: Any = None

    def __call__(self) -> bool:
        return self._stopped

    @property
    def stopped(self) -> bool:
        return self._stopped

    def stop(self) -> None:
        self._stopped = True

    async def _poll(self) -> None:
        """One disconnect check; a connection that cannot be polled is not a disconnect."""
        if await self._watcher_request.is_disconnected():
            self._stopped = True

    def _bind(self, request: Any) -> None:
        if request is None or self._watcher is not None:
            return
        self._watcher_request = request

        async def tick() -> float | None:
            try:
                await self._poll()
            except asyncio.CancelledError:
                raise
            except Exception:
                # Keep the call's own timeout instead of failing it here.
                logger.debug("client disconnect probe failed", exc_info=True)
            return None

        self._watcher = asyncio.create_task(
            run_periodic(
                tick,
                interval=POLL_INTERVAL_SECONDS,
                logger=logger,
                name="request-disconnect-watch",
                stopped=lambda: self._stopped,
            )
        )

    async def _release(self) -> None:
        watcher, self._watcher = self._watcher, None
        if watcher is not None:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)


@asynccontextmanager
async def request_cancellation(request: Any):
    """Yield a stop predicate that turns a client disconnect into ``True``."""
    cancellation = RequestCancellation()
    cancellation._bind(request)
    try:
        yield cancellation
    finally:
        await cancellation._release()


async def run_until_disconnect(
    request: Any,
    operation: Callable[[RequestCancellation], Awaitable[Any]],
) -> Any:
    """Run ``operation`` and let it observe a disconnect through its stop predicate."""
    async with request_cancellation(request) as stop:
        return await run_owned_task(operation(stop))
