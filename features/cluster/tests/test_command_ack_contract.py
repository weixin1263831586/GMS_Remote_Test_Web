"""Device-command acknowledgement uses the shared contract, not a rank table."""

from pathlib import Path

import pytest

from features.cluster.state_machine import command_ack_applies, require_command_transition


@pytest.mark.parametrize(
    ("current", "incoming", "applies"),
    [
        ("queued", "completed", True),
        ("queued", "failed", True),
        ("queued", "running", True),
        ("queued", "accepted", True),
        ("queued", "cancelled", True),
        ("queued", "delivered", True),
        ("queued", "queued", True),
        ("delivered", "queued", False),
        ("delivered", "completed", True),
        ("delivered", "running", True),
        ("accepted", "delivered", False),
        ("accepted", "running", True),
        ("accepted", "cancelled", True),
        ("running", "accepted", False),
        ("running", "completed", True),
        ("running", "running", True),
        ("running", "queued", False),
        ("completed", "running", False),
        ("completed", "completed", False),
        ("failed", "failed", False),
        ("cancelled", "completed", False),
        ("queued", "unknown", False),
    ],
)
def test_command_ack_follows_the_contract(current, incoming, applies):
    assert command_ack_applies(current, incoming) is applies


def test_named_command_edges_match_the_contract():
    require_command_transition("queued", "cancelled")
    require_command_transition("accepted", "running")
    require_command_transition("delivered", "queued")
    require_command_transition("queued", "delivered")
    require_command_transition("accepted", "failed")
    require_command_transition("running", "failed")
    with pytest.raises(ValueError, match="invalid device command transition"):
        require_command_transition("completed", "running")


def test_ack_handler_does_not_keep_a_parallel_rank_table():
    source = (Path(__file__).resolve().parents[3] / "features/cluster/repository/commands.py").read_text(
        encoding="utf-8",
    )
    assert "progress_rank" not in source
    assert "command_ack_applies" in source
