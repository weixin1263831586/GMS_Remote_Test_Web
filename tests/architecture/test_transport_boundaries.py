"""Guard production transport construction boundaries."""
import ast
from pathlib import Path


def test_sftp_channels_use_shared_boundary():
    root = Path(__file__).resolve().parents[2]
    violations = []
    for directory in ("features", "foundation", "bootstrap"):
        for path in (root / directory).rglob("*.py"):
            if "tests" in path.parts or path.name.startswith("test_"):
                continue
            if path == root / "foundation/ssh_connection.py":
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if node.func.attr == "open_sftp":
                        violations.append(f"{path.relative_to(root)}:{node.lineno}")
    assert not violations, violations
