"""Every production Paramiko client is opened by the shared factory."""
import ast
from pathlib import Path


def test_single_paramiko_connection_factory():
    root = Path(__file__).resolve().parents[2]
    violations = []
    for directory in ("features", "foundation", "bootstrap", "worker", "workflows"):
        for path in (root / directory).rglob("*.py"):
            if "tests" in path.parts or path.name.startswith("test_"):
                continue
            if path == root / "foundation/ssh_runtime/connection.py":
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if node.func.attr == "SSHClient":
                        violations.append(f"{path.relative_to(root)}:{node.lineno}")
    assert not violations, "SSH construction outside connection factory: " + ", ".join(violations)


def test_async_ssh_checkout_uses_cancellation_safe_acquisition():
    root = Path(__file__).resolve().parents[2]
    violations = []
    for directory in ("features", "bootstrap", "worker"):
        for path in (root / directory).rglob("*.py"):
            if "tests" in path.parts or path.name.startswith("test_"):
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if not isinstance(node, ast.Call) or not node.args:
                    continue
                dispatch = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
                acquire = getattr(node.args[0], "attr", None)
                if dispatch in {"to_thread", "run_in_threadpool"} and acquire == "get_connection":
                    violations.append(f"{path.relative_to(root)}:{node.lineno}")
    assert not violations, "Use acquire_ssh_async for async SSH checkout: " + ", ".join(violations)
