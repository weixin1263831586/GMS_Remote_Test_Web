"""Local Worker runtime configuration: one reader/writer shared with the Worker agent."""

from __future__ import annotations

import json
import stat
from unittest.mock import patch

import pytest

from features.cluster import api
from foundation.web.error_model import ApiError


def test_update_config_reports_the_real_restart_result_and_writes_atomically(tmp_path):
    config_path = tmp_path / "gms-worker" / "config.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text('{"worker_id": "local", "max_jobs": 1}', encoding="utf-8")

    class Restart:
        def __init__(self, ok):
            self.ok, self.code = ok, (0 if ok else 1)
            self.stderr = "" if ok else "unit not found"
            self.output = self.stderr

    with (
        patch.dict("os.environ", {"GMS_WORKER_CONFIG": str(config_path)}),
        patch("foundation.proc.processes.run_local_command", return_value=Restart(True)) as run,
    ):
        result = api._update_local_worker_config({"max_jobs": 2})
    assert result == {"updated": {"max_jobs": 2}, "restarted": True}
    assert run.call_args.args[0] == ["systemctl", "--user", "restart", "gms-worker-agent"]
    stored = json.loads(config_path.read_text(encoding="utf-8"))
    assert stored == {"worker_id": "local", "max_jobs": 2}
    assert stat.S_IMODE(config_path.stat().st_mode) == 0o600

    with (
        patch.dict("os.environ", {"GMS_WORKER_CONFIG": str(config_path)}),
        patch("foundation.proc.processes.run_local_command", return_value=Restart(False)),
    ):
        result = api._update_local_worker_config({"max_jobs": 5})
    # The write succeeded; the restart failure is reported instead of being hidden.
    assert result["updated"] == {"max_jobs": 5}
    assert result["restarted"] is False
    assert result["restart_error"] == "unit not found"


def test_update_config_rejects_invalid_values_without_writing(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text('{"max_jobs": 1}', encoding="utf-8")
    with (
        patch.dict("os.environ", {"GMS_WORKER_CONFIG": str(config_path)}),
        patch("foundation.proc.processes.run_local_command") as run,
        pytest.raises(ApiError) as error,
    ):
        api._update_local_worker_config({"max_jobs": "many"})
    assert error.value.status_code == 400
    run.assert_not_called()
    assert json.loads(config_path.read_text(encoding="utf-8")) == {"max_jobs": 1}
