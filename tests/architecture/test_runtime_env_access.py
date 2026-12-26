"""Architecture rule: runtime settings and secrets are read through one accessor.

Inline ``os.getenv("GMS_...")`` in a feature made a secret's read site
unfindable (three modules could read the same key with three defaults) and made
fail-closed behavior depend on every caller remembering it. Secrets and the
``GMS_*`` runtime flags now live behind ``foundation.config.runtime_env``.

Structure overrides for configuration-declared keys belong to
``foundation.config.ConfigManager`` and paths to ``foundation.config.paths``;
this gate covers the secret-like and runtime-flag reads that were ad hoc.
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
# The controller process shares one accessor. The agent package does not import
# foundation, so its secret reads stay on the same detector without a second copy
# of the accessor.
CONTROLLER_DIRS = ("features", "worker", "bootstrap", "foundation", "scripts")
AGENT_DIRS = ("agent", "plugins")

# Secret- or token-bearing keys: never read inline.
SECRET_NAMES = (
    "GMS_METRICS_TOKEN", "GMS_BOOTSTRAP_TOKEN", "GMS_ASSISTANT_API_KEY",
    "ANTHROPIC_AUTH_TOKEN", "GMS_WORKER_TOKENS_FILE", "GMS_PDF_PYTHON",
    "GMS_ASSISTANT_URL", "GMS_ASSISTANT_ALLOW_CLEARTEXT_KEY", "GMS_ASSISTANT_DEV_PROXY",
)
def _module_string_constants(tree):
    constants = {}
    for node in tree.body:
        targets = []
        value = None
        if isinstance(node, ast.Assign):
            targets = [target for target in node.targets if isinstance(target, ast.Name)]
            value = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets = [node.target]
            value = node.value
        if targets and isinstance(value, ast.Constant) and isinstance(value.value, str):
            for target in targets:
                constants[target.id] = value.value
    return constants


def _resolved_key(node, constants):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    return None


def _direct_reads(source, names=SECRET_NAMES):
    tree = ast.parse(source)
    aliases = {"os": "os"}
    constants = _module_string_constants(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                if item.name == "os":
                    aliases[item.asname or item.name] = "os"
        elif isinstance(node, ast.ImportFrom) and node.module == "os":
            for item in node.names:
                if item.name in {"getenv", "environ"}:
                    aliases[item.asname or item.name] = "os." + item.name

    def name(node):
        if isinstance(node, ast.Name):
            return aliases.get(node.id, node.id)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "__import__":
            if node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == "os":
                return "os"
            return ""
        if isinstance(node, ast.Attribute):
            return name(node.value) + "." + node.attr
        return ""

    for node in ast.walk(tree):
        key = None
        if isinstance(node, ast.Call) and node.args and name(node.func) in {"os.getenv", "os.environ.get"}:
            key = node.args[0]
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load) and name(node.value) == "os.environ":
            key = node.slice
        resolved = _resolved_key(key, constants) if key is not None else None
        if resolved is None:
            continue
        if names is None:
            if resolved.startswith("GMS_"):
                yield node.lineno, resolved
        elif resolved in names:
            yield node.lineno, resolved


class RuntimeEnvAccessTests(unittest.TestCase):
    def _offenders(self, scan_dirs, names):
        offenders = []
        for scan_dir in scan_dirs:
            base = ROOT / scan_dir
            if not base.exists():
                continue
            for path in sorted(base.rglob("*.py")):
                parts = path.relative_to(ROOT).parts
                if ("tests" in parts or path.name.startswith("test_")
                        or path.relative_to(ROOT).as_posix() == "foundation/config/runtime_env.py"):
                    continue
                for number, key in _direct_reads(path.read_text(encoding="utf-8"), names):
                    offenders.append(f"{path.relative_to(ROOT)}:{number}: {key}")
        return offenders

    def test_controller_gms_reads_go_through_the_accessor(self):
        offenders = self._offenders(CONTROLLER_DIRS, None)
        self.assertEqual(
            offenders, [],
            "read GMS_* through foundation.config.runtime_env "
            "(env_get / env_require / env_flag / env_int / env_secret):\n"
            + "\n".join(offenders),
        )

    def test_agent_secret_reads_go_through_the_accessor(self):
        offenders = self._offenders(AGENT_DIRS, SECRET_NAMES)
        self.assertEqual(
            offenders, [],
            "read runtime secrets through the package accessor:\n" + "\n".join(offenders),
        )

    def test_ast_rule_detects_aliases_and_environment_subscripts(self):
        for source in (
            "import os as runtime; runtime.getenv('GMS_PDF_PYTHON')",
            "from os import getenv as read; read('GMS_PDF_PYTHON')",
            "from os import environ as env; env.get('GMS_PDF_PYTHON')",
            "import os; os.environ['GMS_PDF_PYTHON']",
            "KEY = 'GMS_PDF_PYTHON'\nimport os\nos.getenv(KEY)",
            "import os\n__import__('os').environ.get('GMS_PDF_PYTHON')",
        ):
            hits = list(_direct_reads(source))
            self.assertEqual([item[1] for item in hits], ["GMS_PDF_PYTHON"])
        self.assertEqual(list(_direct_reads("os.environ['GMS_PDF_PYTHON'] = 'python'")), [])

    def test_env_get_preserves_blank_and_missing_values(self):
        from foundation.config.runtime_env import env_get, env_require

        environ = {"GMS_SET": " value ", "GMS_BLANK": ""}
        self.assertEqual(env_get("GMS_SET", "default", environ=environ), " value ")
        self.assertEqual(env_get("GMS_BLANK", "default", environ=environ), "")
        self.assertEqual(env_get("GMS_MISSING", "default", environ=environ), "default")
        self.assertIsNone(env_get("GMS_MISSING", environ=environ))
        self.assertEqual(env_require("GMS_SET", environ=environ), " value ")
        with self.assertRaises(KeyError):
            env_require("GMS_MISSING", environ=environ)

    def test_the_accessor_never_logs_or_echoes_a_value(self):
        source = (ROOT / "foundation/config/runtime_env.py").read_text(encoding="utf-8")
        for forbidden in ("logger.", "print(", "logging."):
            self.assertNotIn(forbidden, source, "runtime_env must not emit values")


if __name__ == "__main__":
    unittest.main()
