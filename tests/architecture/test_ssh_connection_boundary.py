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
            if path == root / "foundation/ssh_connection.py":
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if node.func.attr == "SSHClient":
                        violations.append(f"{path.relative_to(root)}:{node.lineno}")
    assert not violations, "SSH construction outside connection factory: " + ", ".join(violations)
