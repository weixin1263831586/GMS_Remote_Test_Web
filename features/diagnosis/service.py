"""Collect authorized evidence before synthesis, without inferring coverage."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, TypeVar


logger = logging.getLogger(__name__)
_Result = TypeVar('_Result')


@dataclass(frozen=True)
class EvidenceBatch:
    value: Any
    status: str

    def __post_init__(self):
        if self.status not in {"available", "empty_or_unavailable", "partial", "failed"}:
            raise ValueError("Unknown evidence collection status")


async def run_diagnosis(
    providers: Mapping[str, Callable[[], Awaitable[Any]]],
    synthesize: Callable[[Mapping[str, EvidenceBatch]], Awaitable[_Result]],
    *,
    required: frozenset[str] = frozenset(),
) -> tuple[_Result, dict[str, EvidenceBatch]]:
    """Collect authorized sources concurrently, then synthesize exactly once.

    Availability is not completeness or provenance. Domain adapters own
    authorization and collection-specific coverage checks.
    """
    async def collect(name, provider):
        try:
            value = await provider()
            if isinstance(value, EvidenceBatch):
                return value
            return EvidenceBatch(value, "available" if value else "empty_or_unavailable")
        except asyncio.CancelledError:
            raise
        except Exception:
            if name in required:
                raise
            logger.warning("Diagnosis evidence provider failed: %s", name)
            return EvidenceBatch(None, "failed")

    tasks = [asyncio.create_task(collect(name, provider))
             for name, provider in providers.items()]
    try:
        values = await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
    batches = dict(zip(providers, values))
    return await synthesize(batches), batches
