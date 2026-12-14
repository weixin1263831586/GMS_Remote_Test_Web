"""Enforce path-only first-party browser resource declarations.

Runtime rendering in foundation.browser_assets generates cache tokens.
This maintenance command no longer writes version strings into source.

    python tools/scripts/maintenance/asset_revisions.py --check
    python tools/scripts/maintenance/asset_revisions.py --write
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _common import find_repo_root

REPO_ROOT = find_repo_root()
SCAN_ROOTS = ("web/shell", "web/templates", "web/static/css", "web/static/js",
              "features", "foundation", "bootstrap")
SKIP_PARTS = {"vendor", "node_modules", "__pycache__", "tests"}
_REFERENCE = re.compile(
    r"(/(?:static/|automation/|cluster/|devices-console/|gerrit-dashboard/|"
    r"gms-update-(?:radar|center)/|redmine-agent/assets/)"
    r"[A-Za-z0-9/._-]+\.(?:css|js|mjs|svg|png|jpg|jpeg|webp|ico|woff2?))"
    r"\?v=([A-Za-z0-9._-]+)"
)


def _scanned_files() -> list[Path]:
    return [path for root in SCAN_ROOTS
            for path in sorted((REPO_ROOT / root).rglob("*"))
            if path.is_file() and path.suffix in {".html", ".css", ".js", ".py"}
            and not SKIP_PARTS.intersection(path.relative_to(REPO_ROOT).parts)]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--write", action="store_true", help="remove hardcoded browser cache tags")
    args = parser.parse_args(argv)
    violations = 0
    for path in _scanned_files():
        source = path.read_text(encoding="utf-8")
        if args.write:
            updated = _REFERENCE.sub(r"\1", source)
            if updated != source:
                path.write_text(updated, encoding="utf-8")
                print(f"Removed cache tags: {path.relative_to(REPO_ROOT)}")
            source = updated
        for number, line in enumerate(source.splitlines(), 1):
            for match in _REFERENCE.finditer(line):
                print(f"{path.relative_to(REPO_ROOT)}:{number}: hardcoded cache tag {match[0]}")
                violations += 1
    print(f"{violations} hardcoded browser cache tags")
    return int(bool(violations))


if __name__ == "__main__":
    sys.exit(main())
