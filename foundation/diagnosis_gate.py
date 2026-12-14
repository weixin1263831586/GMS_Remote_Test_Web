"""Common deterministic evidence binding and conclusion policy."""

from __future__ import annotations

import re
from typing import Any


_EVIDENCE_ID = re.compile(r'\bEV-\d+\b', re.IGNORECASE)


def _unique_ledger_entries(ledger: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Exclude ambiguous IDs instead of letting a later record replace evidence.

    Only IDs a producer actually recorded are bindable. Anything a record claims
    about *other* evidence (an alias, a "merged into" marker) is ignored here:
    accepting it would let a caller bind its claim to someone else's evidence,
    and a claim must never vouch for evidence through a field it wrote itself.
    """
    entries: dict[str, dict[str, Any]] = {}
    seen: set[str] = set()
    duplicates: set[str] = set()
    for entry in ledger:
        if not isinstance(entry, dict):
            continue
        identifier = str(entry.get('evidence_id') or '')
        if not identifier:
            continue
        key = identifier.upper()
        if key in seen:
            duplicates.add(key)
        else:
            seen.add(key)
            entries[key] = entry
    return {
        str(entry['evidence_id']): entry
        for key, entry in entries.items() if key not in duplicates
    }


def bind_claims(result: dict[str, Any], ledger: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Resolve explicit evidence IDs and bounded citations against the ledger."""
    unique = _unique_ledger_entries(ledger)
    bindings: list[dict[str, Any]] = []
    for item in result.get('evidence') or []:
        if not isinstance(item, dict):
            continue
        reference = str(item.get('reference') or '')
        citation = reference.lower()
        explicit_ids = {value.upper() for value in _EVIDENCE_ID.findall(reference)}
        bound: list[str] = []
        cited_digest = str(item.get('sha256') or '').strip().lower()
        cited_revision = str(item.get('evidence_revision') or '').strip()
        for evidence_id, entry in unique.items():
            recorded_digest = str(entry.get('sha256') or '').strip().lower()
            if cited_digest and (
                not re.fullmatch(r'[0-9a-f]{64}', cited_digest)
                or cited_digest != recorded_digest
            ):
                continue
            recorded_revision = str(entry.get('evidence_revision') or '').strip()
            if cited_revision and cited_revision != recorded_revision:
                continue
            if explicit_ids:
                if evidence_id.upper() in explicit_ids:
                    bound.append(evidence_id)
                continue
            tokens = [str(ref).lower() for ref in entry.get('refs') or [] if str(ref)]
            matched = False
            for token in tokens:
                if not token:
                    continue
                if token.isdigit() or token.lstrip('#').isdigit():
                    # 数字引用按数字边界匹配：#1000 不得被子串匹配误绑到
                    # #100 的证据（伪造/笔误引用不应算「已证实」）；不带
                    # # 的裸数字引用也按同样边界匹配，防止反向漏绑。
                    digits = token.lstrip('#')
                    if re.search(rf'(?<!\d){digits}(?!\d)', citation):
                        matched = True
                        break
                elif re.search(rf'(?<![\w./-]){re.escape(token)}(?![\w./-])', citation):
                    matched = True
                    break
            if matched:
                bound.append(evidence_id)
        # A citation naming several IDs is one claim. It cannot become
        # valid merely because one of the named evidence records exists.
        if explicit_ids and {value.upper() for value in bound} != explicit_ids:
            bound = []
        bindings.append(
            {
                'reference': reference[:120],
                'evidence_ids': bound,
            }
        )
    return bindings


def causal_links_from_claims(claims: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Build the causal evidence record from reviewed claims.

    A claim may only assert cause or responsibility when the review found a
    direct causal link; its cited evidence is then what ties the conclusion to
    observed evidence. A result without such a claim has no causal chain, which
    is different from having one that is merely not referenced.
    """
    links: list[dict[str, Any]] = []
    for index, claim in enumerate(claims or []):
        if not isinstance(claim, dict):
            continue
        if claim.get('claim_type') != 'supported':
            continue
        if claim.get('category') not in {'root_cause', 'responsibility'}:
            continue
        if 'causal_link' in claim and claim.get('causal_link') not in {'direct', '', None}:
            continue
        evidence_ids = [str(value) for value in claim.get('evidence_ids') or [] if str(value)]
        if not evidence_ids:
            continue
        links.append(
            {
                'claim_index': index,
                'category': str(claim.get('category')),
                'claim': str(claim.get('text') or '')[:200],
                'evidence_ids': evidence_ids,
            }
        )
    return links


def _ledger_by_id(gate: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return _unique_ledger_entries(gate.get('evidence_ledger') or [])


def _is_reproducible_source_read(entry: dict[str, Any] | None) -> bool:
    return bool(entry and entry.get('reproducible') is True and entry.get('source_operation') == 'read')


def confirmed_source_errors(gate: dict[str, Any], result: dict[str, Any] | None) -> list[str]:
    """Per-claim requirements for a confirmed conclusion.

    A confirmation must carry its own evidence chain: the reported symptom and
    raw log, the exact version, the concrete source read, and the causal step
    that connects them. Checking only that *some* reproducible evidence exists
    somewhere in the trace lets an unrelated read vouch for an unrelated claim.
    """
    errors: list[str] = []
    if not isinstance(result, dict) or result.get('root_cause_type') != 'confirmed':
        return errors

    ledger = _ledger_by_id(gate)
    reproducible_ids = {evidence_id for evidence_id, entry in ledger.items() if _is_reproducible_source_read(entry)}
    if not gate.get('reproducible_source_evidence_count'):
        errors.append(
            'root_cause_type=confirmed requires at least one reproducible '
            'source-level evidence call (local-git provider, '
            'reproducible=true); dynamic code-search index evidence '
            '(reproducible=false) cannot alone confirm a root cause — '
            "downgrade to 'likely' or obtain pinned-commit evidence"
        )
        return errors

    bindings = [item for item in gate.get('claim_bindings') or [] if isinstance(item, dict)]
    unbound = [str(binding.get('reference') or '')[:80] for binding in bindings if not binding.get('evidence_ids')]
    if unbound:
        errors.append(
            'root_cause_type=confirmed cites evidence that matches no successful '
            'evidence call: '
            + ', '.join(unbound)
            + ' — cite the evidence ID or the artifact/source path actually read, '
            "or downgrade to 'likely'"
        )
    bound_ids = {str(evidence_id) for binding in bindings for evidence_id in binding.get('evidence_ids') or []}
    if not bound_ids & reproducible_ids:
        errors.append(
            'root_cause_type=confirmed claims evidence but none of the '
            'cited evidence references the reproducible source call; '
            'cite the evidence ID or source path of the reproducible read '
            "in evidence[].reference, or downgrade to 'likely'"
        )

    links = [item for item in gate.get('causal_links') or [] if isinstance(item, dict)]
    if not links:
        errors.append(
            'root_cause_type=confirmed has no reviewed causal claim tying the '
            'symptom to the cause; state the causal step as a claim reviewed '
            "with causal_link=direct, or downgrade to 'likely'"
        )
        return errors

    for link in links:
        claim = str(link.get('claim') or '').strip() or '(unnamed claim)'
        evidence_ids = [str(value) for value in link.get('evidence_ids') or [] if str(value)]
        unknown = [value for value in evidence_ids if value not in ledger]
        if unknown:
            errors.append(f'confirmed claim {claim!r} cites evidence outside the ledger: ' + ', '.join(unknown))
            continue
        if not set(evidence_ids) & reproducible_ids:
            errors.append(
                f'confirmed claim {claim!r} has no reproducible source read among '
                'its own evidence; confirm with pinned source evidence or '
                "downgrade that claim to 'likely'"
            )
        if not set(evidence_ids) & bound_ids:
            errors.append(
                f'confirmed claim {claim!r} is not tied to the reported evidence; '
                'cite its evidence id in evidence[].reference so the conclusion '
                'and the report agree'
            )
        elif not set(evidence_ids) & bound_ids & reproducible_ids:
            errors.append(
                f'confirmed claim {claim!r} has no cited reproducible source read '
                'among its own evidence; bind that source read in evidence[].reference'
            )
    return errors


def _has_verified_digest(entry: dict[str, Any] | None) -> bool:
    digest = str((entry or {}).get('sha256') or '')
    return bool(entry is not None and entry.get('integrity') == 'verified' and re.fullmatch(r'[0-9a-fA-F]{64}', digest))


def report_conclusion_gate(diagnosis: dict) -> dict:
    """Model output alone never independently verifies causality."""
    ai = diagnosis.get('ai_result') or {}
    root_cause = ai.get('root_cause') or ''
    missing = [ai['ai_error']] if ai.get('ai_error') else []
    version_context = diagnosis.get('version_context') if isinstance(diagnosis.get('version_context'), dict) else {}
    version_status = str(diagnosis.get('source_version_status') or version_context.get('status') or '').strip()
    # A convenience projection cannot override a conflict in persisted version
    # evidence. Both fields may be present during recovery or replay.
    if 'conflict' in (
        str(diagnosis.get('source_version_status') or '').strip(),
        str(version_context.get('status') or '').strip(),
        str(version_context.get('trusted_build') or '').strip(),
    ):
        version_status = 'conflict'
    claimed_confirmed = (
        str(diagnosis.get('root_cause_type') or ai.get('root_cause_type') or '').strip() == 'confirmed'
        or ai.get('root_cause_verified') is True
    )
    if version_status == 'conflict':
        missing.append('Conflicting source/build version evidence')
    elif version_status in {'candidate', 'unresolved'} or (claimed_confirmed and version_status != 'confirmed'):
        missing.append('Exact source revision not verified')
    if any(
        status in {'partial', 'failed', 'empty_or_unavailable'}
        for status in (diagnosis.get('evidence_collection') or {}).values()
    ):
        missing.append('Evidence collection is incomplete or unavailable')
    if not root_cause and not missing:
        missing.append('no root cause available from AI or rule fallback')

    ledger = _ledger_by_id(diagnosis)
    bindings = [item for item in diagnosis.get('claim_bindings') or [] if isinstance(item, dict)]
    bound_ids: set[str] = set()
    digest_missing = False
    for binding in bindings:
        ev_ids = [str(evidence_id) for evidence_id in binding.get('evidence_ids') or [] if str(evidence_id)]
        if claimed_confirmed and not ev_ids:
            digest_missing = True
        for evidence_id in ev_ids:
            bound_ids.add(evidence_id)
            if not _has_verified_digest(ledger.get(evidence_id)):
                digest_missing = True
    if digest_missing:
        missing.append('Bound evidence is missing a verified integrity digest')

    linked = [item for item in diagnosis.get('causal_links') or [] if isinstance(item, dict)]
    if (bindings or claimed_confirmed) and not linked:
        # A cited conclusion owes the causal step that connects symptom to
        # cause; bound evidence alone is not a verified chain.
        missing.append('Confirmed evidence is not tied to a causal link')
    elif linked:
        linked_ids = {
            evidence_id
            for item in linked
            for evidence_id in (item.get('evidence_ids') or [])
            if str(evidence_id)
        }
        unlinked = sorted(bound_ids - linked_ids)
        if unlinked:
            # Reverse coverage: every bound piece of evidence must appear in the
            # causal chain. A partial chain must not ride on unrelated bindings.
            missing.append('Confirmed evidence is not tied to a causal link')
        for item in linked:
            evidence_ids = [str(value) for value in item.get('evidence_ids') or [] if str(value)]
            if not evidence_ids or any(
                evidence_id not in bound_ids or not _has_verified_digest(ledger.get(evidence_id))
                for evidence_id in evidence_ids
            ):
                # Every causal claim must tie strictly to bound, digest-verified
                # evidence; one overlapping ID cannot vouch for unverified IDs.
                missing.append('Confirmed evidence is not tied to a causal link')
                break

    blocking = {
        'Bound evidence is missing a verified integrity digest',
        'Confirmed evidence is not tied to a causal link',
        'Conflicting source/build version evidence',
    }
    if any(item in blocking for item in missing) or not root_cause:
        status = 'unknown'
    elif not missing and version_status == 'confirmed' and bindings and bound_ids and linked:
        status = 'confirmed'
    else:
        status = 'possible'
    return {'status': status, 'missing_information': missing}
