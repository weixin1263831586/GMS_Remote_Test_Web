"""Unified startup task reconciliation registry and periodic job supervisor.

Consolidates:
1. ``StartupReconcilerRegistry`` — domain-level startup interrupted-task
   reconciliation hooks invoked once in a uniform loop during bootstrap,
   eliminating scattered ad-hoc startup recovery blocks in ``bootstrap/lifecycle.py``.
2. ``BackgroundSupervisor`` — uniform registration, start, status snapshot,
   and graceful cancellation of periodic ``asyncio.Task`` background loops.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StartupReconcilerSpec:
    """One registered startup reconciliation hook."""

    name: str
    handler: Callable[[], Any]


class StartupReconcilerRegistry:
    """Ordered registry of startup interrupted-task reconcilers."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._specs: dict[str, StartupReconcilerSpec] = {}

    def register(self, name: str, handler: Callable[[], Any]) -> StartupReconcilerSpec:
        cleaned = str(name or "").strip()
        if not cleaned:
            raise ValueError("startup reconciler name is required")
        spec = StartupReconcilerSpec(name=cleaned, handler=handler)
        with self._lock:
            self._specs[cleaned] = spec
        return spec

    def list_reconcilers(self) -> list[StartupReconcilerSpec]:
        with self._lock:
            return list(self._specs.values())

    def run_all(self) -> dict[str, Any]:
        """Execute every registered startup reconciler with isolated error handling."""
        results: dict[str, Any] = {}
        for spec in self.list_reconcilers():
            try:
                outcome = spec.handler()
                results[spec.name] = outcome
                if isinstance(outcome, (list, tuple, set)) and outcome:
                    logger.info("Startup reconciliation [%s] closed %s item(s)", spec.name, len(outcome))
                elif isinstance(outcome, int) and outcome > 0:
                    logger.info("Startup reconciliation [%s] closed %s item(s)", spec.name, outcome)
            except Exception:
                logger.exception("Startup reconciliation [%s] failed", spec.name)
                results[spec.name] = None
        return results

    def clear(self) -> None:
        with self._lock:
            self._specs.clear()


class BackgroundSupervisor:
    """Manages named periodic asyncio background tasks with unified shutdown."""

    def __init__(self) -> None:
        self._tasks: dict[str, asyncio.Task[Any]] = {}

    def spawn(self, name: str, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        cleaned = str(name or "").strip()
        if not cleaned:
            raise ValueError("background task name is required")
        task = asyncio.create_task(coro, name=f"bg:{cleaned}")
        self._tasks[cleaned] = task
        return task

    def status(self) -> dict[str, str]:
        snapshot: dict[str, str] = {}
        for name, task in self._tasks.items():
            if task.cancelled():
                snapshot[name] = "cancelled"
            elif task.done():
                snapshot[name] = "failed" if task.exception() else "done"
            else:
                snapshot[name] = "running"
        return snapshot

    async def shutdown(self) -> None:
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()


startup_reconciler_registry = StartupReconcilerRegistry()
