from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from unittest.mock import Mock


ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / ("runtime" if (ROOT / "runtime").is_dir() else "scripts")
spec = importlib.util.spec_from_file_location("deployment_tools_test", RUNTIME / "mcp_deployment_tools.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def declaration(name: str) -> dict:
    """Typed declarations live once in the capability registry shard."""
    shard = json.loads((RUNTIME / "cli" / "mcp-tool-schemas.json").read_text(encoding="utf-8"))
    return next(record for record in shard if record["name"] == name)


def test_deployment_requests_exact_target_and_no_copied_token():
    run = Mock(return_value=("{}", False))
    module.apk_deploy_tool(run, {"worker_id": "worker", "device": "SERIAL", "apk_file": "/tmp/a.apk"})
    run.assert_called_once_with("gms-rt-apk-deploy", ["worker", "SERIAL", "/tmp/a.apk"], timeout=300)
    schema = declaration("gms_rt_apk_deploy")
    assert schema["handler"] == "apk_deploy_tool"
    assert "approval_token" not in schema["inputSchema"]["properties"]
    assert "approval_url" in schema["description"]


def test_database_handler_uses_typed_columns_and_pagination():
    run = Mock(return_value=("{}", False))
    module.devices_db_query_tool(run, {
        "worker_id": "worker", "device": "SERIAL", "package": "com.example.app", "database": "launcher.db",
        "debug_session_id": "a" * 32, "table": "favorites", "columns": ["cellX", "cellY"], "limit": 20, "offset": 40,
    })
    run.assert_called_once_with("gms-rt-devices-db-query", [
        "worker", "SERIAL", "com.example.app", "launcher.db", "favorites",
        "--debug-session", "a" * 32, "--columns", "cellX,cellY", "--limit", "20", "--offset", "40",
    ], timeout=90)


def test_missing_targets_never_execute_cli():
    run = Mock()
    assert module.apk_deploy_tool(run, {"apk_file": "/tmp/a.apk"})[1]
    assert module.devices_db_query_tool(run, {
        "worker_id": "worker", "device": "SERIAL", "package": "com.example.app", "database": "launcher.db",
    })[1]
    assert module.devices_db_query_tool(run, {
        "worker_id": "worker", "device": "SERIAL", "package": "com.example.app", "database": "launcher.db",
        "debug_session_id": "a" * 32, "columns": "cellX",
    })[1]
    run.assert_not_called()
