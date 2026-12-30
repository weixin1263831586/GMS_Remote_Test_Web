"""Architecture guard: verify internal relative Markdown links under README.md and docs/."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import unquote

from features.system.topology_view import EDGE_FONT_SIZE, NODE_FONT_SIZE


REPO_ROOT = Path(__file__).resolve().parents[2]
DOCS_ROOT = REPO_ROOT / "docs"

# Legacy paths migrated to the 8-domain docs taxonomy.
# Active docs must point to the canonical target paths rather than these retired paths.
RETIRED_DOC_PATHS: frozenset[str] = frozenset(
    {
        "docs/automation.md",
        "docs/redmine-daily-brief.md",
        "docs/gms-update-radar.md",
        "docs/gms-update-scanner.md",
        "docs/aoa/user-guide.md",
        "docs/aoa-mechanism-and-architecture.md",
        "docs/integrations/vpn-proxy-panel.md",
        "docs/devices/bootloader-oem-commands.md",
        "docs/usbip/overview.md",
        "docs/usbip/adb-proxy-vs-usbip.md",
        "docs/usbip/firmware-flashing.md",
        "docs/usbip/troubleshooting.md",
        "docs/design/typography.md",
        "docs/ui-sizing.md",
        "docs/ui/purple-tech-modal-style.md",
        "docs/api-deprecations.md",
        "docs/project-manual.md",
        "docs/gms-remote-test-web-briefing-deck.html",
    }
)

_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
_INLINE_CODE_RE = re.compile(r"`[^`]*`")
_SKIP_SCHEMES = ("http://", "https://", "mailto:", "tel:", "data:", "javascript:")


def _iter_active_markdown_files() -> list[Path]:
    files: list[Path] = []
    readme = REPO_ROOT / "README.md"
    if readme.is_file():
        files.append(readme)
    for md_path in sorted(DOCS_ROOT.rglob("*.md")):
        rel = md_path.relative_to(REPO_ROOT).as_posix()
        if rel in RETIRED_DOC_PATHS:
            continue
        files.append(md_path)
    return files


def _iter_relative_link_targets(md_path: Path) -> list[tuple[int, str]]:
    """Return (line_number, raw_target) for Markdown links outside fenced/inline code."""
    results: list[tuple[int, str]] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    for lineno, raw_line in enumerate(md_path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = raw_line.lstrip()
        if not in_fence:
            if stripped.startswith("```") or stripped.startswith("~~~"):
                fence_char = stripped[0]
                fence_len = len(stripped) - len(stripped.lstrip(fence_char))
                in_fence = True
                continue
        else:
            if stripped.startswith(fence_char * fence_len):
                in_fence = False
                continue
            continue

        line_no_code = _INLINE_CODE_RE.sub("", raw_line)
        for match in _LINK_RE.finditer(line_no_code):
            target = match.group(1).strip()
            if not target:
                continue
            # Strip optional Markdown link title: (path "title")
            if target.startswith("<") and ">" in target:
                target = target[1 : target.index(">")].strip()
            else:
                target = target.split()[0].strip()
            if not target or target.startswith("#"):
                continue
            if target.lower().startswith(_SKIP_SCHEMES):
                continue
            results.append((lineno, target))
    return results


def test_internal_markdown_links_exist_and_avoid_retired_paths() -> None:
    broken: list[str] = []
    retired_refs: list[str] = []

    for md_path in _iter_active_markdown_files():
        source_rel = md_path.relative_to(REPO_ROOT).as_posix()
        for lineno, raw_target in _iter_relative_link_targets(md_path):
            clean_target = unquote(raw_target.split("#", 1)[0].split("?", 1)[0]).strip()
            if not clean_target:
                continue
            resolved = (md_path.parent / clean_target).resolve()
            try:
                resolved_rel = resolved.relative_to(REPO_ROOT).as_posix()
            except ValueError:
                broken.append(f"{source_rel}:{lineno} -> {raw_target} (escapes repo root)")
                continue

            if not resolved.exists():
                broken.append(f"{source_rel}:{lineno} -> {raw_target} (missing: {resolved_rel})")
            elif resolved_rel in RETIRED_DOC_PATHS:
                retired_refs.append(
                    f"{source_rel}:{lineno} -> {raw_target} (points to retired path: {resolved_rel})"
                )

    assert not broken, "Broken internal documentation links found:\n" + "\n".join(broken)
    assert not retired_refs, (
        "Active documentation links still reference retired paths:\n" + "\n".join(retired_refs)
    )


def test_topology_documented_font_sizes_match_rendering_constants():
    development = (REPO_ROOT / "docs/development.md").read_text(encoding="utf-8")
    overview = (REPO_ROOT / "docs/architecture/overview.md").read_text(encoding="utf-8")
    assert f"节点统一 {NODE_FONT_SIZE} px" in development
    assert f"连线标签统一 {EDGE_FONT_SIZE} px" in development
    assert f"统一 {NODE_FONT_SIZE}px 节点字体" in overview
    assert f"{EDGE_FONT_SIZE}px 箭头标签" in overview


def test_production_guide_distinguishes_python_entry_and_systemd_cli():
    app = (REPO_ROOT / "app.py").read_text(encoding="utf-8")
    install = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")
    restart = (REPO_ROOT / "restart_services.sh").read_text(encoding="utf-8")
    guide = (REPO_ROOT / "docs/deployment/production.md").read_text(encoding="utf-8")

    app_limit = re.search(r"limit_concurrency\s*=\s*(\d+)", app)
    cli_limit = re.search(r"--limit-concurrency\s+(\d+)", install)
    assert app_limit and cli_limit
    assert f"的 {app_limit.group(1)}" in guide
    assert f"--limit-concurrency {cli_limit.group(1)}" in guide
    assert f"--limit-concurrency {cli_limit.group(1)}" in restart
    assert "access_log=settings.environment != 'production'" in app
    assert "--access-log" in install and "--access-log" in restart
    assert "显式开启访问日志" in guide


def test_production_package_guide_distinguishes_compiled_and_source_distribution():
    install = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")
    guide = (REPO_ROOT / "docs/deployment/production.md").read_text(encoding="utf-8")
    compiled_guide = (REPO_ROOT / "docs/deployment/compiled-independent-install.md").read_text(encoding="utf-8")
    launcher = (REPO_ROOT / "scripts/release/install_from_github.sh").read_text(encoding="utf-8")
    assert "scripts/release/build_binary_release.py" in install
    assert "scripts/release/build_binary_release.py" in guide
    assert "scripts/release/verify_binary_tree.py" in guide
    assert "GMS_ALLOW_SOURCE_PACKAGE" in install and "GMS_ALLOW_SOURCE_PACKAGE=true" in guide
    assert '--) shift; installer_args=("$@"); break' in launcher
    assert "bash gms-install.sh -- --no-admin-prompt" in compiled_guide


_WORKFLOW_FIRST_PARTY_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])("
    r"(?:features|foundation|bootstrap|tests|scripts|tools|worker|agent)/"
    r"[A-Za-z0-9_./-]+\.(?:py|sh)"
    r")(?![A-Za-z0-9_./-])"
)


def test_github_workflows_reference_existing_first_party_paths() -> None:
    workflows_dir = REPO_ROOT / ".github" / "workflows"
    if not workflows_dir.is_dir():
        return
    missing: list[str] = []
    for wf in sorted(workflows_dir.glob("*.yml")):
        rel = wf.relative_to(REPO_ROOT).as_posix()
        for lineno, line in enumerate(wf.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = line.lstrip()
            if stripped.startswith("#"):
                continue
            for match in _WORKFLOW_FIRST_PARTY_PATH_RE.finditer(line):
                target = match.group(1)
                if not (REPO_ROOT / target).exists():
                    missing.append(f"{rel}:{lineno} -> {target}")
    assert not missing, "GitHub workflows reference missing first-party paths:\n" + "\n".join(missing)


_RETIRED_MODULE_PATHS: tuple[str, ...] = (
    "foundation.config_paths",
    "foundation.runtime_env",
    "foundation.timestamps",
    "foundation.error_model",
    "foundation.cache",
    "foundation.database",
    "foundation.outbound",
    "foundation.processes",
    "foundation.ssh_connection",
    "foundation.ssh_executor",
    "foundation.task_registry",
    "foundation.task_execution",
    "foundation.task_mirror",
    "foundation.artifact_commit",
    "foundation.device_claims",
    "foundation.remote_execution",
    "foundation.redaction",
    "foundation.system_event_port",
    "foundation.document_progress",
    "foundation.uploads",
    "features.diagnosis",
    "features/retrieval",
    "features/diagnosis",
)

_ACTIVE_GUIDANCE_DOCS: tuple[str, ...] = (
    "AGENTS.md",
    "docs/architecture/overview.md",
    "docs/deployment/runtime-data-layout.md",
    "docs/architecture/unified-diagnosis.md",
    "docs/architecture/pdf-document-parser.md",
    "docs/features/automation.md",
    "docs/reference/project-manual.md",
    "foundation/retrieval/README.md",
)


def test_active_docs_avoid_retired_module_paths() -> None:
    stale: list[str] = []
    for rel in _ACTIVE_GUIDANCE_DOCS:
        path = REPO_ROOT / rel
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        for retired in _RETIRED_MODULE_PATHS:
            if retired in text:
                stale.append(f"{rel}: still references retired module path '{retired}'")
    assert not stale, "Active guidance docs reference retired module paths:\n" + "\n".join(stale)
