"""Architecture gate: features/ production code must not invoke raw subprocess.run or asyncio.create_subprocess_* directly."""

from __future__ import annotations

import ast
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
FORBIDDEN_SUBPROCESS_ATTRS = frozenset({
    "run",
    "call",
    "check_call",
    "check_output",
})
FORBIDDEN_ASYNCIO_SUBPROCESS_ATTRS = frozenset({
    "create_subprocess_exec",
    "create_subprocess_shell",
})


def test_features_production_code_forbids_raw_subprocess_run_and_async_exec() -> None:
    """All local command execution in features/ must go through foundation.proc.processes."""
    violations: list[str] = []
    features_root = REPO_ROOT / "features"
    for file_path in sorted(features_root.rglob("*.py")):
        rel = file_path.relative_to(REPO_ROOT)
        if "tests" in rel.parts or file_path.name.startswith("test_"):
            continue
        src = file_path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(file_path))

        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if (
                    isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "subprocess"
                    and node.func.attr in FORBIDDEN_SUBPROCESS_ATTRS
                ):
                    violations.append(
                        f"{rel}:{node.lineno} calls subprocess.{node.func.attr}()"
                    )
                elif (
                    isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "asyncio"
                    and node.func.attr in FORBIDDEN_ASYNCIO_SUBPROCESS_ATTRS
                ):
                    violations.append(
                        f"{rel}:{node.lineno} calls asyncio.{node.func.attr}()"
                    )

    assert not violations, (
        "Production files under features/ must use foundation.proc.processes "
        "(run_local_command / run_local_shell_command / start_managed_process) "
        "instead of raw subprocess or asyncio.create_subprocess_* calls:\n"
        + "\n".join(violations)
    )
