"""Register first-party release owners; generated metadata is not an owner."""
from __future__ import annotations

import json
import re
import subprocess
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
# Every tracked package declaration must be classified. A new component needs
# an explicit ownership decision; do not silently add a second version source.
DECLARATIONS = {
    "agent/gms-remote-test/package.yaml": "Agent owner",
    "agent/gms-remote-test/manifests/codex.plugin.json": "versionless template",
    "agent/gms-remote-test/manifests/kimi.plugin.json": "versionless template",
    "agent/gms-remote-test/manifests/kk.plugin.json": "versionless template",
    "plugins/gms-remote-test/.codex-plugin/plugin.json": "generated",
    "plugins/gms-remote-test/kimi.plugin.json": "generated",
    "plugins/gms-remote-test/kk.plugin.json": "generated",
    "plugins/gms-remote-test/scripts/VERSION": "generated",
    "plugins/codesearch/kk.plugin.json": "CodeSearch owner",
    "tools/gms-worker-native/Cargo.toml": "Native Worker owner",
    "tools/GMS-Host-Tools/manifest.json": "external dependencies",
    "pyproject.toml": "tool configuration, not product release",
}
MANIFEST = re.compile(r"(?:^|/)(?:VERSION|Cargo\.toml|package\.json|package\.yaml|pyproject\.toml|go\.mod|[^/]*plugin\.json|manifest\.json|setup\.py|setup\.cfg)$")


class ReleaseVersionOwnershipTests(unittest.TestCase):
    def test_every_tracked_package_declaration_has_an_owner(self):
        tracked = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT).decode().split("\0")
        actual = {
            name for name in tracked
            if MANIFEST.search(name)
            and not {"vendor", "node_modules", "tests"}.intersection(Path(name).parts)
        }
        self.assertEqual(actual, set(DECLARATIONS), "Classify new or removed release declarations")

    def test_agent_release_metadata_is_derived(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "tools/scripts/agent/release.py"), "--check"],
            cwd=ROOT, capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for name, role in DECLARATIONS.items():
            if role == "versionless template":
                self.assertNotIn("version", json.loads((ROOT / name).read_text()))

    def test_codesearch_and_native_runtime_do_not_pin_release_literals(self):
        server = (ROOT / "plugins/codesearch/scripts/mcp_server.py").read_text()
        self.assertNotRegex(server, r'(?m)^SERVER_VERSION\s*=\s*["\x27]\d')
        self.assertIn("SERVER_VERSION = read_package_version(", server)
        native = ROOT / "tools/gms-worker-native/src"
        self.assertIn('env!("CARGO_PKG_VERSION")', (native / "lib.rs").read_text())
        for path in native.rglob("*.rs"):
            self.assertNotRegex(path.read_text(), r'(?m)\b(?:PACKAGE_VERSION|SERVER_VERSION|RELEASE_VERSION)\s*(?::[^=\n]+)?=\s*"\d+\.\d+\.\d+"', str(path))

    def test_web_publication_uses_signed_manifest_and_create_only_tag(self):
        source = (ROOT / "scripts/release/publish_github_release.sh").read_text()
        self.assertIn('release_identity.py', source)
        self.assertIn('sha=$REF', source)
        self.assertIn('--verify-tag', source)
        self.assertNotIn('GMS_RELEASE_TARGET_REF:-main', source)
