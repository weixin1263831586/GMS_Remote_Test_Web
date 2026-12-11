"""Regression tests for strict per-claim evidence and version gating."""

from __future__ import annotations

from foundation.diagnosis_gate import causal_links_from_claims, report_conclusion_gate


def _verified_diagnosis() -> dict:
    digest = 'a' * 64
    return {
        'root_cause_type': 'confirmed',
        'source_version_status': 'confirmed',
        'evidence_collection': {'suite': 'available', 'source': 'available'},
        'ai_result': {'root_cause': 'Null pointer dereference in DisplayPowerController'},
        'evidence_ledger': [
            {'evidence_id': 'EV-1', 'integrity': 'verified', 'sha256': digest},
            {'evidence_id': 'EV-2', 'integrity': 'verified', 'sha256': 'b' * 64},
        ],
        'claim_bindings': [{'reference': 'EV-1', 'evidence_ids': ['EV-1']}],
        'causal_links': [{'claim': 'null deref causes crash', 'evidence_ids': ['EV-1']}],
    }


def test_report_conclusion_gate_confirms_only_when_version_digest_and_causal_links_hold():
    gate = report_conclusion_gate(_verified_diagnosis())
    assert gate == {'status': 'confirmed', 'missing_information': []}


def test_report_conclusion_gate_blocks_missing_causal_links_even_with_confirmed_claims():
    diagnosis = _verified_diagnosis()
    diagnosis['causal_links'] = []
    gate = report_conclusion_gate(diagnosis)
    assert gate['status'] == 'unknown'
    assert 'Confirmed evidence is not tied to a causal link' in gate['missing_information']


def test_report_conclusion_gate_enforces_every_evidence_id_in_each_causal_link():
    diagnosis = _verified_diagnosis()
    diagnosis['causal_links'] = [{'claim': 'mixed link', 'evidence_ids': ['EV-1', 'EV-UNVERIFIED']}]
    gate = report_conclusion_gate(diagnosis)
    assert gate['status'] == 'unknown'
    assert 'Confirmed evidence is not tied to a causal link' in gate['missing_information']


def test_report_conclusion_gate_requires_causal_coverage_of_every_binding():
    diagnosis = _verified_diagnosis()
    diagnosis['claim_bindings'] = [
        {'reference': 'EV-1', 'evidence_ids': ['EV-1']},
        {'reference': 'EV-2', 'evidence_ids': ['EV-2']},
    ]
    gate = report_conclusion_gate(diagnosis)
    assert gate['status'] == 'unknown'
    assert 'Confirmed evidence is not tied to a causal link' in gate['missing_information']


def test_report_conclusion_gate_rejects_version_conflict():
    diagnosis = _verified_diagnosis()
    diagnosis['source_version_status'] = 'conflict'
    gate = report_conclusion_gate(diagnosis)
    assert gate['status'] == 'unknown'
    assert 'Conflicting source/build version evidence' in gate['missing_information']


def test_causal_links_from_claims_drops_non_direct_relationships():
    claims = [
        {'claim_type': 'supported', 'category': 'root_cause', 'causal_link': 'correlation', 'evidence_ids': ['EV-1']},
        {'claim_type': 'supported', 'category': 'root_cause', 'causal_link': 'direct', 'evidence_ids': ['EV-2']},
    ]
    assert causal_links_from_claims(claims) == [
        {'claim_index': 1, 'category': 'root_cause', 'claim': '', 'evidence_ids': ['EV-2']}
    ]
