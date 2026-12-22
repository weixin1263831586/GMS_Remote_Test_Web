from __future__ import annotations

import pytest

from features.cluster.jobs.execution_spec import (
    build_argv_from_spec,
    canonicalize_execution_spec,
)
from foundation.error_model import ApiError


def _spec(**updates):
    spec = {
        "test_type": "cts",
        "suite_path": "/srv/GMS-Suite/android-cts/tools",
        "module": "",
        "test_case": "",
        "retry_dir": "",
        "devices": ["ABC"],
        "local_server": "",
        "copy_remote": False,
        "no_retry": False,
    }
    spec.update(updates)
    return spec


@pytest.mark.parametrize(
    ("updates", "message"),
    [
        ({"test_case": "Case#test"}, "test_case requires module"),
        (
            {"module": "CtsFoo", "retry_dir": "2026.08.10_01.02.03"},
            "retry_dir cannot be combined",
        ),
        ({"copy_remote": True}, "copy_remote requires local_server"),
        ({"devices": []}, "requires at least one device"),
    ],
)
def test_invalid_execution_spec_combinations_are_rejected(updates, message):
    with pytest.raises(ApiError, match=message):
        build_argv_from_spec(_spec(**updates))


def test_execution_spec_test_type_must_match_suite_family():
    with pytest.raises(ApiError, match="incompatible with VTS"):
        canonicalize_execution_spec(
            _spec(),
            suite_path="/srv/GMS-Suite/android-vts/tools",
            suite_type="VTS",
            devices=["worker-1:ABC"],
            worker_id="worker-1",
        )


@pytest.mark.parametrize("raw_type", ["CTS-ON-GSI", "cts-on-gsi", "cts_on_gsi", "GSI"])
def test_cts_on_gsi_alias_normalizes_to_gsi(raw_type):
    canonical = canonicalize_execution_spec(
        _spec(test_type=raw_type),
        suite_path="/srv/GMS-Suite/android-cts/tools",
        suite_type="CTS",
        devices=["worker-1:ABC"],
        worker_id="worker-1",
    )
    assert canonical["test_type"] == "gsi"
    argv = build_argv_from_spec(_spec(test_type=raw_type))
    assert argv[:2] == ["/srv/GMS-Suite/run_GMS_Test_Auto.sh", "gsi"]
