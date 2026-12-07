"""Architecture rule: runtime settings and secrets are read through one accessor.

Inline ``os.getenv("GMS_...")`` in a feature made a secret's read site
unfindable (three modules could read the same key with three defaults) and made
fail-closed behavior depend on every caller remembering it. Secrets and the
``GMS_*`` runtime flags now live behind ``foundation.runtime_env``.

Structure overrides for configuration-declared keys belong to
``foundation.config.ConfigManager`` and paths to ``foundation.config_paths``;
this gate covers the secret-like and runtime-flag reads that were ad hoc.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SCAN_DIRS = ("features", "worker")

# Secret- or token-bearing keys: never read inline.
SECRET_NAMES = (
    "GMS_METRICS_TOKEN", "GMS_BOOTSTRAP_TOKEN", "GMS_ASSISTANT_API_KEY",
    "ANTHROPIC_AUTH_TOKEN", "GMS_WORKER_TOKENS_FILE", "GMS_PDF_PYTHON",
    "GMS_ASSISTANT_URL", "GMS_ASSISTANT_ALLOW_CLEARTEXT_KEY", "GMS_ASSISTANT_DEV_PROXY",
)
_ACCESS = re.compile(r"os\.getenv\(\s*[\"'](" + "|".join(map(re.escape, SECRET_NAMES)) + r")")


class RuntimeEnvAccessTests(unittest.TestCase):
    def test_secret_and_runtime_flag_reads_go_through_the_accessor(self):
        offenders = []
        for scan_dir in SCAN_DIRS:
            for path in sorted((ROOT / scan_dir).rglob("*.py")):
                parts = path.relative_to(ROOT).parts
                if "tests" in parts or path.name.startswith("test_"):
                    continue
                for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                    code = line.split("#", 1)[0]
                    match = _ACCESS.search(code)
                    if match:
                        offenders.append(
                            f"{path.relative_to(ROOT)}:{number}: {match.group(1)}"
                        )
        self.assertEqual(
            offenders, [],
            "read runtime settings/secrets through foundation.runtime_env "
            "(env_secret / env_flag / the named accessors):\n" + "\n".join(offenders),
        )

    def test_the_accessor_never_logs_or_echoes_a_value(self):
        source = (ROOT / "foundation/runtime_env.py").read_text(encoding="utf-8")
        for forbidden in ("logger.", "print(", "logging."):
            self.assertNotIn(forbidden, source, "runtime_env must not emit values")


if __name__ == "__main__":
    unittest.main()
