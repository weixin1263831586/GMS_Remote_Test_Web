from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from foundation.process_sync import controller_process_lock


class ControllerLockTests(unittest.TestCase):
    def test_root_locks_are_independent_reentrant_and_block_other_processes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first, second = root / "first", root / "second"
            with controller_process_lock(first), controller_process_lock(first), controller_process_lock(second):
                for locked in (first, second):
                    completed = subprocess.run(
                        [
                            sys.executable,
                            "-c",
                            """
from pathlib import Path
from foundation.process_sync import controller_process_lock
import sys
try:
    with controller_process_lock(Path(sys.argv[1])):
        raise SystemExit(1)
except RuntimeError:
    raise SystemExit(0)
""",
                            str(locked),
                        ],
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=False,
                    )
                    self.assertEqual(completed.returncode, 0, completed.stderr)


if __name__ == "__main__":
    unittest.main()
