import asyncio

import pytest

from features.diagnosis import EvidenceBatch, run_diagnosis
from features.diagnosis.service import RequiredEvidenceUnavailableError


@pytest.mark.asyncio
async def test_evidence_precedes_synthesis():
    async def source():
        await asyncio.sleep(0)
        return EvidenceBatch([{"path": "Test.java"}], "partial")

    async def broken():
        raise RuntimeError("provider unavailable")

    async def synthesize(batches):
        assert batches["source"].status == "partial"
        assert batches["logs"].status == "failed"
        return {"root_cause": "unknown"}

    result, batches = await run_diagnosis(
        {"source": source, "logs": broken}, synthesize
    )
    assert result["root_cause"] == "unknown"
    assert batches["logs"].value is None


@pytest.mark.asyncio
async def test_required_failure_prevents_model():
    async def broken():
        raise ValueError("required provider unavailable")

    async def synthesize(batches):
        pytest.fail("synthesis must not run")

    with pytest.raises(ValueError):
        await run_diagnosis({"suite": broken}, synthesize, required={"suite": {"available"}})


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["failed", "empty_or_unavailable", "partial"])
async def test_required_provider_must_return_an_accepted_status(status):
    async def collect():
        return EvidenceBatch(None, status)

    async def synthesize(batches):
        pytest.fail("missing required evidence must not reach synthesis")

    with pytest.raises(RequiredEvidenceUnavailableError, match=status):
        await run_diagnosis({"suite": collect}, synthesize, required={"suite": {"available"}})


@pytest.mark.asyncio
async def test_cancel_collection_cleans_tasks():
    started = asyncio.Event()
    cleaned = asyncio.Event()

    async def collect():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    async def synthesize(batches):
        pytest.fail("cancelled diagnosis must not synthesize")

    task = asyncio.create_task(run_diagnosis({"logs": collect}, synthesize))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cleaned.is_set()
