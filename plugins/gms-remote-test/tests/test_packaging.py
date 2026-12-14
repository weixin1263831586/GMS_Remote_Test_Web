"""Agent package packaging tests.

Gates the self-contained plugin payload: the plugin must carry the Skill,
all three manifests must exist and agree on one version, the
derived release metadata must match package.yaml, and no legacy auth
semantics may leak into the payload.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[3]
AGENT_DIR = REPO_ROOT / "agent" / "gms-remote-test"
PLUGIN_DIR = REPO_ROOT / "plugins" / "gms-remote-test"
SKILL_DIR = AGENT_DIR / "skill"
PACKAGE_YAML = AGENT_DIR / "package.yaml"
SYNC_SCRIPT = REPO_ROOT / "tools" / "scripts" / "agent" / "sync_package.py"


def package_version() -> str:
    for line in PACKAGE_YAML.read_text(encoding="utf-8").splitlines():
        if line.startswith("version: "):
            return line.split(":", 1)[1].strip()
    raise AssertionError("package.yaml missing version")


def test_plugin_is_self_contained_skill_plus_mcp():
    # Installing the plugin must deliver MCP tools AND the Skill.
    assert (PLUGIN_DIR / "skills" / "gms-remote-test" / "SKILL.md").is_file()
    assert (PLUGIN_DIR / "scripts" / "mcp_server.py").is_file()
    assert (PLUGIN_DIR / "scripts" / "gms-remote-test.sh").is_file()


def test_kimi_manifest_declares_skills_and_launcher():
    manifest = json.loads((PLUGIN_DIR / "kimi.plugin.json").read_text(encoding="utf-8"))
    # Kimi native plugin must bundle the skill directory.
    assert manifest["skills"] == "./skills/"
    command = manifest["mcpServers"]["gms"]["command"]
    # The launcher is the Python edition (reads TOML profiles).
    assert "mcp_launcher.py" in command, "MCP must launch through the runtime launcher"
    assert manifest["mcpServers"]["gms"]["env"]["GMS_AGENT_CLIENT"] == "kimi"


def test_codex_native_manifest_exists():
    # Codex native plugin packaging.
    manifest_path = PLUGIN_DIR / ".codex-plugin" / "plugin.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["name"] == "gms-remote-test"
    assert manifest["skills"] == "./skills/"


def test_single_source_version_contract():
    from features.system.agent_package.builder import load_source_metadata
    metadata = load_source_metadata()
    version = package_version()
    assert metadata.version_in(AGENT_DIR) == version
    assert metadata.version_in(PLUGIN_DIR) == version
    assert (PLUGIN_DIR / "scripts/VERSION").read_text().strip() == version
    for name in ("kk", "kimi", "codex"):
        source = AGENT_DIR / "manifests" / f"{name}.plugin.json"
        assert "version" not in json.loads(source.read_text())
        target = ".codex-plugin/plugin.json" if name == "codex" else f"{name}.plugin.json"
        assert (PLUGIN_DIR / target).read_bytes() == metadata.render_manifest(source.read_bytes(), version)
    result = subprocess.run([sys.executable, str(AGENT_DIR / "runtime/gms_agent/version.py")],
                            capture_output=True, text=True, check=True)
    assert result.stdout.strip() == version
    result = subprocess.run([sys.executable, str(PLUGIN_DIR / "scripts/gms_agent/version.py")],
                            capture_output=True, text=True, check=True)
    assert result.stdout.strip() == version


def test_plugin_payload_matches_skill_source():
    # Untransformed generated files must be byte-identical to their source:
    # runtime/* → scripts/*, skill/* → skills/gms-remote-test/*.
    RUNTIME_DIR = REPO_ROOT / "agent" / "gms-remote-test" / "runtime"
    pairs = [
        ("scripts/gms_agent/version.py", RUNTIME_DIR / "gms_agent/version.py"),
        ("scripts/mcp_server.py", RUNTIME_DIR / "mcp_server.py"),
        ("scripts/mcp_launcher.py", RUNTIME_DIR / "mcp_launcher.py"),
        ("scripts/agent_mcp_config.py", RUNTIME_DIR / "agent_mcp_config.py"),
        ("scripts/gms-agent", RUNTIME_DIR / "gms-agent"),
        ("scripts/cli/command-registry.json", RUNTIME_DIR / "cli" / "command-registry.json"),
        ("scripts/cli/mcp-tool-schemas.json", RUNTIME_DIR / "cli" / "mcp-tool-schemas.json"),
        ("skills/gms-remote-test/SKILL.md", SKILL_DIR / "SKILL.md"),
    ]
    for plugin_rel, source_file in pairs:
        plugin_file = PLUGIN_DIR / plugin_rel
        assert plugin_file.read_bytes() == source_file.read_bytes(), plugin_rel
    from features.system.agent_package.builder import load_source_metadata
    assert (PLUGIN_DIR / "scripts/gms-remote-test.sh").read_bytes() == load_source_metadata().render_cli(
        (RUNTIME_DIR / "gms-remote-test.sh").read_bytes(), package_version())
    for source_file in (RUNTIME_DIR / "cli").glob("*.sh"):
        plugin_file = PLUGIN_DIR / "scripts" / "cli" / source_file.name
        assert plugin_file.read_bytes() == source_file.read_bytes(), source_file.name


def test_daily_triage_reference_matches_runtime_evidence_contract():
    reference = (
        SKILL_DIR / "references" / "redmine-daily-triage.md"
    ).read_text(encoding="utf-8")
    # Skill 说明必须与当前的分析提示词及证据读取约束一致。
    assert "redmine_daily_triage_v32" in reference
    assert "批量晨报 = 单条深度分析" in reference
    assert "仅保留用于渲染历史持久化结果" in reference
    assert "result_format=kkagent_markdown" in reference
    assert "daily_brief/models.py::IssueResult" in reference
    assert "distinct_history_search_count" in reference
    assert "history_checked` 不由模型填写" in reference
    assert "--resume <该 issue 的精确 session_id>" in reference
    assert "禁止使用 `--continue`" in reference
    assert "gms_rt_sdk_search" in reference
    assert "source_evidence_tool_count" in reference


def test_sync_package_idempotent():
    result = subprocess.run(
        [sys.executable, str(SYNC_SCRIPT), str(REPO_ROOT)],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "Version contract OK" in result.stdout


def test_no_legacy_authorized_true_in_payload_docs():
    # Agent-facing docs must never teach the retired authorized=true.
    for doc in PLUGIN_DIR.rglob("*.md"):
        text = doc.read_text(encoding="utf-8")
        # Fold line wraps first, then evaluate per sentence, so historical
        # "was never a security boundary" explanations don't false-positive.
        folded = " ".join(text.split())
        for sentence in re.split(r"[.!?]", folded):
            if "authorized=true" not in sentence:
                continue
            normalized = sentence.lower()
            assert (
                "never a security" in normalized
                or "no longer" in normalized
                or "no `authorized=true`" in normalized
            ), f"{doc}: {sentence.strip()}"


def test_build_agent_package_manifest_shape():
    result = subprocess.run(
        ["python3", str(REPO_ROOT / "tools" / "scripts" / "agent" / "build_package.py"), "--print-manifest"],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
    )
    assert result.returncode == 0, result.stderr
    manifest = json.loads(result.stdout)
    assert manifest["name"] == "gms-remote-test"
    assert manifest["version"] == package_version()
    artifact = manifest["artifacts"]["universal"]
    assert set(artifact) == {"path", "sha256", "size"}
    assert len(artifact["sha256"]) == 64
