"""Architecture gate: staging reconciliation, startup recovery, supervisor, and agent turn contract."""

from __future__ import annotations

import ast
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]


def test_lifecycle_uses_unified_staging_and_supervisor_registries() -> None:
    """Verify bootstrap/lifecycle.py drives staging cleanup and periodic loops via unified registries."""
    source = (REPO_ROOT / "bootstrap/lifecycle.py").read_text(encoding="utf-8")
    assert "from foundation.transfer.staging_registry import staging_namespace_registry" in source
    assert "staging_namespace_registry.reconcile_all(phase=\"startup\")" in source
    assert "staging_namespace_registry.reconcile_all(phase=\"periodic\")" in source
    assert "startup_reconciler_registry.run_all()" in source
    assert "BackgroundSupervisor()" in source
    assert "bg_supervisor.shutdown()" in source


def test_native_runtime_has_no_reverse_import_from_kkagent_bridge() -> None:
    """Verify features/assistant/native_runtime.py uses foundation.agent_runtime.turn_contract."""
    target = REPO_ROOT / "features/assistant/native_runtime.py"
    source = target.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(target))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert "kkagent_bridge" not in node.module, (
                f"native_runtime.py must not reverse-import from {node.module}; "
                "use foundation.agent_runtime.turn_contract instead."
            )
    assert "from foundation.agent_runtime.turn_contract import AgentTurnResult" in source
