"""Collect authorized evidence before synthesis, without inferring coverage."""
from __future__ import annotations

import asyncio
import json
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


def _json_round_trips(value: Any) -> bool:
    """True when JSON persistence restores this value unchanged."""
    try:
        restored = json.loads(json.dumps(value, ensure_ascii=False))
    except (TypeError, ValueError):
        return False
    return restored == value


def _serializable_batches(batches: Mapping[str, EvidenceBatch]) -> dict[str, dict[str, Any]] | None:
    """Return every batch only when each one survives a JSON round trip.

    A partial checkpoint would make the next executor invent the values that
    could not be stored. Report evidence often holds tuples and live objects,
    so those runs collect again.
    """
    encoded: dict[str, dict[str, Any]] = {}
    for name, batch in batches.items():
        payload = {"status": batch.status, "value": batch.value}
        if not _json_round_trips(payload):
            return None
        encoded[name] = payload
    return encoded


async def run_diagnosis(
    providers: Mapping[str, Callable[[], Awaitable[Any]]],
    synthesize: Callable[[Mapping[str, EvidenceBatch]], Awaitable[_Result]],
    *,
    required: Mapping[str, Collection[str]] | None = None,
    supplement: Callable[[_Result, Mapping[str, EvidenceBatch]], Awaitable[Mapping[str, Any] | None]] | None = None,
    max_supplement_rounds: int = 1,
    stage_recorder: Callable[[str, dict[str, Any]], None] | None = None,
    resume_from: Mapping[str, Any] | None = None,
) -> tuple[_Result, dict[str, EvidenceBatch]]:
    """Collect authorized sources concurrently, synthesize, and optionally run bounded supplemental collection.

    Required sources declare which collection states may reach synthesis.
    Domain adapters own authorization and collection-specific coverage checks.
    ``resume_from`` is the stage map of an interrupted run. Collection is
    skipped only when every stored batch round-trips through JSON. The skipped
    path does not rewrite the collecting checkpoint.
    """
    requirements = required or {}
    if requirements.keys() - providers.keys():
        raise ValueError("Required evidence providers are missing")

    def _record(stage: str, detail: dict[str, Any]) -> None:
        if stage_recorder is not None:
            stage_recorder(stage, detail)

    def _admit(name: str, value: Any) -> EvidenceBatch:
        """Apply the same admissibility rule to initial and supplemental evidence."""
        batch = value if isinstance(value, EvidenceBatch) else EvidenceBatch(
            value, "available" if value else "empty_or_unavailable",
        )
        if name in requirements and (batch.status == "failed" or batch.status not in requirements[name]):
            raise RequiredEvidenceUnavailableError(f"Required diagnosis evidence {name}: {batch.status}")
        return batch

    def _restore(saved: Mapping[str, Any] | None) -> dict[str, EvidenceBatch] | None:
        if not isinstance(saved, Mapping):
            return None
        collecting = saved.get("collecting")
        if not isinstance(collecting, Mapping):
            return None
        raw = collecting.get("batches")
        if not isinstance(raw, Mapping) or set(raw) != set(providers):
            return None
        restored: dict[str, EvidenceBatch] = {}
        for name in providers:
            item = raw.get(name)
            if not isinstance(item, Mapping) or "status" not in item or "value" not in item:
                return None
            status = item["status"]
            value = item["value"]
            if not isinstance(status, str) or not _json_round_trips(status) or not _json_round_trips(value):
                return None
            try:
                restored[name] = _admit(name, EvidenceBatch(value, status))
            except (RequiredEvidenceUnavailableError, ValueError):
                return None
        return restored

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
        return _admit(name, value)

    batches = _restore(resume_from)
    if batches is None:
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
        detail: dict[str, Any] = {"providers": sorted(providers)}
        safe = _serializable_batches(batches)
        if safe is not None:
            detail["batches"] = safe
        _record("collecting", detail)
    _record(
        "synthesizing",
        {"statuses": {name: batch.status for name, batch in batches.items()}},
    )
    result = await synthesize(batches)
    rounds = max(0, int(max_supplement_rounds))
    for round_index in range(rounds):
        if supplement is None:
            break
        extra = await supplement(result, batches)
        if not extra:
            break
        _record(
            "supplementing",
            {"round": round_index + 1, "keys": sorted(extra)},
        )
        # Supplemental collection must never trade a required evidence batch for
        # a worse state after synthesis already accepted the first round.
        admitted = {key: _admit(key, value) for key, value in extra.items()}
        batches.update(admitted)
        result = await synthesize(batches)
    _record("completed", {"statuses": {name: batch.status for name, batch in batches.items()}})
    return result, batches
