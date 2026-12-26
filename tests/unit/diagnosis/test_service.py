import asyncio

import pytest

from foundation.diagnosis import EvidenceBatch, run_diagnosis
from foundation.diagnosis.service import RequiredEvidenceUnavailableError


async def _revalidate_test_batch(name, batch):
    return True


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


@pytest.mark.asyncio
async def test_run_diagnosis_supports_bounded_supplement_and_stage_checkpoints():
    recorded: list[tuple[str, dict]] = []
    calls = {"synth": 0, "supp": 0}

    async def collect_initial():
        return EvidenceBatch(["base"], "partial")

    async def synthesize(batches):
        calls["synth"] += 1
        return {"items": list(batches.keys()), "count": calls["synth"]}

    async def supplement(result, batches):
        calls["supp"] += 1
        if "extra" not in batches:
            return {"extra": ["added"]}
        return None

    result, batches = await run_diagnosis(
        {"initial": collect_initial},
        synthesize,
        supplement=supplement,
        max_supplement_rounds=2,
        stage_recorder=lambda stage, detail: recorded.append((stage, detail)),
    )
    assert calls["synth"] == 2
    assert calls["supp"] == 2
    assert "extra" in batches
    assert result["count"] == 2
    assert [stage for stage, _ in recorded] == ["collecting", "synthesizing", "supplementing", "completed"]


@pytest.mark.asyncio
async def test_serializable_collection_is_not_repeated_on_resume():
    calls = {"source": 0}
    recorded: list[tuple[str, dict]] = []

    async def source():
        calls["source"] += 1
        return EvidenceBatch({"path": "A.java"}, "available")

    async def synthesize(batches):
        return {"path": batches["source"].value["path"], "calls": calls["source"]}

    first, _ = await run_diagnosis(
        {"source": source},
        synthesize,
        stage_recorder=lambda stage, detail: recorded.append((stage, detail)),
    )
    collecting = next(detail for stage, detail in recorded if stage == "collecting")
    assert collecting["batches"]["source"]["value"] == {"path": "A.java"}
    assert first["calls"] == 1

    second, batches = await run_diagnosis(
        {"source": source},
        synthesize,
        resume_from={"collecting": collecting},
        revalidate_batch=_revalidate_test_batch,
    )
    assert calls["source"] == 1
    assert second["calls"] == 1
    assert batches["source"].status == "available"
    assert batches["source"].value == {"path": "A.java"}


@pytest.mark.asyncio
async def test_non_round_trippable_collection_runs_again():
    calls = {"source": 0}
    recorded: list[tuple[str, dict]] = []

    async def source():
        calls["source"] += 1
        return ("hit", {"n": calls["source"]})

    async def synthesize(batches):
        return {"value": batches["source"].value}

    await run_diagnosis(
        {"source": source},
        synthesize,
        stage_recorder=lambda stage, detail: recorded.append((stage, detail)),
    )
    collecting = next(detail for stage, detail in recorded if stage == "collecting")
    assert "batches" not in collecting
    await run_diagnosis({"source": source}, synthesize, resume_from={"collecting": collecting})
    await run_diagnosis(
        {"source": source},
        synthesize,
        resume_from={
            "collecting": {
                "batches": {"source": {"status": "available", "value": ("hit", {"n": 1})}},
            },
        },
    )
    assert calls["source"] == 3


@pytest.mark.asyncio
async def test_resume_reuses_available_batches_and_recollects_incomplete_ones():
    calls = []
    stages = []
    names = ["ready", "partial", "failed", "empty", "nonserializable"]

    def provider(name):
        async def collect():
            calls.append(name)
            return EvidenceBatch({"name": name}, "available")
        return collect

    async def synthesize(batches):
        return [batch.value["name"] for batch in batches.values()]

    checkpoint = {
        "providers": sorted(names),
        "batches": {
            "ready": {"status": "available", "value": {"name": "ready"}},
            "partial": {"status": "partial", "value": []},
            "failed": {"status": "failed", "value": None},
            "empty": {"status": "empty_or_unavailable", "value": []},
        },
    }
    result, batches = await run_diagnosis(
        {name: provider(name) for name in names}, synthesize,
        resume_from={"collecting": checkpoint},
        revalidate_batch=_revalidate_test_batch,
        stage_recorder=lambda stage, detail: stages.append((stage, detail)),
    )
    assert set(calls) == set(names) - {"ready"}
    assert result == names
    assert all(batch.status == "available" for batch in batches.values())
    assert stages[0][1]["batches"]["failed"]["status"] == "available"


@pytest.mark.asyncio
async def test_nonserializable_provider_does_not_discard_other_checkpoint_evidence():
    calls = []
    stages = []

    async def ready():
        calls.append("ready")
        return {"path": "A.java"}

    async def opaque():
        calls.append("opaque")
        return ("non-round-trippable",)

    async def synthesize(batches):
        return batches["ready"].value

    providers = {"ready": ready, "opaque": opaque}
    await run_diagnosis(providers, synthesize, stage_recorder=lambda s, d: stages.append((s, d)))
    checkpoint = stages[0][1]
    assert set(checkpoint["batches"]) == {"ready"}
    await run_diagnosis(providers, synthesize, resume_from={"collecting": checkpoint},
                        revalidate_batch=_revalidate_test_batch)
    assert calls.count("ready") == 1
    assert calls.count("opaque") == 2

@pytest.mark.asyncio
@pytest.mark.parametrize("verifier_state", ["absent", "denied", "error", "accepted"])
async def test_checkpoint_reuse_requires_current_verification(verifier_state):
    async def collect():
        return EvidenceBatch({"version": "current"}, "available")

    async def synthesize(batches):
        return batches["source"].value

    async def verify(name, batch):
        assert name == "source"
        assert batch.value == {"version": "old"}
        if verifier_state == "error":
            raise PermissionError("permission revoked")
        return verifier_state == "accepted"

    result, _ = await run_diagnosis(
        {"source": collect},
        synthesize,
        resume_from={"collecting": {
            "providers": ["source"],
            "batches": {"source": {"status": "available", "value": {"version": "old"}}},
        }},
        revalidate_batch=None if verifier_state == "absent" else verify,
    )
    assert result == {"version": "old" if verifier_state == "accepted" else "current"}
