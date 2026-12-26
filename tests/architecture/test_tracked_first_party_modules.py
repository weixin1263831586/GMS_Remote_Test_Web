"""Architecture rule: a first-party module an import reaches must be in Git.

A module that exists only in the working tree passes every local test and then
breaks the Controller on the next fresh clone or pull — that is exactly how
``foundation/net/transport_policy.py`` reached ``main``: the commit staged the
change with ``git add -u``, which records modifications to tracked files only,
so the new file was never added and ``import`` failed after deployment.

This gate reads the imports of every *tracked* first-party source file and
fails when the imported module is present on disk but absent from
``git ls-files``. It only reports that narrow case, so optional or dynamically
composed module names do not produce noise.
"""

from __future__ import annotations

import ast
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
PACKAGES = ("features", "foundation", "worker", "bootstrap")


def tracked_sources() -> set[str]:
    completed = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "-z", *PACKAGES],
        capture_output=True, text=True, check=False,
    )
    if completed.returncode != 0:
        raise unittest.SkipTest("not a git checkout; tracked-module gate needs the index")
    return {name for name in completed.stdout.split("\0") if name}


def _module_path(dotted: str) -> list[str]:
    """Candidate file paths for an absolute first-party import."""
    parts = dotted.split(".")
    base = "/".join(parts)
    return [f"{base}.py", f"{base}/__init__.py"]


def _relative_module(file_relative: str, module: str | None, level: int) -> str | None:
    """Resolve ``from ..pkg import x`` against the importing file's package."""
    if level < 1:
        return module
    parts = Path(file_relative).with_suffix("").parts
    package = list(parts[:-1])  # drop the module name, keep the package path
    if level - 1 > len(package):
        return None
    anchor = package[: len(package) - (level - 1)]
    return ".".join([*anchor, *([module] if module else [])])


def untracked_modules(root: Path, tracked: set[str]) -> list[str]:
    """Return ``file:line: module`` for on-disk modules that are not tracked."""
    offenders: list[str] = []
    for relative in sorted(tracked):
        if not relative.endswith(".py"):
            continue
        path = root / relative
        if not path.is_file():
            continue  # deleted in the working tree: not this gate's concern
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                dotted = _relative_module(relative, node.module, node.level)
                if dotted is not None:
                    names = [dotted]
                else:
                    continue
            elif isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            else:
                continue
            for name in names:
                if name.split(".")[0] not in PACKAGES:
                    continue
                for candidate in _module_path(name):
                    if candidate in tracked:
                        break
                    if (root / candidate).is_file():
                        offenders.append(f"{relative}:{node.lineno}: {name} -> {candidate}")
                        break
    return offenders


class TrackedModuleTests(unittest.TestCase):
    def test_every_importable_first_party_module_is_tracked(self):
        offenders = untracked_modules(ROOT, tracked_sources())
        self.assertEqual(
            offenders, [],
            "module exists on disk but is not in git; a fresh clone cannot "
            "import it (stage new files explicitly, not with `git add -u`):\n"
            + "\n".join(offenders),
        )

    def test_the_gate_detects_an_unstaged_module(self):
        """The rule must fail on the shape it was written for."""
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "foundation").mkdir()
            (root / "foundation" / "kept.py").write_text("", encoding="utf-8")
            (root / "foundation" / "ghost.py").write_text("VALUE = 1\n", encoding="utf-8")
            (root / "foundation" / "user.py").write_text(
                "from foundation.ghost import VALUE\n", encoding="utf-8",
            )
            offenders = untracked_modules(
                root, {"foundation/kept.py", "foundation/user.py"},
            )
            self.assertEqual(
                offenders, ["foundation/user.py:1: foundation.ghost -> foundation/ghost.py"],
            )


if __name__ == "__main__":
    unittest.main()
