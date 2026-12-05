from foundation.diagnosis_gate import bind_claims, confirmed_source_errors, report_conclusion_gate
from foundation.diagnosis_version import report_version_context, source_version_matches


def test_commit_and_label_are_distinct():
    commit = "a" * 40
    assert source_version_matches({"commit": commit}, "", {"source_revision": commit})
    assert not source_version_matches({"commit": commit}, "", {"source_revision": "HEAD"})
    context = report_version_context({"build_id": "build-1", "suite_version": "17_r1"}, has_source_candidates=True)
    assert context["status"] == "candidate"
    assert context["missing"]


def test_claim_binding_and_confirmed_source_gate():
    ledger = [{"evidence_id": "EV-1", "refs": ["#100"], "reproducible": True}]
    assert not bind_claims({"evidence": [{"reference": "#1000"}]}, ledger)[0]["evidence_ids"]
    assert confirmed_source_errors({}, {"root_cause_type": "confirmed"})
    assert report_conclusion_gate({"ai_result": {"root_cause": "model hypothesis"}})["status"] == "possible"


def test_confirmed_requires_an_actual_bound_reference():
    gate = {"reproducible_source_evidence_count": 1,
            "evidence_ledger": [{"evidence_id": "source-1", "reproducible": True}],
            "claim_bindings": []}
    assert confirmed_source_errors(gate, {"root_cause_type": "confirmed"})
    gate["claim_bindings"] = [{"evidence_ids": ["source-1"]}]
    assert not confirmed_source_errors(gate, {"root_cause_type": "confirmed"})


def test_suite_label_does_not_override_conflicting_commit():
    context = {"suite_version": "17_r1", "commit": "a" * 40}
    assert not source_version_matches(context, "17_r1", {"source_revision": "b" * 40})
    assert not source_version_matches(context, "17_r1", {"source_revision": "HEAD"})
    assert source_version_matches(context, "17_r1", {"source_revision": "a" * 40})


def test_version_context_uses_only_verified_current_attempt():
    from foundation.diagnosis_version import device_version_from_getprop

    parsed = device_version_from_getprop(
        "[ro.build.fingerprint]: [fp-a]\n[ro.build.id]: [BUILD]\n"
        "[private.token]: [secret]\n[ro.build.id]: [OTHER]"
    )
    assert parsed == {"build_fingerprint": "fp-a"}
    base = {"reference": "cluster:1", "sha256": "a" * 64,
            "attempt_id": "attempt-1", "integrity": "verified", "device_version": parsed}
    evidence = [base, {**base, "reference": "cluster:2", "attempt_id": "other"},
                {**base, "reference": "cluster:3", "integrity": "unverified"},
                {**base, "reference": "cluster:4", "device_version": {"build_fingerprint": "fp-b"}}]
    result = report_version_context({"attempt_id": "attempt-1"}, has_source_candidates=True,
                                    linked_evidence=evidence)
    assert len(result["verified_device_snapshots"]) == 2
    assert result["device_fingerprint_conflict"]
    assert result["status"] == "candidate"
