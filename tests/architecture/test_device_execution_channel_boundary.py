"""Architecture gate: device & firmware execution channel routing must use foundation.devices.execution_channel."""

from __future__ import annotations

import ast
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
CHANNEL_CONTROLLED_FILES = (
    "features/devices/manager.py",
    "features/firmware/local_flash.py",
)


def test_device_and_firmware_channel_routing_uses_canonical_primitive() -> None:
    """Forbid raw is_local_host() branching in channel-controlled device/firmware modules."""
    for rel_path in CHANNEL_CONTROLLED_FILES:
        file_path = REPO_ROOT / rel_path
        src = file_path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(file_path))

        imports_canonical = False
        raw_is_local_host_calls: list[int] = []

        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "foundation.devices.execution_channel":
                imports_canonical = True
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id == "is_local_host":
                    raw_is_local_host_calls.append(node.lineno)
                elif isinstance(node.func, ast.Attribute) and node.func.attr == "is_local_host":
                    raw_is_local_host_calls.append(node.lineno)

        assert imports_canonical, (
            f"{rel_path} must import from foundation.devices.execution_channel"
        )
        assert not raw_is_local_host_calls, (
            f"{rel_path} must not call is_local_host() directly at lines {raw_is_local_host_calls}; "
            "use foundation.devices.execution_channel.is_local_execution_channel / "
            "resolve_device_execution_channel instead."
        )
