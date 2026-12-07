"""Architecture rule: static cache tags are asset content digests.

``?v=`` tokens used to be hand-written date labels, so one forgotten bump left a
root loading an older generation of a shared stylesheet than every other root.
``tools/scripts/maintenance/asset_revisions.py`` derives every token from the
asset (and its ``@import`` closure); this gate fails when the tree drifts from
those digests or references a first-party asset that does not exist.
"""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "tools/scripts/maintenance/asset_revisions.py"


class AssetRevisionTests(unittest.TestCase):
    def test_every_cache_tag_matches_the_asset_digest(self):
        completed = subprocess.run(
            [sys.executable, str(SCRIPT), "--check"],
            cwd=ROOT, capture_output=True, text=True, check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)


if __name__ == "__main__":
    unittest.main()
