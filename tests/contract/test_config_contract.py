"""Configuration shape, path, template migration, and storage contracts."""

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from foundation.config import ConfigManager, config_manager
from foundation.config.paths import (
    automation_profiles_path,
    example_config_path,
    owner_config_path,
    runtime_config_path,
    runtime_environment_path,
    sanitize_owner_id,
)
from foundation.config.private import read_json_object, write_private_json
from foundation.config.runtime_store import RuntimeConfigStore
from scripts.backup.gms_backup import _stage_sources
from scripts.security.sanitize_release_config import sanitize_file
from tests.contract.snapshot_tools import config_shape, read_json


PROJECT_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def use_fixture_project_storage(monkeypatch):
    monkeypatch.delenv("GMS_DATA_ROOT", raising=False)


class ConfigContractTests(unittest.TestCase):
    def test_merged_config_shape_matches_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            project_root = Path(directory)
            configs = project_root / "configs"
            (configs / "local").mkdir(parents=True)
            (project_root / "foundation").mkdir()
            # 契约只针对随源码携带的 example 默认值，保证形状稳定：
            # 部署机上的真实 config.json 是本机数据，其形状可能随部署
            # 漂移（空数组/置空字段），不应参与契约比较。
            shutil.copy2(
                config_manager.config_fallback_path, configs / "local/config.json"
            )
            isolated = ConfigManager(project_root=project_root)

            self.assertEqual(
                config_shape(isolated.load_config(force_reload=True)),
                read_json("config_shape.json"),
            )


