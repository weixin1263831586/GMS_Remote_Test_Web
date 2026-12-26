"""Architecture guardrails for unified AI / local LLM infrastructure."""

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


class AIBoundaryTests(unittest.TestCase):
    def test_foundation_ai_never_imports_features(self):
        offenders = []
        for path, rel in _iter_prod_py_files("foundation/ai"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            pkg = ".".join(path.relative_to(ROOT).parent.parts)
            bad = sorted(
                name
                for name in module_names(tree, pkg, include_dynamic=True)
                if name == "features" or name.startswith("features.")
            )
            if bad:
                offenders.append((rel, bad))
        self.assertEqual(offenders, [])

    def test_no_direct_llm_http_endpoints_outside_foundation_ai(self):
        allowed = {
            "foundation/ai/schema.py",
            "foundation/ai/transport.py",
        }
        markers = ("/v1/chat/completions", "/chat/completions", "/v1/messages")
        offenders = []
        for path, rel in _iter_prod_py_files("foundation", "features", "worker", "bootstrap"):
            if rel in allowed:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            docstring_nodes: set[int] = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    if (
                        node.body
                        and isinstance(node.body[0], ast.Expr)
                        and isinstance(node.body[0].value, ast.Constant)
                        and isinstance(node.body[0].value.value, str)
                    ):
                        docstring_nodes.add(id(node.body[0].value))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    if id(node) in docstring_nodes:
                        continue
                    if any(marker in node.value for marker in markers):
                        offenders.append((rel, node.lineno, node.value[:80]))
        self.assertEqual(offenders, [])

    def test_no_duplicated_provider_catalog_helpers_in_features(self):
        offenders = []
        for path, rel in _iter_prod_py_files("features"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef) and node.name == "_provider_catalog":
                    offenders.append((rel, node.lineno))
        self.assertEqual(offenders, [])

    def test_no_hardcoded_local_model_override_or_litellm_regex_in_features(self):
        forbidden = ("GLM-5.1 Local", "LiteLLM Retried", "No fallback model group")
        offenders = []
        for path, rel in _iter_prod_py_files("features"):
            text = path.read_text(encoding="utf-8")
            for token in forbidden:
                if token in text:
                    offenders.append((rel, token))
        self.assertEqual(offenders, [])

    def test_features_never_import_kkagent_model_gateway_helpers(self):
        forbidden_names = {
            "UniversalAIAnalyzer",
            "model_catalog_fingerprint",
            "list_model_options",
            "post_chat",
            "output_budget",
            "build_chat_request",
        }
        offenders = []
        for path, rel in _iter_prod_py_files("features", "bootstrap", "worker"):
            if rel.startswith("features/kkagent/"):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("features.kkagent"):
                    imported = [alias.name for alias in node.names if alias.name in forbidden_names]
                    if imported:
                        offenders.append((rel, node.lineno, node.module, imported))
        self.assertEqual(offenders, [])

    def test_features_use_foundation_ai_instead_of_legacy_ai_runtime(self):
        offenders = []
        for path, rel in _iter_prod_py_files("features", "foundation", "bootstrap", "worker"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            pkg = ".".join(path.relative_to(ROOT).parent.parts)
            bad = sorted(
                name
                for name in module_names(tree, pkg, include_dynamic=True)
                if name == "foundation.ai_runtime" or name.startswith("foundation.ai_runtime.")
            )
            if bad:
                offenders.append((rel, bad))
        self.assertEqual(offenders, [])

    def test_legacy_ai_runtime_shim_is_retired(self):
        self.assertFalse(
            (ROOT / "foundation/ai_runtime.py").exists(),
            "Retired foundation/ai_runtime.py shim should remain absent",
        )

    def test_features_never_read_raw_ai_models_config_dict(self):
        offenders = []
        for path, rel in _iter_prod_py_files("features"):
            if rel.startswith("features/kkagent/"):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Subscript):
                    sl = node.slice
                    if isinstance(sl, ast.Constant) and sl.value == "ai_models":
                        offenders.append((rel, node.lineno, "subscript['ai_models']"))
                elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get":
                    if node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == "ai_models":
                        offenders.append((rel, node.lineno, ".get('ai_models')"))
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
