"""Architecture guard: verify internal relative Markdown links under README.md and docs/."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import unquote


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
