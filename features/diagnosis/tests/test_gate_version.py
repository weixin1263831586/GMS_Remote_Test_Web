from foundation.diagnosis_gate import bind_claims, confirmed_source_errors, report_conclusion_gate
from foundation.diagnosis_version import SourceVersionMatch, report_version_context, resolve_source_version


def test_commit_and_label_are_distinct():
    commit = 'a' * 40
    assert (
        resolve_source_version({'commit': commit}, '', {'source_revision': commit}) is SourceVersionMatch.SOURCE_COMMIT
    )
    assert resolve_source_version({'commit': commit}, '', {'source_revision': 'HEAD'}) is SourceVersionMatch.UNKNOWN
    context = report_version_context({'build_id': 'build-1', 'suite_version': '17_r1'}, has_source_candidates=True)
    assert context['status'] == 'candidate'
    assert context['missing']


def test_conflicting_evidence_digest_is_not_bound():
    digest = 'a' * 64
    ledger = [{'evidence_id': 'EV-1', 'refs': ['kernel/mmap.c'], 'sha256': digest}]
    conflict = bind_claims({'evidence': [{'reference': 'EV-1', 'sha256': 'b' * 64}]}, ledger)
    assert conflict[0]['evidence_ids'] == []
    matched = bind_claims({'evidence': [{'reference': 'EV-1', 'sha256': digest}]}, ledger)
    assert matched[0]['evidence_ids'] == ['EV-1']


def test_conflicting_evidence_revision_is_not_bound():
    ledger = [{'evidence_id': 'EV-1', 'refs': ['kernel/mmap.c'], 'evidence_revision': 'rev-a'}]
    conflict = bind_claims(
        {'evidence': [{'reference': 'EV-1', 'evidence_revision': 'rev-b'}]},
        ledger,
    )
    assert conflict[0]['evidence_ids'] == []
    matched = bind_claims(
        {'evidence': [{'reference': 'EV-1', 'evidence_revision': 'rev-a'}]},
        ledger,
    )
    assert matched[0]['evidence_ids'] == ['EV-1']


def test_unproved_claim_identifiers_and_ambiguous_evidence_are_not_bound():
    digest = 'a' * 64
    ledger = [{'evidence_id': 'EV-1', 'refs': ['kernel/mmap.c']}]
    for field, value in (('sha256', digest), ('evidence_revision', 'rev-a')):
        result = {'evidence': [{'reference': 'EV-1', field: value}]}
        assert bind_claims(result, ledger)[0]['evidence_ids'] == []
    ledger[0]['sha256'] = digest
    ledger[0]['evidence_revision'] = 'rev-a'
    assert bind_claims({'evidence': [{'reference': 'EV-1 and EV-999'}]}, ledger)[0]['evidence_ids'] == []
    ledger.append({'evidence_id': 'EV-2', 'sha256': digest, 'evidence_revision': 'rev-a'})
    assert bind_claims({'evidence': [{'reference': 'EV-1 and EV-2', 'sha256': digest}]}, ledger)[0]['evidence_ids'] == ['EV-1', 'EV-2']
    ledger.append({'evidence_id': 'ev-1', 'sha256': 'b' * 64})
    assert bind_claims({'evidence': [{'reference': 'EV-1'}]}, ledger)[0]['evidence_ids'] == []
    assert bind_claims({'evidence': [{'reference': 'kernel/mmap.c'}]}, ledger)[0]['evidence_ids'] == []


def test_confirmed_claim_without_a_causal_link_is_rejected():
    gate = {
        'reproducible_source_evidence_count': 1,
        'evidence_ledger': [{'evidence_id': 'source-1', 'reproducible': True, 'source_operation': 'read'}],
        'claim_bindings': [{'evidence_ids': ['source-1']}],
        'causal_links': [{'claim': 'panel driver missing backport', 'evidence_ids': ['other-1']}],
    }
    assert confirmed_source_errors(gate, {'root_cause_type': 'confirmed'})
    gate['causal_links'] = [{'claim': 'panel driver missing backport', 'evidence_ids': ['source-1']}]
    assert not confirmed_source_errors(gate, {'root_cause_type': 'confirmed'})
    diagnosis = {
        'ai_result': {'root_cause': 'model hypothesis'},
        'claim_bindings': [{'evidence_ids': ['EV-1']}],
        'evidence_ledger': [
            {
                'evidence_id': 'EV-1',
                'sha256': 'c' * 64,
                'integrity': 'verified',
            }
        ],
        'causal_links': [{'claim': 'unrelated step', 'evidence_ids': ['EV-9']}],
    }
    conclusion = report_conclusion_gate(diagnosis)
    assert conclusion['status'] == 'unknown'
    assert 'Confirmed evidence is not tied to a causal link' in conclusion['missing_information']


