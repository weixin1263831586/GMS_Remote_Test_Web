"""Regression tests for retained policy note ownership and explicit links."""

from features.gms.requirement_lookup import _section_evidence


def test_only_retained_same_scope_link_is_explicit():
    original = "linked note; nearby note; foreign note"
    notes = []
    for value, anchor, scope, owner in (
        ("linked note", "f1", ["active"], "c1"),
        ("nearby note", "", ["active"], "c1"),
        ("foreign note", "f1", ["other"], "c2"),
    ):
        start = original.index(value)
        notes.append({
            "start": start, "end": start + len(value), "anchor": anchor,
            "scope": scope, "clause_key": owner, "table_index": 1,
            "association": "explicit_anchor",
        })
    coverage = {"section_evidence_links": {"s": {
        "tables": [{"table_index": 1, "clause_key": "c1",
                    "scope": ["active"], "local_links": ["f1"]}],
        "notes": notes,
    }}}
    result = _section_evidence(
        coverage, "s", original, [{"clause_key": "c1"}],
        [{"table_index": 1}], True,
    )
    assert [(note["text"], note["association"], note["linked_tables"])
            for note in result["notes"]] == [
        ("linked note", "explicit_anchor", [1]),
        ("nearby note", "adjacent_candidate", []),
    ]
    assert result["applicability_verified"] is False


def test_sole_note_does_not_become_explicit_without_a_link():
    coverage = {"section_evidence_links": {"s": {
        "tables": [{"table_index": 1, "clause_key": "c1",
                    "scope": [], "local_links": []}],
        "notes": [{"start": 0, "end": 4, "anchor": "", "scope": [],
                   "clause_key": "c1", "table_index": 1}],
    }}}
    result = _section_evidence(
        coverage, "s", "note", [{"clause_key": "c1"}],
        [{"table_index": 1}], True,
    )
    assert result["notes"][0]["association"] == "adjacent_candidate"
    assert result["notes"][0]["linked_tables"] == []
