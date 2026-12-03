"""Offline Markdown dependency integrity and shared asset order."""
import hashlib
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def test_pinned_markdown_assets_match_manifest():
    root = ROOT / "web/static/vendor/markdown"
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    assert set(manifest) == {"markdown-it@15.0.3", "dompurify@3.4.18", "@highlightjs/cdn-assets@11.12.0"}
    for metadata in manifest.values():
        for name, digest in metadata["files"].items():
            assert hashlib.sha256((root / name).read_bytes()).hexdigest() == digest, name
    for name in ("markdown-it.min.js", "purify.min.js", "highlight.min.js"):
        assert (root / name).stat().st_size > 10000


def test_shared_markdown_dependencies_load_before_consumer():
    for path, consumer in (("web/shell/components/head.html", "shell-personal-knowledge.js"),
                           ("features/redmine/ui/page.html", "redmine-agent/assets/core.js")):
        html = (ROOT / path).read_text(encoding="utf-8")
        renderer = html.index("/static/js/markdown-renderer.js")
        assert renderer < html.index(consumer)
        for name in ("markdown-it.min.js", "purify.min.js", "highlight.min.js"):
            assert html.index("/static/vendor/markdown/" + name) < renderer


def test_markdown_rendering_entrypoints_use_shared_parser():
    consumers = {
        "web/static/js/pages/conversational-agent.js": "GmsMarkdown.render(content, 'agent')",
        "web/static/js/shell/shell-personal-knowledge.js": "GmsMarkdown.mount(preview, text, 'document'",
        "web/static/js/shell/weekly-report.js": "GmsMarkdown.render(d.aiSummary, 'weekly')",
        "features/redmine/ui/core.js": "GmsMarkdown.fragment(text, 'redmine')",
    }
    for path, call in consumers.items():
        assert call in (ROOT / path).read_text(encoding="utf-8"), path
    for root in (ROOT / "web/static/js", ROOT / "features"):
        for path in root.rglob("*.js"):
            if path.name == "markdown-renderer.js" or "vendor" in path.parts or path.name.endswith(".min.js"):
                continue
            content = path.read_text(encoding="utf-8")
            for legacy in ("window.markdownit(", "new markdownit(", "marked.parse(", "new showdown.Converter("):
                assert legacy not in content, (path.relative_to(ROOT), legacy)
