"""Architecture guardrails for unified email transport, config, and channel boundaries."""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

from tests.architecture._import_refs import module_names


ROOT = Path(__file__).resolve().parents[2]


def _iter_prod_py_files(*roots: str):
    for base in roots:
        base_path = ROOT / base
        if not base_path.exists():
            continue
        for path in base_path.rglob("*.py"):
            rel = path.relative_to(ROOT)
            if "tests" in rel.parts or "__pycache__" in rel.parts:
                continue
            yield path, str(rel)


class EmailBoundaryTests(unittest.TestCase):
    def test_only_email_transport_imports_smtplib(self):
        allowed = {"features/email/transport.py"}
        offenders = []
        for path, rel in _iter_prod_py_files("features", "foundation", "bootstrap", "worker"):
            if rel in allowed:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            pkg = ".".join(path.relative_to(ROOT).parent.parts)
            bad = sorted(
                name
                for name in module_names(tree, pkg, include_dynamic=True)
                if name == "smtplib" or name.startswith("smtplib.")
            )
            if bad:
                offenders.append((rel, bad))
        self.assertEqual(offenders, [])

    def test_only_email_feature_writes_global_smtp_runtime_key(self):
        offenders = []
        for path, rel in _iter_prod_py_files("features", "foundation", "bootstrap", "worker"):
            if rel.startswith("features/email/"):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "update_runtime_config"
                    and node.args
                    and isinstance(node.args[0], ast.Dict)
                ):
                    keys = [
                        k.value
                        for k in node.args[0].keys
                        if isinstance(k, ast.Constant) and isinstance(k.value, str)
                    ]
                    if "smtp" in keys:
                        offenders.append((rel, node.lineno))
        self.assertEqual(offenders, [])

    def test_redmine_api_does_not_encrypt_smtp_password_inline(self):
        path = ROOT / "features/redmine/api.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imported_encrypt = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            and node.module == "foundation.security.secrets"
            and any(alias.name == "encrypt_secret" for alias in node.names)
        ]
        self.assertEqual(imported_encrypt, [])

    def test_email_channels_single_source_of_truth(self):
        from features.email import api as email_api
        from features.email.service import EMAIL_CHANNELS

        self.assertIs(email_api._EMAIL_CHANNELS, EMAIL_CHANNELS)


if __name__ == "__main__":
    unittest.main()