class ConfigPathContractTests(unittest.TestCase):
    def test_ignores_flat_runtime_config_path(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            canonical = root / "configs/config_runtime.json"
            canonical.parent.mkdir(parents=True)
            canonical.write_text("{}", encoding="utf-8")

            self.assertEqual(runtime_config_path(root), root / "data/settings/preferences.json")

    def test_ignores_flat_runtime_environment_path(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            configured = root / "configs/runtime.json"
            configured.parent.mkdir(parents=True)
            configured.write_text("{}", encoding="utf-8")

            self.assertEqual(
                runtime_environment_path(root),
                root / "configs/local/environment.json",
            )

    def test_ignores_flat_automation_profiles_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            configured = root / "configs/automation_profiles.json"
            configured.parent.mkdir(parents=True)
            configured.write_text("{}", encoding="utf-8")

            self.assertEqual(automation_profiles_path(root), root / "configs/local/automation_profiles.json")

    def test_owner_config_path_only_uses_secrets(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            canonical = root / "configs/secrets/redmine/by_user/alice/config_runtime.json"
            legacy = root / "data/redmine/by_user/alice/config_runtime.json"
            # 都缺失 → canonical（写入位置）。
            self.assertEqual(owner_config_path(root, "redmine", "alice"), canonical)
            # 旧位置存在也不改变规范路径。
            legacy.parent.mkdir(parents=True)
            legacy.write_text("{}", encoding="utf-8")
            self.assertEqual(owner_config_path(root, "redmine", "alice"), canonical)
            # canonical 出现后优先 canonical。
            canonical.parent.mkdir(parents=True)
            canonical.write_text("{}", encoding="utf-8")
            self.assertEqual(owner_config_path(root, "redmine", "alice"), canonical)

    def test_owner_config_path_sanitizes_owner_id(self):
        self.assertEqual(sanitize_owner_id(""), "anonymous")
        self.assertEqual(sanitize_owner_id(None), "anonymous")
        self.assertEqual(sanitize_owner_id("a/b..c"), "a_b__c")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = owner_config_path(root, "gerrit", "../../etc")
            self.assertRegex(path.parent.name, r"^etc_[0-9a-f]{12}$")
            self.assertEqual(path.parent.parent.name, "by_user")


def test_repository_has_root_gitignore():
    """Guards the fresh-clone contract: the root .gitignore must exist.

    The ignore policy below is only meaningful if the file is actually
    tracked; a missing root .gitignore silently exposes runtime config,
    secrets and data on fresh clones.
    """
    assert (PROJECT_ROOT / ".gitignore").is_file()


def test_template_fallback_and_local_write_target(tmp_path):
    configs = tmp_path / "configs"
    templates = configs / "examples"
    templates.mkdir(parents=True)
    template = templates / "config.example.json"
    source = '{"ubuntu_user": "example", "sidebar_order": []}'
    template.write_text(source, encoding="utf-8")
    manager = ConfigManager(project_root=tmp_path)

    assert manager.load_config()["ubuntu_user"] == "example"
    assert manager._is_cache_valid(time.time())
    assert manager.save_config({"ubuntu_user": "local"})
    assert manager.update_runtime_config({"sidebar_order": ["devices"]})
    assert manager.load_config() == {
        "ubuntu_user": "local", "sidebar_order": ["devices"],
    }
    assert template.read_text(encoding="utf-8") == source
    assert (configs / "local/config.json").is_file()
    assert (tmp_path / "data/settings/preferences.json").is_file()


def test_grouped_template_takes_precedence_over_legacy(tmp_path):
    configs = tmp_path / "configs"
    (configs / "examples").mkdir(parents=True)
    (configs / "config.example.json").write_text('{"source": "legacy"}', encoding="utf-8")
    grouped = configs / "examples/config.example.json"
    grouped.write_text('{"source": "grouped"}', encoding="utf-8")

    assert example_config_path(tmp_path) == grouped
    assert ConfigManager(project_root=tmp_path).load_config() == {"source": "grouped"}


def test_release_materializes_missing_configs_from_templates(tmp_path):
    configs = tmp_path / "configs"
    templates = configs / "examples"
    templates.mkdir(parents=True)
    payloads = {
        "config": {"ubuntu_user": "example", "ubuntu_pswd": "test-secret"},
        "automation_profiles": {"profiles": [{"name": "example"}]},
        "build_servers": {"servers": [{"host": "example"}], "templates": []},
    }
    for name, payload in payloads.items():
        (templates / f"{name}.example.json").write_text(json.dumps(payload), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(PROJECT_ROOT / "scripts/security/sanitize_release_config.py"),
         *(str(configs / "local" / f"{name}.json") for name in payloads)],
        cwd=tmp_path, capture_output=True, text=True, check=False,
    )

    assert result.returncode == 0, result.stderr
    product = json.loads((configs / "local/config.json").read_text(encoding="utf-8"))
    assert product["ubuntu_pswd"] == ""
    assert product["ubuntu_user"] == ""
    assert json.loads((configs / "local/automation_profiles.json").read_text()) == {"profiles": []}
    assert json.loads((configs / "local/build_servers.json").read_text()) == {"servers": [], "templates": []}
    for name, payload in payloads.items():
        assert json.loads((templates / f"{name}.example.json").read_text()) == payload


def test_release_prefers_grouped_template(tmp_path):
    configs = tmp_path / "configs"
    (configs / "examples").mkdir(parents=True)
    (configs / "config.example.json").write_text('{"marker": "legacy"}', encoding="utf-8")
    (configs / "examples/config.example.json").write_text('{"marker": "grouped"}', encoding="utf-8")

    sanitize_file(configs / "local/config.json")

    assert json.loads((configs / "local/config.json").read_text())["marker"] == "grouped"


def test_local_configuration_is_ignored_but_source_templates_are_visible(tmp_path):
    # Evaluate the repo's real .gitignore policy inside a throwaway git
    # repository: the developer worktree may contain symlinked local dirs
    # (e.g. configs/certs -> secrets/certs) that make git refuse pathspec
    # traversal with "beyond a symbolic link", which has nothing to do
    # with the ignore rules under test.
    shutil.copyfile(PROJECT_ROOT / ".gitignore", tmp_path / ".gitignore")
    subprocess.run(
        ["git", "init", "-q"], cwd=tmp_path, capture_output=True, text=True, check=True,
    )
    local_paths = [
        "configs/config.json", "configs/runtime.json", "configs/config_runtime.json",
        "configs/worker_tokens.json", "configs/certs/test.key", "configs/config.json.bak",
        "configs/cluster.local.json", "configs/examples/local-secret.json",
        "configs/cluster.json", "configs/local/config.json", "configs/secrets/environment.json",
        # AOA recordings and directory notes are site-local; the entire
        # directory remains ignored until a source template is approved.
        "configs/examples/aoa/local-secret.json", "configs/examples/aoa/local-secret.key",
        "configs/examples/aoa/README.md",
        "configs/examples/aoa/rk3576-ss17-wizard-to-usb-debug.json",
        "data/settings/preferences.json", "data/config-migration-backups/original.json",
    ]
    source_paths = ["configs/README.md", *(
        f"configs/examples/{name}.example.json"
        for name in ("config", "runtime", "automation_profiles", "build_servers", "cluster")
    )]
    result = subprocess.run(
        ["git", "check-ignore", "--no-index", "--stdin"], cwd=tmp_path,
        input="\n".join(local_paths + source_paths) + "\n",
        capture_output=True, text=True, check=False,
    )

    assert result.returncode == 0, result.stderr
    assert set(result.stdout.splitlines()) == set(local_paths)


def test_example_templates_use_uniform_two_space_json_and_canonical_smtp():
    examples_dir = PROJECT_ROOT / "configs" / "examples"
    names = ("config", "runtime", "automation_profiles", "build_servers", "cluster")
    for name in names:
        path = examples_dir / f"{name}.example.json"
        raw = path.read_text(encoding="utf-8")
        parsed = json.loads(raw)
        assert isinstance(parsed, dict)
        first_key_line = next(line for line in raw.splitlines()[1:] if line.strip())
        assert first_key_line.startswith('  "') and not first_key_line.startswith('    "'), (
            f"{path.name} should use uniform 2-space top-level JSON indentation"
        )

    config_example = json.loads((examples_dir / "config.example.json").read_text(encoding="utf-8"))
    smtp = config_example.get("smtp")
    assert isinstance(smtp, dict)
    for required_key in (
        "enabled",
        "smtp_host",
        "smtp_port",
        "use_ssl",
        "use_tls",
        "username",
        "encrypted_password",
        "from_addr",
        "sender_name",
    ):
        assert required_key in smtp, f"missing canonical smtp key: {required_key}"


def test_config_example_env_placeholders_are_documented_in_runtime_example():
    examples_dir = PROJECT_ROOT / "configs" / "examples"
    config_raw = (examples_dir / "config.example.json").read_text(encoding="utf-8")
    runtime_example = json.loads((examples_dir / "runtime.example.json").read_text(encoding="utf-8"))

    placeholder_vars = set(re.findall(r"\$\{([A-Z0-9_]+)(?::[^}]*)?\}", config_raw))
    env_pointer_vars = set(re.findall(r'"[a-z_]*_env"\s*:\s*"([A-Z0-9_]+)"', config_raw))
    ignored_implicit = {"PROJECT_ROOT", "UBUNTU_USER", "UBUNTU_HOST"}
    missing = (placeholder_vars | env_pointer_vars) - ignored_implicit - set(runtime_example)
    assert not missing, f"env vars referenced in config.example.json missing from runtime.example.json: {sorted(missing)}"


def test_configs_readme_relative_links_exist():
    readme = PROJECT_ROOT / "configs" / "README.md"
    content = readme.read_text(encoding="utf-8")
    links = re.findall(r"\]\(([^)#]+)(?:#[^)]*)?\)", content)
    assert links, "configs/README.md should link to canonical documentation"
    for target in links:
        if target.startswith(("http://", "https://")):
            continue
        resolved = (readme.parent / target).resolve()
        assert resolved.is_file(), f"broken relative link in configs/README.md: {target}"


def test_cached_config_returns_independent_nested_snapshots(tmp_path):
    manager = ConfigManager(project_root=tmp_path)
    manager.update_runtime_config({"nested": {"list": [1], "password": "fixture"}})
    first = manager.load_config()
    first["nested"]["list"].append(2)
    first["nested"]["password"] = "changed"
    assert manager.load_config()["nested"] == {"list": [1], "password": "fixture"}


def test_corrupt_partition_preserves_other_reads_but_blocks_writes(tmp_path):
    manager = ConfigManager(project_root=tmp_path)
    manager.update_runtime_config({"sidebar_order": ["devices"], "ubuntu_host": "192.0.2.3"})
    store = manager._runtime_store
    store.paths["credentials"].write_text("{invalid", encoding="utf-8")
    config = manager.load_config(force_reload=True)
    assert config["sidebar_order"] == ["devices"]
    assert config["ubuntu_host"] == "192.0.2.3"
    assert manager.update_runtime_config({"sidebar_order": ["test"]}) is False
    assert store.paths["credentials"].read_text() == "{invalid"


def test_runtime_transaction_recovers_failed_multi_file_write(tmp_path, monkeypatch):
    from foundation.config import runtime_store as module

    store = RuntimeConfigStore(tmp_path)
    original = {"sidebar_order": ["old"], "ubuntu_user": "operator", "redmine_auth": {"encrypted_password": "fixture"}}
    store.write(original)
    real_write = module.write_private_json
    calls = 0

    def fail_once(path, payload):
        nonlocal calls
        calls += 1
        if calls == 3:
            raise OSError("fixture disk failure")
        real_write(path, payload)

    monkeypatch.setattr(module, "write_private_json", fail_once)
    with pytest.raises(OSError):
        store.write({"sidebar_order": ["replacement"]})
    assert store.read() == original
    assert not store.journal.exists()


def test_runtime_read_recovers_interrupted_transaction(tmp_path):
    store = RuntimeConfigStore(tmp_path)
    store.write({"sidebar_order": ["original"]})
    previous = {name: read_json_object(path) for name, path in store.paths.items()}
    write_private_json(store.journal, previous)
    write_private_json(store.paths["preferences"], {"sidebar_order": ["partial"]})
    assert store.read() == {"sidebar_order": ["original"]}


def test_multiple_managers_merge_without_lost_updates(tmp_path):
    first = ConfigManager(project_root=tmp_path)
    second = ConfigManager(project_root=tmp_path)

    def update(index):
        manager = first if index % 2 else second
        assert manager.update_runtime_config({f"fixture_{index}": index})

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(update, range(20)))
    assert first.get_runtime_config() == {f"fixture_{index}": index for index in range(20)}


def test_owner_runtime_override_does_not_load_global_credentials(tmp_path):
    RuntimeConfigStore(tmp_path).write({"redmine_auth": {"encrypted_password": "global-fixture"}})
    manager = ConfigManager(project_root=tmp_path)
    manager.runtime_config_path = str(tmp_path / "configs/secrets/redmine/by_user/fixture/config_runtime.json")
    assert manager.get_runtime_config() == {}
    assert manager.save_runtime({"redmine_auth": {"encrypted_password": "owner-fixture"}})
    assert manager.get_runtime_config()["redmine_auth"]["encrypted_password"] == "owner-fixture"
    assert RuntimeConfigStore(tmp_path).read()["redmine_auth"]["encrypted_password"] == "global-fixture"


def test_secret_file_changes_invalidate_config_cache(tmp_path):
    write_private_json(tmp_path / "configs/local/config.json", {})
    manager = ConfigManager(project_root=tmp_path)
    manager.save_runtime({"redmine_auth": {"encrypted_password": "old-fixture"}})
    assert manager.load_config()["redmine_auth"]["encrypted_password"] == "old-fixture"
    credentials = tmp_path / "configs/secrets/runtime_credentials.json"
    original = credentials.stat()
    write_private_json(credentials, {"redmine_auth": {"encrypted_password": "new-fixture"}})
    os.utime(credentials, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert manager.load_config()["redmine_auth"]["encrypted_password"] == "new-fixture"


def test_backup_includes_partitioned_configuration_and_certificates(tmp_path):
    root = tmp_path / "project"
    write_private_json(root / "configs/local/config.json", {"ubuntu_user": "operator"})
    write_private_json(root / "configs/secrets/environment.json", {"GMS_ENV": "development"})
    RuntimeConfigStore(root).write({"sidebar_order": ["devices"]})
    certs = root / "configs/secrets/certs"
    certs.mkdir(parents=True)
    (certs / "fixture.key").write_text("fixture key", encoding="utf-8")
    stage = tmp_path / "stage"
    _stage_sources(root, None, stage)
    payload = stage / "payload/project"
    assert (payload / "configs/local/config.json").is_file()
    assert (payload / "configs/secrets/environment.json").is_file()
    assert (payload / "configs/secrets/certs/fixture.key").read_text() == "fixture key"
    assert (payload / "data/settings/preferences.json").is_file()


def test_credentials_inside_lists_are_kept_private(tmp_path):
    store = RuntimeConfigStore(tmp_path)
    payload = {"integrations": [{"name": "fixture", "headers": {"authorization": "fixture-token"}}]}
    store.write(payload)
    assert store.read() == payload
    assert "integrations" not in read_json_object(store.paths["preferences"])
    assert read_json_object(store.paths["credentials"]) == payload


def test_runtime_storage_honors_explicit_data_root(tmp_path, monkeypatch):
    data_root = tmp_path / "external-data"
    monkeypatch.setenv("GMS_DATA_ROOT", str(data_root))
    manager = ConfigManager(project_root=tmp_path / "project")
    assert manager.save_runtime({"sidebar_order": ["devices"]})
    assert (data_root / "settings/preferences.json").is_file()


def test_shared_atomic_writer_preserves_json_formats_and_previous_file(tmp_path, monkeypatch):
    from foundation.config import private as private_config

    value = {"name": "中文", "items": [1, 2]}
    target = tmp_path / "prefs.json"
    private_config.atomic_write_json(target, value)
    original = target.read_text(encoding="utf-8")
    assert original == json.dumps(value, ensure_ascii=False, indent=2)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    private = tmp_path / "private" / "config.json"
    private_config.write_private_json(private, value)
    assert private.read_text(encoding="utf-8") == json.dumps(value, ensure_ascii=False, indent=4) + "\n"
    assert stat.S_IMODE(private.stat().st_mode) == 0o600

    def fail_replace(*_args):
        raise OSError("replace failed")

    monkeypatch.setattr(private_config.os, "replace", fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        private_config.atomic_write_json(target, {"name": "new"})
    assert target.read_text(encoding="utf-8") == original
    assert not list(tmp_path.glob("*.tmp"))


def test_concurrent_load_and_update_never_deadlocks(tmp_path):
    """Fast-path cached reads and runtime writes must never invert lock ordering."""
    manager = ConfigManager(project_root=tmp_path)
    assert manager.update_runtime_config({"counter": 0})
    assert manager.load_config()["counter"] == 0

    def reader() -> None:
        for _ in range(80):
            cfg = manager.load_config()
            assert "counter" in cfg

    def writer() -> None:
        for index in range(1, 25):
            assert manager.update_runtime_config({"counter": index})

    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(reader) for _ in range(4)] + [pool.submit(writer) for _ in range(2)]
        for future in futures:
            future.result(timeout=15)
    assert manager.load_config()["counter"] >= 1


if __name__ == "__main__":
    unittest.main()