def test_a_confirmed_conclusion_without_any_causal_claim_is_rejected():
    """No reviewed causal claim means no evidence chain, not a weaker one."""
    gate = {
        'reproducible_source_evidence_count': 1,
        'evidence_ledger': [{'evidence_id': 'source-1', 'reproducible': True, 'source_operation': 'read'}],
        'claim_bindings': [{'evidence_ids': ['source-1']}],
    }
    errors = confirmed_source_errors(gate, {'root_cause_type': 'confirmed'})
    assert any('no reviewed causal claim' in error for error in errors)


def test_every_confirmed_claim_needs_its_own_reproducible_source_read():
    """One reproducible read cannot vouch for a second, unrelated claim."""
    gate = {
        'reproducible_source_evidence_count': 1,
        'evidence_ledger': [
            {'evidence_id': 'source-1', 'reproducible': True, 'source_operation': 'read'},
            {'evidence_id': 'log-1', 'reproducible': False},
        ],
        'claim_bindings': [{'evidence_ids': ['source-1']}, {'evidence_ids': ['log-1']}],
        'causal_links': [
            {'claim': 'pinned source read', 'evidence_ids': ['source-1']},
            {'claim': 'log-only step', 'evidence_ids': ['log-1']},
        ],
    }
    errors = confirmed_source_errors(gate, {'root_cause_type': 'confirmed'})
    assert any('log-only step' in error and 'reproducible source read' in error for error in errors)


def test_a_citation_matching_no_evidence_call_cannot_be_confirmed():
    gate = {
        'reproducible_source_evidence_count': 1,
        'evidence_ledger': [{'evidence_id': 'source-1', 'reproducible': True, 'source_operation': 'read'}],
        'claim_bindings': [{'evidence_ids': ['source-1']}, {'reference': 'kernel/gone.c', 'evidence_ids': []}],
        'causal_links': [{'claim': 'pinned source read', 'evidence_ids': ['source-1']}],
    }
    errors = confirmed_source_errors(gate, {'root_cause_type': 'confirmed'})
    assert any('kernel/gone.c' in error for error in errors)


def test_bound_evidence_without_a_verified_digest_is_not_a_possible_conclusion():
    diagnosis = {
        'ai_result': {'root_cause': 'model hypothesis'},
        'claim_bindings': [{'evidence_ids': ['EV-1']}],
        'evidence_ledger': [{'evidence_id': 'EV-1', 'sha256': 'ab', 'integrity': 'verified'}],
    }
    gate = report_conclusion_gate(diagnosis)
    assert gate['status'] == 'unknown'
    assert 'Bound evidence is missing a verified integrity digest' in gate['missing_information']
    diagnosis['evidence_ledger'][0]['sha256'] = 'c' * 64
    gate = report_conclusion_gate(diagnosis)
    assert gate['status'] == 'unknown'
    assert 'Confirmed evidence is not tied to a causal link' in gate['missing_information']
    diagnosis['causal_links'] = [{'claim': 'model hypothesis', 'evidence_ids': ['EV-1']}]
    assert report_conclusion_gate(diagnosis)['status'] == 'possible'
    diagnosis['source_version_status'] = 'confirmed'
    assert report_conclusion_gate(diagnosis)['status'] == 'confirmed'


