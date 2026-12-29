"""Architecture gate: ratchet-freeze GlobalState attributes in features/system/state.py.

Prevents new process-global in-memory dicts, locks, or task registries from
accumulating inside ``GlobalState``. Removing legacy attributes is always
allowed; adding any new attribute fails this gate.
"""

from __future__ import annotations

import ast
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
STATE_FILE = REPO_ROOT / "features/system/state.py"

# Ratchet ceiling: only shrink this set as legacy fields migrate to durable stores.
ALLOWED_GLOBAL_STATE_ATTRS = frozenset({
    "test_logs",
    "device_cache",
    "websocket_registry",
    "websocket_connections",
    "websocket_connections_lock",
    "firmware_upload_progress",
    "firmware_upload_progress_lock",
    "usbip_states",
    "usbip_devices_source",
    "terminal_ssh_sessions",
    "terminal_lock",
    "user_states",
    "user_states_lock",
    "usbip_states_lock",
    "usbip_devices_source_lock",
    "test_logs_lock",
    "last_saved_log_file",
    "apk_analysis_tasks",
    "apk_analysis_tasks_lock",
    "background_tasks",
})


def test_global_state_attributes_frozen() -> None:
    """Reject any newly added instance attribute in GlobalState.__init__."""
    tree = ast.parse(STATE_FILE.read_text(encoding="utf-8"), filename=str(STATE_FILE))
    assigned: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef) or node.name != "GlobalState":
            continue
        for item in node.body:
            if not isinstance(item, ast.FunctionDef) or item.name != "__init__":
                continue
            for stmt in ast.walk(item):
                if isinstance(stmt, ast.Assign):
                    for target in stmt.targets:
                        if (
                            isinstance(target, ast.Attribute)
                            and isinstance(target.value, ast.Name)
                            and target.value.id == "self"
                        ):
                            assigned.add(target.attr)
    unexpected = sorted(assigned - ALLOWED_GLOBAL_STATE_ATTRS)
    assert not unexpected, (
        "GlobalState is ratchet-frozen. Persist new runtime state in foundation/storage "
        "or foundation/task_runtime instead of adding fields to GlobalState: "
        + ", ".join(unexpected)
    )
