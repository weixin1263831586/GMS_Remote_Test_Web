"""Verify shared script dependencies in the documents served by the Controller."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from urllib.parse import urlsplit

from fastapi.testclient import TestClient

from bootstrap.application import create_app


_WORKSPACES = (
    "/", "/cluster", "/automation", "/devices-console",
    "/gerrit-dashboard", "/gms-update-center", "/gms-update-radar",
    "/redmine-agent", "/redmine-agent?settings=1", "/redmine-agent?analysis_view=1",
    "/gms-assistant/",
)
_PROVIDERS = {
    "GmsApi": "/static/js/browser-session.js",
    "gmsCreateRequestScope": "/static/js/browser-session.js",
    "gmsStartPolling": "/static/js/browser-session.js",
    "GmsEmbeddedWorkspace": "/static/js/embedded-workspace.js",
    "GmsResources": "/static/js/embedded-ui/resource-registry.js",
    "GmsMarkdown": "/static/js/markdown-renderer.js",
    "ModalLifecycle": "/static/js/modal-lifecycle.js",
    "createWorkspaceNotifier": "/static/js/toast.js",
    "showDashboardToast": "/static/js/toast.js",
}
_USAGES = re.compile(r"\bwindow\.(" + "|".join(_PROVIDERS) + r")\s*[.(]")


class _Scripts(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.sources: list[str] = []
        self.unordered: set[str] = set()
        self.deferred: set[str] = set()

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        src = attrs.get("src")
        if tag == "script" and src and src.startswith("/") and not src.startswith("//"):
            path = urlsplit(src).path
            self.sources.append(path)
            if "async" in attrs:
                self.unordered.add(path)
            if "defer" in attrs or attrs.get("type") == "module":
                self.deferred.add(path)


def _dependency_violations(scripts: _Scripts, modules: dict[str, str], *, dashboard: bool = True) -> list[str]:
    seen = set()
    violations = []
    ordered = [path for path in scripts.sources if path not in scripts.deferred]
    ordered.extend(path for path in scripts.sources if path in scripts.deferred)
    for path in ordered:
        if path in seen:
            violations.append(f"duplicate script {path}")
        for symbol in dict.fromkeys(_USAGES.findall(modules.get(path, ""))):
            # The Redmine reader/settings documents share definitions whose
            # dashboard branches are never activated in those documents.
            if not dashboard and symbol == "GmsEmbeddedWorkspace" and path.startswith("/redmine-agent/assets/"):
                continue
            # browser-session.js boots before resource-registry.js and checks
            # ``if (window.GmsResources?.document)`` with a timer fallback.
            if symbol == "GmsResources" and path == _PROVIDERS["GmsApi"]:
                continue
            provider = _PROVIDERS[symbol]
            if provider != path and (provider not in seen or provider in scripts.unordered):
                violations.append(f"{path} requires {provider} for window.{symbol}")
        seen.add(path)
    return violations


def test_workspace_documents_have_ordered_shared_dependencies():
    modules = {}
    failures = {}
    client = TestClient(create_app())
    for route in _WORKSPACES:
        response = client.get(route)
        assert response.status_code == 200, route
        scripts = _Scripts()
        scripts.feed(response.text)
        assert scripts.sources.count(_PROVIDERS["GmsApi"]) == 1, route
        for path in scripts.sources:
            if path in modules or path.startswith("/static/vendor/"):
                continue
            asset = client.get(path)
            assert asset.status_code == 200, (route, path)
            assert "javascript" in asset.headers.get("Content-Type", ""), (route, path)
            modules[path] = asset.text
        dashboard = route not in {"/redmine-agent?settings=1", "/redmine-agent?analysis_view=1"}
        violations = _dependency_violations(scripts, modules, dashboard=dashboard)
        if violations:
            failures[route] = violations
    assert not failures, "\n".join(f"{route} {problems}" for route, problems in failures.items())


def test_dependency_check_detects_missing_late_and_duplicate_providers():
    consumer = "/workspace/view.js"
    provider = _PROVIDERS["showDashboardToast"]
    modules = {consumer: "window.showDashboardToast('title', 'message');"}
    scripts = _Scripts()
    scripts.sources = [consumer, provider]
    assert _dependency_violations(scripts, modules) == [f"{consumer} requires {provider} for window.showDashboardToast"]
    scripts.sources = [provider, consumer]
    assert _dependency_violations(scripts, modules) == []
    scripts.sources.append(provider)
    assert _dependency_violations(scripts, modules) == [f"duplicate script {provider}"]
