"""The scope helper must reject a registration that lives in another function.

A gate is only worth its false negatives: this pins the detector itself so a
future refactor cannot make the lifecycle checks vacuously pass.
"""

from __future__ import annotations

from tests.architecture.page_resource_scope import (
    assignment_before,
    blocks_of,
    creation_sites,
    scope_text,
)


MISPLACED = """
function createSocket() {
    const socket = window.gmsCreateSocket('ws://host/a');
    socket.onopen = () => {};
    return socket;
}

function registerElsewhere(socket) {
    GmsResources.socket(socket);
}
"""

CORRECT = """
function connect() {
    const socket = window.gmsCreateSocket('ws://host/a');
    session.scope?.socket(socket);
    return socket;
}
"""


def test_registration_in_another_function_is_outside_the_creating_scope():
    assert not _registered_in_creating_function(MISPLACED)


def test_optional_chaining_still_counts_as_the_same_scope():
    assert _registered_in_creating_function(CORRECT)


def _registered_in_creating_function(source: str) -> bool:
    blocks = blocks_of(source)
    for match in creation_sites(r'\bgmsCreateSocket\s*\(', source):
        scope = scope_text(source, match.start(), blocks)
        assigned = assignment_before(source, match.start(), r'gmsCreateSocket')
        if assigned is None:
            return False
        if f'.socket({assigned.group(1).split(".")[-1]}' in scope:
            return True
    return False
