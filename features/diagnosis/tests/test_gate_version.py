from foundation.diagnosis_gate import bind_claims, confirmed_source_errors, report_conclusion_gate
from foundation.diagnosis_version import SourceVersionMatch, report_version_context, resolve_source_version


def test_commit_and_label_are_distinct():
    commit = "a" * 40
    assert resolve_source_version({"commit": commit}, "", {"source_revision": commit}) is SourceVersionMatch.SOURCE_COMMIT
    assert resolve_source_version({"commit": commit}, "", {"source_revision": "HEAD"}) is SourceVersionMatch.UNKNOWN
    context = report_version_context({"build_id": "build-1", "suite_version": "17_r1"}, has_source_candidates=True)
    assert context["status"] == "candidate"
    assert context["missing"]


def test_claim_binding_and_confirmed_source_gate():
    ledger = [{"evidence_id": "EV-1", "refs": ["#100"], "reproducible": True}]
    assert not bind_claims({"evidence": [{"reference": "#1000"}]}, ledger)[0]["evidence_ids"]
    assert confirmed_source_errors({}, {"root_cause_type": "confirmed"})
    assert report_conclusion_gate({"ai_result": {"root_cause": "model hypothesis"}})["status"] == "possible"


def test_claim_binding_uses_citation_and_exact_recorded_path():
    ledger = [{"evidence_id": "EV-100", "refs": ["kernel/mmap.c"]},
              {"evidence_id": "EV-001", "refs": ["#100"]}]
    evidence = [
        {"reference": "", "fact": "kernel/mmap.c"},
        {"reference": "kernel/mmap.c.bak"},
        {"reference": "kernel/mmap.c:12"},
        {"reference": "EV-100"},
        {"reference": "EV-999 and #100"},
    ]
    assert [item["evidence_ids"] for item in bind_claims({"evidence": evidence}, ledger)] == [
        [], [], ["EV-100"], ["EV-100"], [],
    ]


def test_confirmed_requires_an_actual_bound_reference():
    gate = {"reproducible_source_evidence_count": 1,
            "evidence_ledger": [{"evidence_id": "source-1", "reproducible": True, "source_operation": "read"}],
            "claim_bindings": []}
    assert confirmed_source_errors(gate, {"root_cause_type": "confirmed"})
    gate["claim_bindings"] = [{"evidence_ids": ["source-1"]}]
    assert not confirmed_source_errors(gate, {"root_cause_type": "confirmed"})


def test_suite_label_does_not_override_conflicting_commit():
    context = {"suite_version": "17_r1", "commit": "a" * 40}
    assert resolve_source_version(context, "17_r1", {}) is SourceVersionMatch.SUITE_LABEL
    assert resolve_source_version(context, "17_r1", {"source_revision": "b" * 40}) is SourceVersionMatch.CONFLICT
    assert resolve_source_version(context, "17_r1", {"source_revision": "HEAD"}) is SourceVersionMatch.UNKNOWN
    assert resolve_source_version(context, "17_r1", {"source_revision": "a" * 40}) is SourceVersionMatch.SOURCE_COMMIT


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
    unbound = report_version_context({}, has_source_candidates=True,
                                     linked_evidence=[{**base, "attempt_id": None}])
    assert unbound["verified_device_snapshots"] == []
