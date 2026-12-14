#!/usr/bin/env python3
"""sync_package.py — generate plugins/gms-remote-test from agent/.

The single generation rule of the agent package system:

    agent/gms-remote-test/   Source      — the ONLY hand-edited tree
    plugins/gms-remote-test/ Generated   — produced by this tool, never edited
    dist/gms-remote-test/    Build output — produced by build_package.py

Mapping (source → generated):

    runtime/*                → plugins/gms-remote-test/scripts/*
    skill/*                  → plugins/gms-remote-test/skills/gms-remote-test/*
    manifests/kk.plugin.json   → plugins/gms-remote-test/kk.plugin.json
    manifests/kimi.plugin.json → plugins/gms-remote-test/kimi.plugin.json
    manifests/codex.plugin.json→ plugins/gms-remote-test/.codex-plugin/plugin.json
    tests/*                  → plugins/gms-remote-test/tests/*
    templates/README.md → plugins/gms-remote-test/README.md
    (the payload README is a distribution template, never an AGENTS.md under
    the canonical docs/ tree)
    templates/PLUGIN_AGENTS.md → plugins/gms-remote-test/AGENTS.md
    (never a docs/AGENTS.md: an AGENTS.md under the canonical tree would
    override root instructions for Codex/Kimi agents working there)
    (writes)                 → plugins/gms-remote-test/GENERATED.md

`scripts/install_local.sh` is a dev utility operating ON the generated tree
(it registers the plugin into kkagent); it is hand-maintained in place and
preserved by the prune step.

The tool also enforces:
  * one source release version; generated runtime and manifests derive from it
  * same-version content guard (a version never silently changes content);
    See docs/architecture/adr/0003-agent-profile-store.md.

Usage:
    python tools/scripts/agent/sync_package.py [repo_root]
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _common import find_repo_root

sys.path.insert(0, str(find_repo_root()))
from features.system.agent_package.builder import load_source_metadata  # noqa: E402


PLUGIN_ID = "gms-remote-test"
PRESERVED_IN_PLUGIN = {"scripts/install_local.sh", "__pycache__"}


def repo_root_arg() -> Path:
    root = (
        Path(sys.argv[1]).resolve()
        if len(sys.argv) > 1
        else find_repo_root()
    )
    return root


class SyncError(SystemExit):
    pass


def fail(message: str) -> None:
    raise SyncError(f"Error: {message}")


def sync_one(source: Path, target: Path, *, content: bytes | None = None) -> bool:
    """Sync file content and executable mode; return whether either changed."""
    if not source.is_file():
        fail(f"source missing: {source}")
    data = source.read_bytes() if content is None else content
    if target.is_file() and target.read_bytes() == data:
        want_mode = 0o755 if _is_executable_source(source) else 0o644
        if target.stat().st_mode & 0o777 != want_mode:
            target.chmod(want_mode)
            print(f"Fixed file mode: {target.name}")
            return True
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    target.chmod(0o755 if _is_executable_source(source) else 0o644)
    print(f"Synced {target.name}")
    return True


def _is_executable_source(source: Path) -> bool:
    """The manifests exec ./scripts/mcp_launcher.py
    directly, so shebang-carrying .py launchers must keep the executable
    bit in the generated tree (not just .sh / extension-less files)."""
    if source.suffix == ".sh" or not source.suffix:
        return True
    try:
        with source.open("rb") as handle:
            return handle.read(2) == b"#!"
    except OSError:
        return False


def prune_stale(plugin_dir: Path, expected: set[str]) -> list[str]:
    """Remove generated files that are no longer produced (keep PRESERVED)."""
    removed = []
    for path in sorted(plugin_dir.rglob("*"), reverse=True):
        rel = path.relative_to(plugin_dir).as_posix()
        if any(rel == keep or rel.startswith(keep + "/") for keep in PRESERVED_IN_PLUGIN):
            continue
        if path.is_dir():
            if not any(path.iterdir()):
                path.rmdir()
            continue
        if path.is_file() and rel not in expected:
            path.unlink()
            removed.append(rel)
    return removed


def _head_package_version(root: Path, package_yaml: Path) -> str:
    """HEAD 提交里的 canonical package 版本（读不到返回空）。"""
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "show",
             f"HEAD:{package_yaml.relative_to(root).as_posix()}"],
            capture_output=True, text=True, check=True,
        )
    except subprocess.CalledProcessError:
        return ""
    try:
        return load_source_metadata().parse_source_version(result.stdout)
    except ValueError:
        return ""


def same_version_tree_guard(
    root: Path, source_dir: Path, version: str, label: str, package_yaml: Path
) -> None:
    """Reject payload content changes unless the canonical package version changes."""
    digests: list[str] = []
    for path in sorted(source_dir.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts:
            continue
        rel = path.relative_to(source_dir).as_posix()
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        digests.append(f"{rel}:{digest}")
    tree_hash = hashlib.sha256("\n".join(digests).encode()).hexdigest()

    try:
        listing = subprocess.run(
            ["git", "-C", str(root), "ls-tree", "-r", "--name-only",
             f"HEAD:{source_dir.relative_to(root).as_posix()}"],
            capture_output=True, text=True, check=True,
        )
    except subprocess.CalledProcessError:
        return  # new tree — nothing to compare against
    previous_digests: list[str] = []
    for rel in sorted(listing.stdout.split()):
        if "__pycache__" in rel:
            continue
        show = subprocess.run(
            ["git", "-C", str(root), "show", f"HEAD:{source_dir.relative_to(root).as_posix()}/{rel}"],
            capture_output=True, check=True,
        )
        previous_digests.append(f"{rel}:{hashlib.sha256(show.stdout).hexdigest()}")
    previous_hash = hashlib.sha256("\n".join(previous_digests).encode()).hexdigest()
    if tree_hash == previous_hash:
        return

    # A new canonical version permits payload changes.
    if _head_package_version(root, package_yaml) != version:
        return
    fail(
        f"{label} tree content changed at the same version ({version}). "
        "Bump the version with tools/scripts/agent/release.py, then re-run sync."
    )


GENERATED_MD = """# GENERATED — DO NOT EDIT THIS DIRECTORY DIRECTLY