def test_claim_binding_and_confirmed_source_gate():
    ledger = [{'evidence_id': 'EV-1', 'refs': ['#100'], 'reproducible': True}]
    assert not bind_claims({'evidence': [{'reference': '#1000'}]}, ledger)[0]['evidence_ids']
    assert confirmed_source_errors({}, {'root_cause_type': 'confirmed'})
    assert report_conclusion_gate({'ai_result': {'root_cause': 'model hypothesis'}})['status'] == 'possible'


def test_claim_binding_uses_citation_and_exact_recorded_path():
    ledger = [{'evidence_id': 'EV-100', 'refs': ['kernel/mmap.c']}, {'evidence_id': 'EV-001', 'refs': ['#100']}]
    evidence = [
        {'reference': '', 'fact': 'kernel/mmap.c'},
        {'reference': 'kernel/mmap.c.bak'},
        {'reference': 'kernel/mmap.c:12'},
        {'reference': 'EV-100'},
        {'reference': 'EV-999 and #100'},
    ]
    assert [item['evidence_ids'] for item in bind_claims({'evidence': evidence}, ledger)] == [
        [],
        [],
        ['EV-100'],
        ['EV-100'],
        [],
    ]


def test_confirmed_requires_an_actual_bound_reference():
    gate = {
        'reproducible_source_evidence_count': 1,
        'evidence_ledger': [{'evidence_id': 'source-1', 'reproducible': True, 'source_operation': 'read'}],
        'claim_bindings': [],
    }
    assert confirmed_source_errors(gate, {'root_cause_type': 'confirmed'})
    gate['claim_bindings'] = [{'evidence_ids': ['source-1']}]
    # A bound reference alone is not a conclusion: the reviewed causal claim
    # still has to tie the symptom to that evidence.
    assert confirmed_source_errors(gate, {'root_cause_type': 'confirmed'})
    gate['causal_links'] = [{'claim': 'panel driver missing backport', 'evidence_ids': ['source-1']}]
    assert not confirmed_source_errors(gate, {'root_cause_type': 'confirmed'})


def test_suite_label_does_not_override_conflicting_commit():
    context = {'suite_version': '17_r1', 'commit': 'a' * 40}
    assert resolve_source_version(context, '17_r1', {}) is SourceVersionMatch.SUITE_LABEL
    assert resolve_source_version(context, '17_r1', {'source_revision': 'b' * 40}) is SourceVersionMatch.CONFLICT
    assert resolve_source_version(context, '17_r1', {'source_revision': 'HEAD'}) is SourceVersionMatch.UNKNOWN
    assert resolve_source_version(context, '17_r1', {'source_revision': 'a' * 40}) is SourceVersionMatch.SOURCE_COMMIT


def test_trusted_build_requires_manifest_artifact_and_source():
    from foundation.diagnosis_version import resolve_trusted_build

    commit = 'a' * 40
    digest = 'b' * 64
    manifest = {'source_commit': commit, 'artifact_sha256': digest, 'build_fingerprint': 'fp'}
    artifact = {'sha256': digest, 'build_fingerprint': 'fp'}
    source = {'commit': commit}
    assert resolve_trusted_build(manifest, artifact, source) is SourceVersionMatch.SOURCE_COMMIT
    assert resolve_trusted_build(manifest, artifact, {'commit': 'HEAD'}) is SourceVersionMatch.UNKNOWN
    assert (
        resolve_trusted_build(manifest, {'sha256': 'c' * 64, 'build_fingerprint': 'fp'}, source)
        is SourceVersionMatch.CONFLICT
    )
    trusted_build = {'manifest': manifest, 'artifact': artifact, 'source': source}
    context = report_version_context(
        {'attempt_id': 'attempt-1'},
        has_source_candidates=True,
        trusted_build=trusted_build,
    )
    assert context['status'] == 'candidate'
    assert context['trusted_build'] == 'unknown'
    assert context['missing']
    context = report_version_context(
        {'attempt_id': 'attempt-1'},
        has_source_candidates=True,
        trusted_build=trusted_build,
        linked_evidence=[{
            'attempt_id': 'attempt-1', 'reference': 'device:1',
            'sha256': 'c' * 64, 'integrity': 'verified',
            'device_version': {'build_fingerprint': 'fp'},
        }],
    )
    assert context['status'] == 'confirmed'
    assert context['missing'] == []
    assert context['trusted_build'] == 'source_commit'


