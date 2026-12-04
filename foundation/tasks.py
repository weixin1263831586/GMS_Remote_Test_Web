from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection, Mapping
from typing import Any


def task_transition_allowed(
    current: str, target: str, transitions: Mapping[str, Collection[str]],
) -> bool:
    """Check a domain's transition table, including explicitly allowed self-transitions."""
    return target in transitions.get(current, ())


async def run_periodic(
    tick: Callable[[], Awaitable[float | None]],
    *,
    interval: float,
    logger: logging.Logger,
    name: str,
    initial_delay: float = 0,
    error_delay: float | None = None,
    stopped: Callable[[], bool] | None = None,
) -> None:
    """Run one tick at a time, with cancellation and an optional per-tick interval."""
    if initial_delay:
        await asyncio.sleep(initial_delay)
    while stopped is None or not stopped():
        try:
            next_interval = await tick()
        except Exception:
            logger.exception('%s failed', name)
            next_interval = error_delay
        await asyncio.sleep(interval if next_interval is None else next_interval)


class SingleFlightTask:
    """Own one asynchronous operation and prevent duplicate concurrent starts."""

    def __init__(self):
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self.last_result: Any = None
        self.last_error: BaseException | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def task(self) -> asyncio.Task | None:
        return self._task

    async def start(
        self,
        operation: Callable[[], Awaitable[Any]],
    ) -> asyncio.Task:
        async with self._lock:
            if self.running:
                return self._task
            self.last_result = None
            self.last_error = None
            self._task = asyncio.create_task(self._run(operation))
            return self._task

    async def _run(self, operation: Callable[[], Awaitable[Any]]) -> Any:
        try:
            self.last_result = await operation()
            return self.last_result
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            self.last_error = exc
            raise

    async def cancel(self) -> None:
        async with self._lock:
            task = self._task
            if task is None or task.done():
                self._task = None
                return
            task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        finally:
            async with self._lock:
                if self._task is task:
                    self._task = None