Everything under `plugins/gms-remote-test/` is a generated release payload.

- Generated from: `agent/gms-remote-test/`
- Regenerate with: `python tools/scripts/agent/sync_package.py`
- Release flow: `python tools/scripts/agent/release.py --version X.Y.Z`

The only hand-maintained exception is `scripts/install_local.sh`, a dev
utility that registers THIS generated tree into a local kkagent.
"""


def main() -> int:
    root = repo_root_arg()
    agent_dir = root / "agent" / PLUGIN_ID
    plugin_dir = root / "plugins" / PLUGIN_ID

    runtime = agent_dir / "runtime"
    skill = agent_dir / "skill"
    manifests = agent_dir / "manifests"
    tests = agent_dir / "tests"
    docs = agent_dir / "docs"

    for required in (runtime, skill, manifests, tests, docs):
        if not required.is_dir():
            fail(f"agent package source missing: {required}")

    # --- version contract: source declaration, derived payload -----------
    package_yaml = agent_dir / "package.yaml"
    metadata = load_source_metadata()
    manifest_files = {
        "kk": manifests / "kk.plugin.json",
        "kimi": manifests / "kimi.plugin.json",
        "codex": manifests / "codex.plugin.json",
    }
    try:
        package_version = metadata.read_source_version(package_yaml)
        rendered_cli = metadata.render_cli((runtime / "gms-remote-test.sh").read_bytes(), package_version)
        rendered_manifests = {key: metadata.render_manifest(path.read_bytes(), package_version)
                              for key, path in manifest_files.items()}
        for path, name in ((runtime / "mcp_server.py", "SERVER_VERSION"),
                           (runtime / "gms_agent/__init__.py", "__version__")):
            if re.search(rf"(?m)^{name}\s*=\s*['\"]\d", path.read_text(encoding="utf-8")):
                fail(f"hardcoded release version in {path}")
    except (OSError, ValueError) as error:
        fail(str(error))

    # --- same-version content guard --------------------------------------
    # A version must never silently change payload content.
    # See docs/architecture/adr/0003-agent-profile-store.md.
    in_git = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--is-inside-work-tree"],
        capture_output=True, text=True,
    ).returncode == 0
    if in_git:
        # Enforce version consistency across the distributable payload.
        same_version_tree_guard(root, runtime, package_version, "runtime/", package_yaml)
        same_version_tree_guard(root, skill, package_version, "skill/", package_yaml)
        same_version_tree_guard(root, manifests, package_version, "manifests/", package_yaml)
        same_version_tree_guard(root, agent_dir / "templates", package_version, "templates/", package_yaml)
        # The published playbook is part of the payload contract.
        playbook = docs / "AGENT_PLAYBOOK.md"
        if in_git and playbook.is_file():
            same_version_tree_guard(root, docs, package_version, "docs/", package_yaml)

    # --- generate --------------------------------------------------------
    expected: set[str] = set()

    def rel_plugin(*parts: str) -> str:
        name = "/".join(parts)
        expected.add(name)
        return name

    # runtime/* → scripts/*
    for source in sorted(runtime.rglob("*")):
        if not source.is_file() or "__pycache__" in source.parts:
            continue
        relative = source.relative_to(runtime).as_posix()
        sync_one(source, plugin_dir / rel_plugin("scripts", relative),
                 content=rendered_cli if relative == "gms-remote-test.sh" else None)
    version_file = plugin_dir / rel_plugin("scripts", "VERSION")
    version_content = (package_version + "\n").encode("utf-8")
    if not version_file.is_file() or version_file.read_bytes() != version_content:
        version_file.write_bytes(version_content)
    version_file.chmod(0o644)
    # skill/* → skills/gms-remote-test/*
    for source in sorted(skill.rglob("*")):
        if not source.is_file() or "__pycache__" in source.parts:
            continue
        sync_one(source, plugin_dir / rel_plugin("skills", PLUGIN_ID, source.relative_to(skill).as_posix()))
    # manifests → plugin root layout
    sync_one(manifest_files["kk"], plugin_dir / rel_plugin("kk.plugin.json"), content=rendered_manifests["kk"])
    sync_one(manifest_files["kimi"], plugin_dir / rel_plugin("kimi.plugin.json"), content=rendered_manifests["kimi"])
    sync_one(manifest_files["codex"], plugin_dir / rel_plugin(".codex-plugin", "plugin.json"), content=rendered_manifests["codex"])
    # tests/*
    for source in sorted(tests.rglob("*")):
        if not source.is_file() or "__pycache__" in source.parts:
            continue
        sync_one(source, plugin_dir / rel_plugin("tests", source.relative_to(tests).as_posix()))
    # docs → plugin root. Both payload docs are sourced from templates/ so
    # the canonical tree never carries files that look like generated-plugin
    # instructions (they would override the root AGENTS.md for Codex/Kimi
    # sessions working under agent/).
    sync_one(
        agent_dir / "templates" / "README.md",
        plugin_dir / rel_plugin("README.md"),
    )
    sync_one(
        agent_dir / "templates" / "PLUGIN_AGENTS.md",
        plugin_dir / rel_plugin("AGENTS.md"),
    )
    # Include the playbook in the published payload.
    sync_one(docs / "AGENT_PLAYBOOK.md", plugin_dir / rel_plugin("docs", "AGENT_PLAYBOOK.md"))
    # GENERATED.md
    generated_md = plugin_dir / "GENERATED.md"
    if not generated_md.is_file() or generated_md.read_text(encoding="utf-8") != GENERATED_MD:
        generated_md.write_text(GENERATED_MD, encoding="utf-8")
        print("Synced GENERATED.md")
    expected.add("GENERATED.md")

    removed = prune_stale(plugin_dir, expected)
    for rel in removed:
        print(f"Pruned stale: {rel}")

    print(f"Version contract OK: {package_version} (single declaration, plugin payload synced)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