def test_trusted_build_rejects_conflicting_identifier_aliases():
    from foundation.diagnosis_version import resolve_trusted_build

    commit, digest = 'a' * 40, 'b' * 64
    manifest = {'source_commit': commit, 'artifact_sha256': digest, 'build_fingerprint': 'fp'}
    artifact = {'sha256': digest, 'build_fingerprint': 'fp'}
    assert resolve_trusted_build(
        manifest, artifact, {'commit': commit, 'source_commit': 'c' * 40}
    ) is SourceVersionMatch.CONFLICT
    assert resolve_trusted_build(
        manifest, {**artifact, 'artifact_sha256': 'c' * 64}, {'commit': commit}
    ) is SourceVersionMatch.CONFLICT
    assert resolve_trusted_build(
        manifest, artifact, {'commit': commit, 'source_commit': 'HEAD'}
    ) is SourceVersionMatch.UNKNOWN
    assert resolve_trusted_build(
        manifest, {**artifact, 'artifact_sha256': digest.upper()},
        {'commit': commit, 'source_commit': commit.upper()},
    ) is SourceVersionMatch.SOURCE_COMMIT


def test_version_context_uses_only_verified_current_attempt():
    from foundation.diagnosis_version import device_version_from_getprop

    parsed = device_version_from_getprop(
        '[ro.build.fingerprint]: [fp-a]\n[ro.build.id]: [BUILD]\n[private.token]: [secret]\n[ro.build.id]: [OTHER]'
    )
    assert parsed == {'build_fingerprint': 'fp-a'}
    base = {
        'reference': 'cluster:1',
        'sha256': 'a' * 64,
        'attempt_id': 'attempt-1',
        'integrity': 'verified',
        'device_version': parsed,
    }
    evidence = [
        base,
        {**base, 'reference': 'cluster:2', 'attempt_id': 'other'},
        {**base, 'reference': 'cluster:3', 'integrity': 'unverified'},
        {**base, 'reference': 'cluster:4', 'device_version': {'build_fingerprint': 'fp-b'}},
    ]
    result = report_version_context({'attempt_id': 'attempt-1'}, has_source_candidates=True, linked_evidence=evidence)
    assert len(result['verified_device_snapshots']) == 2
    assert result['device_fingerprint_conflict']
    assert result['status'] == 'candidate'
    unbound = report_version_context({}, has_source_candidates=True, linked_evidence=[{**base, 'attempt_id': None}])
    assert unbound['verified_device_snapshots'] == []


def test_trusted_build_cannot_override_observed_fingerprint():
    trusted_build = {
        'manifest': {'source_commit': 'a' * 40, 'artifact_sha256': 'b' * 64, 'build_fingerprint': 'fp-a'},
        'artifact': {'sha256': 'b' * 64, 'build_fingerprint': 'fp-a'},
        'source': {'commit': 'a' * 40},
    }
    evidence = {
        'reference': 'cluster:1',
        'sha256': 'c' * 64,
        'attempt_id': 'attempt-1',
        'integrity': 'verified',
        'device_version': {'build_fingerprint': 'fp-b'},
    }
    for report, linked in (
        ({'build_fingerprint': 'fp-b'}, []),
        ({'attempt_id': 'attempt-1'}, [evidence]),
        ({'attempt_id': 'attempt-1', 'build_fingerprint': 'fp-a'}, [evidence]),
    ):
        context = report_version_context(
            report,
            has_source_candidates=True,
            linked_evidence=linked,
            trusted_build=trusted_build,
        )
        assert context['status'] == 'conflict'
        assert context['trusted_build'] == 'conflict'


