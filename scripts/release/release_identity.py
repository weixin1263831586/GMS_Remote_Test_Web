"""Read and validate the signed compiled release identity (stdlib only).

The publisher must verify the detached signature before trusting this metadata.
This helper does not publish or extract any files.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import tarfile
from pathlib import Path


VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
COMMIT = re.compile(r"[0-9a-f]{40}")
ARCHIVE_PREFIX = "gms-web-app-"
ARCHIVE_SUFFIX = "-ubuntu22.04-x86_64.tar.gz"


def archive_name(version: str) -> str:
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        raise ValueError("invalid release version")
    return ARCHIVE_PREFIX + version + ARCHIVE_SUFFIX


def source_commit(root: Path) -> str:
    """Record only a clean tracked checkout; reject untracked build inputs."""
    status = subprocess.check_output(
        ["git", "status", "--porcelain", "--untracked-files=normal"],
        cwd=root, text=True,
    )
    if status.strip():
        raise ValueError("compiled release requires a clean source checkout")
    value = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=root, text=True,
    ).strip()
    if not COMMIT.fullmatch(value):
        raise ValueError("invalid source commit")
    return value


def read_publication_identity(archive: Path) -> tuple[str, str]:
    """Require a build-produced, publishable manifest, never infer from a tag."""
    with tarfile.open(archive, "r:gz") as package:
        members = [m for m in package if m.name == "gms-web-app/manifest.json"]
        if len(members) != 1 or not members[0].isfile() or members[0].size > 16 * 1024 * 1024:
            raise ValueError("missing, duplicate or oversized release manifest")
        handle = package.extractfile(members[0])
        if handle is None:
            raise ValueError("unreadable release manifest")
        with handle:
            data = json.load(handle)
    if not isinstance(data, dict) or data.get("format") != "gms-compiled-v1":
        raise ValueError("invalid release manifest format")
    version = data.get("version")
    commit = data.get("source_commit")
    if archive.name != archive_name(version):
        raise ValueError("signed manifest version does not match archive name")
    if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
        raise ValueError("signed manifest has no valid source commit")
    if data.get("build_origin") != "source":
        raise ValueError("publication requires a native build from the recorded source")
    return version, commit


if __name__ == "__main__":
    try:
        version, commit = read_publication_identity(Path(sys.argv[1]))
        print(version, commit)
    except (IndexError, OSError, ValueError, tarfile.TarError) as error:
        raise SystemExit(f"release identity refused: {error}") from error
