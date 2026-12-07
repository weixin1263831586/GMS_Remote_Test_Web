"""Collect authorized evidence before synthesis, without inferring coverage."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass
from typing import Any, TypeVar

from foundation.tasks import run_owned_task


logger = logging.getLogger(__name__)
_Result = TypeVar('_Result')


@dataclass(frozen=True)
class EvidenceBatch:
    value: Any
    status: str

    def __post_init__(self):
        if self.status not in {"available", "empty_or_unavailable", "partial", "failed"}:
            raise ValueError("Unknown evidence collection status")


class RequiredEvidenceUnavailableError(RuntimeError):
    """A required provider finished without an admissible result."""


async def run_diagnosis(
    providers: Mapping[str, Callable[[], Awaitable[Any]]],
    synthesize: Callable[[Mapping[str, EvidenceBatch]], Awaitable[_Result]],
    *,
    required: Mapping[str, Collection[str]] | None = None,
) -> tuple[_Result, dict[str, EvidenceBatch]]:
    """Collect authorized sources concurrently, then synthesize exactly once.

    Required sources declare which collection states may reach synthesis.
    Domain adapters own authorization and collection-specific coverage checks.
    """
    requirements = required or {}
    if requirements.keys() - providers.keys():
        raise ValueError("Required evidence providers are missing")

    async def collect(name, provider):
        try:
            value = await provider()
        except asyncio.CancelledError:
            raise
        except Exception:
            if name in requirements:
                raise
            logger.warning("Diagnosis evidence provider failed: %s", name)
            return EvidenceBatch(None, "failed")
        batch = value if isinstance(value, EvidenceBatch) else EvidenceBatch(
            value, "available" if value else "empty_or_unavailable",
        )
        if name in requirements and (batch.status == "failed" or batch.status not in requirements[name]):
            raise RequiredEvidenceUnavailableError(f"Required diagnosis evidence {name}: {batch.status}")
        return batch

    tasks = [asyncio.create_task(collect(name, provider))
             for name, provider in providers.items()]
    try:
        values = await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await run_owned_task(asyncio.gather(*tasks, return_exceptions=True))
    batches = dict(zip(providers, values))
    return await synthesize(batches), batches