def test_trusted_build_verifies_report_build_ids_and_provenance():
    trusted_build = {
        'manifest': {'source_commit': 'a' * 40, 'artifact_sha256': 'b' * 64, 'build_fingerprint': 'fp-a', 'build_id': 'B-1'},
        'artifact': {'sha256': 'b' * 64, 'build_fingerprint': 'fp-a', 'artifact_id': 'A-1'},
        'source': {'commit': 'a' * 40},
    }
    mismatch = report_version_context(
        {'build_id': 'B-2'},
        has_source_candidates=True,
        trusted_build=trusted_build,
    )
    assert mismatch['status'] == 'conflict'
    assert mismatch['trusted_build'] == 'conflict'
    unverified = report_version_context(
        {'build_id': 'B-1'},
        has_source_candidates=True,
        trusted_build={**trusted_build, 'verified': False},
    )
    assert unverified['trusted_build'] == 'unknown'
    assert unverified['status'] != 'confirmed'

def test_each_causal_claim_must_cite_its_own_reproducible_source():
    gate = {
        'reproducible_source_evidence_count': 2,
        'evidence_ledger': [
            {'evidence_id': 'source-1', 'reproducible': True, 'source_operation': 'read'},
            {'evidence_id': 'source-2', 'reproducible': True, 'source_operation': 'read'},
            {'evidence_id': 'log-1', 'reproducible': False},
        ],
        'claim_bindings': [{'evidence_ids': ['source-1']}, {'evidence_ids': ['log-1']}],
        'causal_links': [
            {'claim': 'first cause', 'evidence_ids': ['source-1']},
            {'claim': 'second cause', 'evidence_ids': ['source-2', 'log-1']},
        ],
    }
    result = {'root_cause_type': 'confirmed'}
    errors = confirmed_source_errors(gate, result)
    assert any('second cause' in error and 'no cited reproducible source' in error for error in errors)
    gate['claim_bindings'].append({'evidence_ids': ['source-2']})
    assert not confirmed_source_errors(gate, result)


def test_report_version_projection_cannot_mask_a_persisted_conflict():
    diagnosis = {
        'ai_result': {'root_cause': 'model hypothesis', 'root_cause_type': 'confirmed'},
        'source_version_status': 'confirmed',
        'claim_bindings': [{'evidence_ids': ['EV-1']}],
        'evidence_ledger': [
            {'evidence_id': 'EV-1', 'sha256': 'c' * 64, 'integrity': 'verified'},
        ],
        'causal_links': [{'claim': 'cause', 'evidence_ids': ['EV-1']}],
    }
    assert report_conclusion_gate(diagnosis)['status'] == 'confirmed'
    for context in ({'status': 'conflict'}, {'status': 'confirmed', 'trusted_build': 'conflict'}):
        diagnosis['version_context'] = context
        gate = report_conclusion_gate(diagnosis)
        assert gate['status'] == 'unknown'
        assert 'Conflicting source/build version evidence' in gate['missing_information']

def test_trusted_build_requires_report_binding_and_rejects_conflicting_aliases():
    trusted = {
        'manifest': {'source_commit': 'a' * 40, 'artifact_sha256': 'b' * 64,
                     'build_fingerprint': 'fp', 'build_id': 'build-1'},
        'artifact': {'sha256': 'b' * 64, 'build_fingerprint': 'fp', 'artifact_id': 'artifact-1'},
        'source': {'commit': 'a' * 40},
    }
    def resolve(report, build=trusted, evidence=()):
        return report_version_context(
            report, has_source_candidates=True, trusted_build=build, linked_evidence=evidence,
        )
    assert resolve({'build_fingerprint': 'fp'})['trusted_build'] == 'unknown'
    assert resolve({'build_id': 'build-1'})['status'] == 'confirmed'
    assert resolve({'build_artifact_id': 'artifact-1'})['status'] == 'confirmed'
    assert resolve({'build_id': 'different'})['status'] == 'conflict'
    conflict = {**trusted, 'artifact': {**trusted['artifact'], 'build_id': 'different'}}
    assert resolve({'build_id': 'build-1'}, conflict)['status'] == 'conflict'
    wrong_attempt = {
        'attempt_id': 'other', 'reference': 'device:1', 'sha256': 'c' * 64,
        'integrity': 'verified', 'device_version': {'build_fingerprint': 'fp'},
    }
    assert resolve({'attempt_id': 'actual'}, evidence=[wrong_attempt])['trusted_build'] == 'unknown'
