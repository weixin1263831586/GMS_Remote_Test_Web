"""One scrollbar paint contract for every first-party browser document."""
import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
CSS = ROOT / "web/static/css"
ENTRY = CSS / "ui-sizing.css"
GUTTER_OWNERS = {ENTRY, CSS / "ui-foundations.css", CSS / "modal.css"}
VISUAL = re.compile(
    r"::-webkit-scrollbar|::-moz-scrollbar|(?<![\w-])scrollbar-(?:width|color)\s*:",
    re.I,
)
GUTTER = re.compile(r"(?<![\w-])scrollbar-gutter\s*:", re.I)
DYNAMIC_VISUAL = re.compile(
    r"\.style\.(?:scrollbarWidth|scrollbarColor)\s*=|"
    r"""\.setProperty\(\s*["']scrollbar-(?:width|color)["']""",
    re.I,
)
LOCAL_ROOTS = (
    "web/shell/components/head.html",
    "web/templates/architecture.html",
    "features/devices/ui/page.html",
    "features/automation/ui/page.html",
    "features/cluster/ui/page.html",
    "features/gerrit/ui/page.html",
    "features/redmine/ui/page.html",
    "features/redmine/ui/settings.html",
    "features/gms/ui/page.html",
    "features/gms/radar/ui/page.html",
    "features/system/gms_assistant_proxy.py",
    "features/devices/debug/api.py",
    "features/devices/deployment/api.py",
)


def _sources():
    for root in (CSS, ROOT / "web/shell", ROOT / "web/templates",
                 ROOT / "web/static/js", ROOT / "features"):
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path.suffix not in {".css", ".html", ".js", ".py"}:
                continue
            relative = path.relative_to(ROOT)
            if any(part in {"vendor", "tests", "__pycache__"} for part in relative.parts):
                continue
            if path.name.startswith("test_"):
                continue
            yield path


class ScrollbarContractTests(unittest.TestCase):
    def test_only_public_entry_defines_scrollbar_paint_and_visibility(self):
        violations = []
        for path in _sources():
            if path == ENTRY:
                continue
            source = path.read_text(encoding="utf-8")
            for number, line in enumerate(source.splitlines(), 1):
                if VISUAL.search(line) or DYNAMIC_VISUAL.search(line):
                    violations.append(f"{path.relative_to(ROOT)}:{number}: {line.strip()}")
        self.assertEqual(violations, [], "\n".join(violations))

    def test_gutter_policy_belongs_to_public_layout_roles(self):
        violations = []
        for path in _sources():
            if path in GUTTER_OWNERS:
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if GUTTER.search(line):
                    violations.append(f"{path.relative_to(ROOT)}:{number}: {line.strip()}")
        self.assertEqual(violations, [], "\n".join(violations))

    def test_all_local_document_roots_load_the_same_public_entry(self):
        for relative in LOCAL_ROOTS:
            with self.subTest(root=relative):
                self.assertIn("/static/css/ui-sizing.css", (ROOT / relative).read_text(encoding="utf-8"))

    def test_standard_and_documented_exceptions(self):
        source = ENTRY.read_text(encoding="utf-8")
        self.assertRegex(source, r"::-webkit-scrollbar\s*\{\s*width:\s*8px;\s*height:\s*8px;")
        self.assertRegex(source, r"::-webkit-scrollbar-thumb\s*\{\s*background:\s*var\(--border-color\);\s*border-radius:\s*4px;")
        self.assertRegex(source, r"::-webkit-scrollbar-thumb:hover\s*\{\s*background:\s*var\(--text-muted\);")
        self.assertIn("margin-top: var(--ui-table-header-height);", source)
        self.assertRegex(source, r"\.ui-scroll--stable\s*\{\s*scrollbar-gutter:\s*stable;")
        loading = (CSS / "loading-orbit.css").read_text(encoding="utf-8")
        self.assertNotIn("scrollbar-gutter:", loading)
        self.assertNotIn("overflow-y: scroll", loading)
