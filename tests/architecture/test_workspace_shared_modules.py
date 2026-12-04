"""Workspace pages must load the shared toast before a script can call it.

`notifyUser` in the Redmine/Gerrit workspaces reports through
`window.showDashboardToast`, which only `web/static/js/toast.js` defines. A page
that loads such a script without the module fails at the first notification with
"window.showDashboardToast is not a function", so the dependency is checked here
instead of at runtime.
"""

from __future__ import annotations

from html.parser import HTMLParser
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
TOAST_SRC = "/static/js/toast.js"
_ASSET_ROOTS = {
    "/redmine-agent/assets/": ROOT / "features/redmine/ui",
    "/gerrit-agent/assets/": ROOT / "features/gerrit/ui",
    "/gms-agent/assets/": ROOT / "features/gms/ui",
}


class _Scripts(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.sources: list[str] = []

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        src = attrs.get("src")
        if tag == "script" and src:
            self.sources.append(src.split("?", 1)[0])


def _page_scripts(path: Path) -> list[str]:
    parser = _Scripts()
    parser.feed(path.read_text(encoding="utf-8"))
    return parser.sources


def _asset_path(src: str) -> Path | None:
    for prefix, directory in _ASSET_ROOTS.items():
        if src.startswith(prefix):
            return directory / src[len(prefix):]
    if src.startswith("/static/js/"):
        return ROOT / "web" / src[len("/"):]
    return None


def _calls_shared_toast(src: str) -> bool:
    """True when the script's own text reports through the shared toast."""
    path = _asset_path(src)
    if path is None or not path.is_file():
        return False
    return "showDashboardToast" in path.read_text(encoding="utf-8")


def missing_toast(sources: list[str] | tuple[str, ...]) -> bool:
    """Whether these page scripts call the shared toast without loading it."""
    if TOAST_SRC in sources:
        return False
    return any(_calls_shared_toast(source) for source in sources)


def _pages() -> list[Path]:
    return sorted(path for path in (ROOT / "features").rglob("ui/*.html") if path.is_file())


def test_pages_calling_the_shared_toast_load_it():
    missing = [page.relative_to(ROOT).as_posix() for page in _pages() if missing_toast(_page_scripts(page))]
    assert missing == [], f"pages report through window.showDashboardToast without {TOAST_SRC}: {missing}"


def test_the_rule_sees_the_dependency_it_guards():
    """Positive and negative controls: the check must flag the real failure it exists for."""
    redmine_core = "/redmine-agent/assets/core.js"
    assert _calls_shared_toast(redmine_core), "core.js no longer reports through the shared toast; revisit this rule"
    assert missing_toast([redmine_core]) is True
    assert missing_toast([redmine_core, TOAST_SRC]) is False
    assert missing_toast([]) is False
    # A script with no such call must not require the module.
    assert missing_toast(["/redmine-agent/assets/settings.js"]) is False
