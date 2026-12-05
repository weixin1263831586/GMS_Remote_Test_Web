"""Rewrite first-party ``/static/**?v=`` tokens from asset content digests.

Every hand-maintained cache tag in HTML roots, standalone documents, stylesheet
``@import`` lines and inline ``url()`` references is replaced by the digest that
``foundation.browser_assets.StaticAssetVersioner`` computes at runtime, so the
source tree and a deployed page never disagree and a changed file can never keep
a stale URL. Sheets that are reachable only through one bundle (the typography
chunks) carry that bundle's generation so a page never mixes two.

Usage::

    python tools/scripts/maintenance/asset_revisions.py --check   # CI gate
    python tools/scripts/maintenance/asset_revisions.py --write   # after editing assets

``--check`` exits 1 when any token is stale or points at a missing first-party
asset. Third-party vendor files and generated directories are not scanned.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _common import find_repo_root


REPO_ROOT = find_repo_root()
# The runtime versioner is the single digest implementation; scripts import it
# rather than re-deriving the rule.
sys.path.insert(0, str(REPO_ROOT))
from foundation.browser_assets import _CSS_IMPORT, StaticAssetVersioner  # noqa: E402


STATIC_ROOT = REPO_ROOT / "web" / "static"
SCAN_ROOTS = ("web/shell", "web/templates", "web/static/css", "web/static/js",
              "features", "foundation", "bootstrap")
SCAN_SUFFIXES = {".html", ".css", ".js", ".py"}
SKIP_PARTS = {"vendor", "node_modules", "__pycache__"}
# Any first-party asset reference that carries a cache tag.
_REFERENCE = re.compile(r"(/static/[A-Za-z0-9/._-]+\.[A-Za-z0-9]+)\?v=([A-Za-z0-9._-]+)")


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    url: str
    found: str
    expected: str


@dataclass
class Report:
    references: int = 0
    missing: list[Finding] = field(default_factory=list)
    stale: list[Finding] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.missing and not self.stale


def _static_path(url: str) -> Path:
    return STATIC_ROOT / url.removeprefix("/static/")


def _scanned_files() -> list[Path]:
    files: list[Path] = []
    for root in SCAN_ROOTS:
        for path in sorted((REPO_ROOT / root).rglob("*")):
            relative = path.relative_to(REPO_ROOT)
            if path.is_file() and path.suffix in SCAN_SUFFIXES and not SKIP_PARTS & set(relative.parts):
                files.append(path)
    return files


def expected_tokens(static_directory: Path = STATIC_ROOT) -> tuple[dict[str, str], set[str]]:
    """Digest per versioned asset plus the set of assets referenced outside stylesheets.

    A sheet imported by exactly one bundle and never referenced directly (the
    typography chunks) inherits that bundle's digest, so a page loads a single
    generation of the bundle's rules. Returns ``(tokens, referenced)``.
    """
    versioner = StaticAssetVersioner(static_directory)
    occurrences: dict[str, list[tuple[Path, int]]] = defaultdict(list)
    direct: set[str] = set()
    for path in _scanned_files():
        text = path.read_text(encoding="utf-8")
        if "/static/" not in text or "?v=" not in text:
            continue
        for number, line in enumerate(text.splitlines(), 1):
            for match in _REFERENCE.finditer(line):
                occurrences[match.group(1)].append((path, number))
                if path.suffix != ".css":
                    direct.add(match.group(1))

    imported_by: dict[str, set[str]] = defaultdict(set)
    for url in occurrences:
        path = _static_path(url)
        if path.suffix == ".css" and path.is_file():
            for target in _CSS_IMPORT.findall(path.read_text(encoding="utf-8-sig")):
                imported_by[target].add(url)

    tokens: dict[str, str] = {}
    for url in occurrences:
        digest = versioner.digest(url)
        if digest is None:
            continue
        importers = imported_by.get(url)
        if url not in direct and importers and len(importers) == 1:
            bundle_digest = versioner.digest(next(iter(importers)))
            if bundle_digest is not None:
                digest = bundle_digest
        tokens[url] = digest
    return tokens, direct


def collect(static_directory: Path = STATIC_ROOT) -> Report:
    tokens, _direct = expected_tokens(static_directory)
    report = Report()
    for path in _scanned_files():
        text = path.read_text(encoding="utf-8")
        if "/static/" not in text or "?v=" not in text:
            continue
        relative = str(path.relative_to(REPO_ROOT))
        for number, line in enumerate(text.splitlines(), 1):
            for match in _REFERENCE.finditer(line):
                report.references += 1
                expected = tokens.get(match.group(1))
                finding = Finding(relative, number, match.group(1), match.group(2), expected or "")
                if expected is None:
                    report.missing.append(finding)
                elif expected != match.group(2):
                    report.stale.append(finding)
    return report


def rewrite(static_directory: Path = STATIC_ROOT) -> list[Path]:
    tokens, _direct = expected_tokens(static_directory)
    changed: list[Path] = []
    for path in _scanned_files():
        text = path.read_text(encoding="utf-8")
        if "/static/" not in text or "?v=" not in text:
            continue

        def substitute(match: re.Match[str]) -> str:
            token = tokens.get(match.group(1))
            return match.group(0) if token is None else f"{match.group(1)}?v={token}"

        updated = _REFERENCE.sub(substitute, text)
        if updated != text:
            path.write_text(updated, encoding="utf-8")
            changed.append(path)
    return changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="fail when any cache tag is stale")
    mode.add_argument("--write", action="store_true", help="rewrite stale cache tags in place")
    args = parser.parse_args(argv)
    if args.write:
        for path in rewrite():
            print(f"rewrote {path.relative_to(REPO_ROOT)}")
    report = collect()
    for finding in report.missing:
        print(f"missing asset: {finding.path}:{finding.line} -> {finding.url}")
    for finding in report.stale:
        print(f"stale tag: {finding.path}:{finding.line} {finding.url} {finding.found} -> {finding.expected}")
    print(f"{report.references} versioned references, {len(report.missing)} missing assets, "
          f"{len(report.stale)} stale tags")
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
