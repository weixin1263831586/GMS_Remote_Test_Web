#!/usr/bin/env python3
"""Update the single Agent release declaration, then generate its payload."""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _common import find_repo_root


REPO_ROOT = find_repo_root()
sys.path.insert(0, str(REPO_ROOT))
from features.system.agent_package.builder import load_source_metadata  # noqa: E402


AGENT_DIR = REPO_ROOT / "agent/gms-remote-test"
PLUGIN_DIR = REPO_ROOT / "plugins/gms-remote-test"
PACKAGE_YAML = AGENT_DIR / "package.yaml"
SYNC_SCRIPT = REPO_ROOT / "tools/scripts/agent/sync_package.py"


def check_release() -> str:
    metadata = load_source_metadata()
    version = metadata.read_source_version(PACKAGE_YAML)
    runtime = AGENT_DIR / "runtime"
    scripts = PLUGIN_DIR / "scripts"
    expected = {
        scripts / "VERSION": (version + "\n").encode(),
        scripts / "gms-remote-test.sh": metadata.render_cli(
            (runtime / "gms-remote-test.sh").read_bytes(), version),
    }
    for name, target in (("kk", "kk.plugin.json"), ("kimi", "kimi.plugin.json"),
                         ("codex", ".codex-plugin/plugin.json")):
        expected[PLUGIN_DIR / target] = metadata.render_manifest(
            (AGENT_DIR / "manifests" / f"{name}.plugin.json").read_bytes(), version)
    for name, constant in (("mcp_server.py", "SERVER_VERSION"),
                           ("gms_agent/__init__.py", "__version__"),
                           ("gms_agent/version.py", None)):
        source = (runtime / name).read_bytes()
        if constant and re.search(rf"(?m)^{constant}\s*=\s*['\"]\d", source.decode()):
            raise ValueError(f"hardcoded release version in {name}")
        expected[scripts / name] = source
    for path, content in expected.items():
        if not path.is_file() or path.read_bytes() != content:
            raise ValueError(f"generated release drift: {path.relative_to(REPO_ROOT)}")
    if metadata.version_in(PLUGIN_DIR) != version:
        raise ValueError("invalid generated release identity")
    return version


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--version", help="new release version (X.Y.Z)")
    group.add_argument("--check", action="store_true")
    args = parser.parse_args()
    try:
        metadata = load_source_metadata()
        if args.check:
            print(f"Version contract OK: {check_release()}")
            return 0
        version = metadata.validate_version(args.version)
        text = PACKAGE_YAML.read_text(encoding="utf-8")
        metadata.parse_source_version(text)
        updated, count = re.subn(r"(?m)^version: [^\n]+$", f"version: {version}", text)
        if count != 1:
            raise ValueError("package.yaml must have exactly one release declaration")
        PACKAGE_YAML.write_text(updated, encoding="utf-8")
        result = subprocess.run([sys.executable, str(SYNC_SCRIPT), str(REPO_ROOT)])
        if result.returncode:
            return result.returncode
        print(f"Version contract OK: {check_release()}")
        return 0
    except (OSError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
