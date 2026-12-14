"""Release metadata and package identity must remain compatible across layouts."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import zipfile
from io import BytesIO
from pathlib import Path

import pytest

from features.system.agent_package.builder import build_package_bytes, load_source_metadata, read_declared_version


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "agent/gms-remote-test"
PLUGIN = ROOT / "plugins/gms-remote-test"


def test_version_metadata_rejects_missing_or_conflicting_new_marker(tmp_path):
    metadata = load_source_metadata()
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "gms-remote-test.sh").write_text('GMS_RT_VERSION="1.2.3"\n')
    assert metadata.version_in(tmp_path) == "1.2.3"  # legacy package
    (scripts / "gms_agent").mkdir()
    (scripts / "gms_agent/version.py").write_text("# new format")
    assert metadata.version_in(tmp_path) is None
    (scripts / "VERSION").write_text("1.2.4\n")
    assert metadata.version_in(tmp_path) is None
    (scripts / "VERSION").write_text("1.2.3\n")
    assert metadata.version_in(tmp_path) == "1.2.3"
    with pytest.raises(ValueError):
        metadata.parse_source_version("version: 1.2.3\nversion: 1.2.3\n")
    with pytest.raises(ValueError):
        metadata.render_manifest(b'{"name":"gms","version":"1.2.3"}', "1.2.4")


def test_source_generated_and_registry_archive_have_same_runtime_identity(tmp_path):
    version = read_declared_version(SOURCE / "package.yaml")
    archive = build_package_bytes(PLUGIN, version)
    assert archive == build_package_bytes(PLUGIN, version)
    with zipfile.ZipFile(BytesIO(archive)) as package:
        package.extractall(tmp_path)
    extracted = tmp_path / "gms-remote-test"
    code = ("import json,sys; from pathlib import Path; "
            "from gms_agent.package_manager import package_tree_sha256; "
            "print(json.dumps([package_tree_sha256(Path(p)) for p in sys.argv[1:]]))")
    result = subprocess.run(
        [sys.executable, "-c", code, str(SOURCE), str(PLUGIN), str(extracted)],
        env={**os.environ, "PYTHONPATH": str(SOURCE / "runtime")},
        capture_output=True, text=True, check=True,
    )
    assert len(set(json.loads(result.stdout))) == 1, result.stdout
