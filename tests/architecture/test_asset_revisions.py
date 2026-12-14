"""Architecture rule: first-party source declares asset paths, never cache tokens."""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "tools/scripts/maintenance/asset_revisions.py"


class AssetRevisionTests(unittest.TestCase):
    def test_source_does_not_pin_browser_asset_cache_tokens(self):
        completed = subprocess.run(
            [sys.executable, str(SCRIPT), "--check"],
            cwd=ROOT, capture_output=True, text=True, check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)


if __name__ == "__main__":
    unittest.main()
