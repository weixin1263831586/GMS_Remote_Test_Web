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
