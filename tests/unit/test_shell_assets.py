"""The bundled Shell keeps dependency order and normal static HTTP semantics."""

import hashlib
import os
import re
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from jinja2 import FileSystemLoader
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.templating import Jinja2Templates
from starlette.testclient import TestClient

from bootstrap.shell_assets import RUNTIME_PATH, STYLES_PATH, ShellAsset, ShellStaticFiles
from bootstrap.shell_templates import (
    STATIC_SHELL_FRAGMENT,
    create_shell_templates,
    render_static_shell_fragment,
)
from foundation.web.browser_assets import StaticAssetVersioner


ROOT = Path(__file__).resolve().parents[2]


class ScriptSources(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.sources = []
        self.styles = []
        self.bundled_styles = []
        self.runtime_scripts = []
        self.feed(source)

    def handle_starttag(self, tag, attributes):
        attributes = dict(attributes)
        if tag == "script" and "src" in attributes:
            self.sources.append(attributes["src"])
            if "data-shell-runtime" in attributes:
                self.runtime_scripts.append(attributes["src"])
        if tag == "link" and attributes.get("rel") == "stylesheet":
            self.styles.append(attributes["href"])
            if "data-shell-styles" in attributes:
                self.bundled_styles.append(attributes["href"])


def runtime_fixture(tmp_path, *, production=False, between=""):
    directory = tmp_path / "shell"
    directory.mkdir()
    static = tmp_path / "static/js/shell"
    static.mkdir(parents=True)
    (static / "shell-first.js").write_text("let value = 1 // trailing comment")
    (static / "shell-second.js").write_text("window.result = value + 2;")
    (directory / "shell.html").write_text(
        '<script src="/static/js/before.js" defer></script>\n'
        '<script src="/static/js/shell/shell-first.js?v=old" defer data-shell-runtime></script>\n'
        + between +
        '<script src="/static/js/shell/shell-second.js" defer data-shell-runtime></script>\n'
        '<script src="/static/js/after.js" defer></script>{{ owner }}'
    )
    return create_shell_templates(directory, production=production), static


def test_real_shell_replaces_only_consecutive_runtime_scripts():
    templates = create_shell_templates(ROOT / "web/shell", production=True)
    source = templates.env.loader.get_source(templates.env, "shell.html")[0]
    originals = create_shell_templates(ROOT / "web/shell", production=True, bundle_assets=False)
    old_source = originals.env.loader.get_source(originals.env, "shell.html")[0]
    old_markup = ScriptSources(old_source)
    old_scripts = old_markup.sources
    new_scripts = ScriptSources(source).sources
    start = next(index for index, src in enumerate(old_scripts) if "/shell-client-identity.js" in src)
    end = next(index for index, src in enumerate(old_scripts) if "/shell-main.js" in src) + 1
    asset = templates.runtime_bundle.asset
    assert old_scripts[start:end] == old_markup.runtime_scripts
    # 非 bundle 资源保持原始路径，但 ?v= 统一被 StaticAssetVersioner 重写为
    # 内容摘要（旧手工日期标签不再参与），因此断言仅比较 path 部分。
    expected_paths = [src.split("?")[0] for src in old_scripts]
    expected_paths[start:end] = [f"/static/{RUNTIME_PATH}"]  # bundle 合并为一条
    actual_paths = [src.split("?")[0] for src in new_scripts]
    assert actual_paths == expected_paths
    # Shared terminal helper belongs outside the Shell-only bundle, but must
    # execute before the bundled workspace and the route-command terminal.
    helper = "/static/js/terminal-runtime.js"
    assert actual_paths.count(helper) == 1
    assert actual_paths.index(helper) < actual_paths.index(f"/static/{RUNTIME_PATH}")
    assert actual_paths.index(helper) < actual_paths.index("/static/js/shell/shell-terminal.js")
    assert all(path.name != "terminal-runtime.js" for path, *_ in asset.sources)
    serial = (ROOT / "features/devices/ui/page.html").read_text(encoding="utf-8")
    serial_scripts = ScriptSources(StaticAssetVersioner(ROOT / "web/static").rewrite(serial)).sources
    serial_helper = next(src for src in serial_scripts if src.split("?")[0] == helper)
    shell_helper = next(src for src in new_scripts if src.split("?")[0] == helper)
    assert serial_helper == shell_helper
    assert serial_scripts.index(serial_helper) < next(
        i for i, src in enumerate(serial_scripts) if src.startswith("/devices-console/page.js")
    )
    assert len(new_scripts) == len(old_scripts) - (end - start - 1)
    # 所有 URL 的 ?v= 均为 12 位内容摘要（手工日期标签已消灭）。
    versioner = StaticAssetVersioner(ROOT / "web/static")
    for src in new_scripts:
        url, version = src.rsplit("?v=", 1)
        assert re.fullmatch(r"[0-9a-f]{12}|[0-9a-f]{64}", version), src
        if url == f"/static/{RUNTIME_PATH}":
            assert version == asset.digest
        else:
            assert version == versioner.digest(url), src
    assert [path.name for path, *_ in asset.sources] == [Path(src.split("?")[0]).name for src in old_scripts[start:end]]
    assert asset.digest == hashlib.sha256(asset.content).hexdigest()
    old_styles = ScriptSources(old_source).styles
    new_styles = ScriptSources(source).styles
    styles = templates.style_bundle.asset
    bundled = ScriptSources(old_source).bundled_styles
    start = old_styles.index(bundled[0])
    assert old_styles[start:start + len(bundled)] == bundled
    # 样式同样只比较路径（?v= 已由 StaticAssetVersioner 统一改为内容摘要）。
    expected_style_paths = [href.split("?")[0] for href in old_styles]
    expected_style_paths[start:start + len(bundled)] = [f"/static/{STYLES_PATH}"]
    assert [href.split("?")[0] for href in new_styles] == expected_style_paths
    assert b"@import" not in styles.content
    assert {"common.css", "common-components.css", "common-layout.css", "common-page.css",
            "form-controls.css"} <= {path.name for path, *_ in styles.sources}


def test_cached_asset_preserves_get_head_etag_and_other_static_files(tmp_path):
    templates, static = runtime_fixture(tmp_path, production=True)
    (static / "other.js").write_text("other")
    asset = templates.runtime_bundle.asset
    assert b"// trailing comment\n;\n// Source:" in asset.content
    app = Starlette(routes=[Mount("/", app=ShellStaticFiles(
        directory=tmp_path / "static", runtime_bundle=templates.runtime_bundle,
    ))])
    with TestClient(app) as client:
        first = client.get(f"/{RUNTIME_PATH}")
        assert first.status_code == 200
        assert first.content == asset.content
        assert first.headers["content-type"].startswith("text/javascript")
        with patch.object(ShellAsset, "is_current", side_effect=AssertionError("request checked source files")), \
                patch.object(Path, "read_text", side_effect=AssertionError("request read source files")):
            html = templates.env.get_template("shell.html").render(owner="alice")
            assert html.endswith("alice")
            head = client.head(f"/{RUNTIME_PATH}")
            assert head.status_code == 200 and head.content == b""
            assert head.headers["content-length"] == str(len(asset.content))
            unchanged = client.get(f"/{RUNTIME_PATH}", headers={"If-None-Match": f'W/{first.headers["etag"]}'})
            assert unchanged.status_code == 304 and unchanged.content == b""
            assert unchanged.headers["etag"] == first.headers["etag"]
        assert client.post(f"/{RUNTIME_PATH}").status_code == 405
        assert client.get("/js/shell/other.js").text == "other"


def test_development_script_edits_refresh_content_and_version(tmp_path):
    templates, static = runtime_fixture(tmp_path)
    first = templates.env.get_template("shell.html").render(owner="alice")
    original = templates.runtime_bundle.asset
    (static / "shell-second.js").write_text("window.result = value + 100;")
    second = templates.env.get_template("shell.html").render(owner="bob")
    updated = templates.runtime_bundle.asset
    assert original.digest != updated.digest
    assert original.digest in first and updated.digest in second
    assert b"value + 100" in updated.content
    assert second.endswith("bob")


def test_runtime_scripts_cannot_move_across_another_dependency(tmp_path):
    with pytest.raises(ValueError, match="consecutive"):
        runtime_fixture(tmp_path, between='<script src="/static/js/dependency.js" defer></script>')


def test_static_asset_urls_are_versioned_by_content_digest(tmp_path):
    from foundation.web.browser_assets import StaticAssetVersioner

    static = tmp_path / "static"
    (static / "js").mkdir(parents=True)
    (static / "js" / "widget.js").write_text("window.w = 1;")
    page = tmp_path / "page.html"
    page.write_text(
        '<script src="/static/js/widget.js?v=20260101-old" defer></script>\n'
        '<script src="/static/js/missing.js?v=old" defer></script>\n'
    )
    versioner = StaticAssetVersioner(static)
    rewritten = versioner.rewrite(page.read_text())

    # 已存在的资源：手工日期标签被内容摘要替换。
    match = re.search(r'widget\.js\?v=([0-9a-f]{12})', rewritten)
    assert match, rewritten
    # 文件缺失的资源保持原样（不做失败即崩）。
    assert "missing.js?v=old" in rewritten

    # 内容变化 → 摘要变化（浏览器缓存自动失效，无需人工 bump ?v=）。
    (static / "js" / "widget.js").write_text("window.w = 2;")
    assert versioner.rewrite(page.read_text()) != rewritten

    # 开发模式判定：文件再次变动后 is_current 必须为 False，触发模板刷新。
    # （stat 检查依赖 size/mtime，用不同长度内容避免 fs 时间戳粒度问题。）
    assert versioner.is_current()
    (static / "js" / "widget.js").write_text("window.w = 333;")
    assert not versioner.is_current()


def test_stylesheet_digest_covers_its_import_closure(tmp_path):
    static = tmp_path / "static"
    (static / "css" / "bundle").mkdir(parents=True)
    entry = static / "css" / "typography.css"
    entry.write_text('@import url("/static/css/bundle/roles.css?v=old");\n:root { --a: 1; }\n')
    (static / "css" / "bundle" / "roles.css").write_text("button { font-size: 12px; }\n")
    versioner = StaticAssetVersioner(static)

    # The entry's digest follows a chunk edit: a cached entry URL can never pin
    # stale rules from an @import target.
    before = versioner.digest("/static/css/typography.css")
    (static / "css" / "bundle" / "roles.css").write_text("button { font-size: 13px; }\n")
    after = versioner.digest("/static/css/typography.css")
    assert after != before

    # Tokens inside @import lines are ignored, so re-versioning the entry (which
    # rewrites the chunk tag inside the entry file) does not change its digest.
    entry.write_text(versioner.rewrite(entry.read_text()))
    assert versioner.digest("/static/css/typography.css") == after
    assert versioner.is_current()

    # url() references inside stylesheets are versioned too; a missing target
    # keeps the original URL instead of failing the response.
    sheet = 'a { background: url("/static/icons/ok.svg?v=20260101-old"); }\nb { mask: url(/static/icons/missing.svg) }'
    (static / "icons").mkdir()
    (static / "icons" / "ok.svg").write_text("<svg/>")
    out = versioner.rewrite(sheet)
    assert re.search(r'ok\.svg\?v=[0-9a-f]{12}', out), out
    assert "url(/static/icons/missing.svg)" in out


def test_missing_import_target_keeps_the_entry_unversioned(tmp_path):
    static = tmp_path / "static"
    (static / "css").mkdir(parents=True)
    (static / "css" / "entry.css").write_text('@import url("/static/css/gone.css");\n')
    versioner = StaticAssetVersioner(static)
    assert versioner.digest("/static/css/entry.css") is None
    page = '<link rel="stylesheet" href="/static/css/entry.css?v=keep">'
    assert versioner.rewrite(page) == page


def test_api_only_application_does_not_require_shell_files(tmp_path):
    templates = create_shell_templates(tmp_path / "shell", production=True)
    assert templates.runtime_bundle is None


def style_fixture(tmp_path, *, imports='@import url("/static/css/part.css?v=old");', production=False):
    directory = tmp_path / "shell"
    directory.mkdir()
    static = tmp_path / "static/css"
    static.mkdir(parents=True)
    (static / "common.css").write_text(imports + '\n.main { background: url("icon.svg"); }')
    (static / "part.css").write_text(".part { color: blue; }")
    (static / "tail.css").write_text(".tail { color: green; }")
    (directory / "shell.html").write_text(
        '<link rel="stylesheet" href="/static/css/common.css?v=old" data-shell-styles>\n'
        '<link rel="stylesheet" href="/static/css/tail.css" data-shell-styles>\n'
        '<link rel="stylesheet" href="/static/vendor/other.css">'
    )
    return create_shell_templates(directory, production=production), static


def test_styles_preserve_import_cascade_relative_urls_and_cached_http(tmp_path):
    templates, _ = style_fixture(tmp_path, production=True)
    asset = templates.style_bundle.asset
    assert asset.content.index(b".part") < asset.content.index(b".main") < asset.content.index(b".tail")
    assert b'url("icon.svg")' in asset.content
    assert b"@import" not in asset.content
    html = templates.env.get_template("shell.html").render()
    assert html.count('rel="stylesheet"') == 2
    assert html.index(STYLES_PATH) < html.index("/static/vendor/other.css")
    app = Starlette(routes=[Mount("/", app=ShellStaticFiles(
        directory=tmp_path / "static", style_bundle=templates.style_bundle,
    ))])
    with TestClient(app) as client:
        with patch.object(ShellAsset, "is_current", side_effect=AssertionError("request checked styles")), \
                patch.object(Path, "read_text", side_effect=AssertionError("request read styles")):
            html = templates.env.get_template("shell.html").render()
            response = client.get(f"/{STYLES_PATH}")
        assert response.content == asset.content
        assert response.headers["content-type"].startswith("text/css")
        assert client.head(f"/{STYLES_PATH}").headers["content-length"] == str(len(asset.content))
        assert client.get(f"/{STYLES_PATH}", headers={"If-None-Match": response.headers["etag"]}).status_code == 304


def test_canonical_nested_typography_imports_bundle_in_production(tmp_path):
    _, static = style_fixture(tmp_path, imports="", production=False)
    (static / "typography").mkdir()
    (static / "typography/part.css").write_text(".role { font-size: 13px; }")
    (static / "common.css").write_text(
        '@import url("/static/css/typography/part.css?v=canonical");\n'
        '.main { background: url("icon.svg"); }'
    )
    # Build after the nested dependency exists, as in the real repository.
    templates = create_shell_templates(tmp_path / "shell", production=True)
    asset = templates.style_bundle.asset
    assert asset is not None
    assert b".role { font-size: 13px; }" in asset.content
    assert b"@import" not in asset.content
    assert any(path.as_posix().endswith("/typography/part.css") for path, *_ in asset.sources)


def test_development_import_edit_refreshes_style_version(tmp_path):
    templates, static = style_fixture(tmp_path)
    first = templates.env.get_template("shell.html").render()
    original = templates.style_bundle.asset
    (static / "part.css").write_text(".part { color: orange; }")
    second = templates.env.get_template("shell.html").render()
    updated = templates.style_bundle.asset
    assert original.digest != updated.digest
    assert original.digest in first and updated.digest in second
    assert b"color: orange" in updated.content


@pytest.mark.parametrize("imports", [
    '@import url("/static/css/part.css") screen;',
    '@import url("/static/css/part.css") layer(example);',
    '@import url("https://example.test/theme.css");',
    '@media screen { @import url("/static/css/part.css"); }',
    '/* @import url("/static/css/part.css"); */',
    '@namespace example url("http://example.test");',
])
def test_scoped_external_or_commented_imports_keep_browser_semantics(tmp_path, imports):
    templates, _ = style_fixture(tmp_path, imports=imports)
    assert templates.style_bundle.asset is None
    assert STYLES_PATH not in templates.env.get_template("shell.html").render()


def test_standalone_and_shell_use_same_content_version_for_shared_script():
    from foundation.web.browser_assets import version_browser_assets

    shared = '<script src="/static/js/browser-session.js?v=old-workspace"></script>'
    expected = hashlib.sha256((ROOT / "web/static/js/browser-session.js").read_bytes()).hexdigest()[:12]
    templates = create_shell_templates(ROOT / "web/shell", production=True)
    shell = templates.env.loader.get_source(templates.env, "shell.html")[0]
    assert f"/static/js/browser-session.js?v={expected}" in version_browser_assets(shared)
    assert f"/static/js/browser-session.js?v={expected}" in shell


def test_css_response_versions_imports_without_source_tags(tmp_path):
    from starlette.applications import Starlette
    from starlette.testclient import TestClient
    static = tmp_path / "static"
    (static / "css").mkdir(parents=True)
    (static / "css/entry.css").write_text('@import url("/static/css/part.css");')
    part = static / "css/part.css"
    part.write_text("a { color: red; }")
    app = Starlette()
    app.mount("/static", ShellStaticFiles(directory=static))
    with TestClient(app) as client:
        first = client.get("/static/css/entry.css")
        assert first.status_code == 200
        assert "/static/css/part.css?v=" in first.text
        assert client.get("/static/css/entry.css", headers={"If-None-Match": first.headers["etag"]}).status_code == 304
        assert client.head("/static/css/entry.css").headers["content-length"] == str(len(first.content))
        part.write_text("a { color: tan; }")
        second = client.get("/static/css/entry.css", headers={"If-None-Match": first.headers["etag"]})
        assert second.status_code == 200
        assert second.content != first.content
        assert second.headers["etag"] != first.headers["etag"]


def test_frozen_asset_registry_reuses_digest_until_restart(tmp_path):
    (tmp_path / "js").mkdir()
    asset = tmp_path / "js/test.js"
    asset.write_text("one")
    versioner = StaticAssetVersioner(tmp_path, frozen=True)
    before = versioner.digest("/static/js/test.js")
    asset.write_text("two")
    assert versioner.digest("/static/js/test.js") == before
    assert StaticAssetVersioner(tmp_path, frozen=True).digest("/static/js/test.js") != before


def test_asset_digest_includes_referenced_image(tmp_path):
    (tmp_path / "css").mkdir()
    (tmp_path / "icons").mkdir()
    image = tmp_path / "icons/icon.svg"
    image.write_text("<svg>one</svg>")
    (tmp_path / "css/style.css").write_text('a { background: url("/static/icons/icon.svg"); }')
    versioner = StaticAssetVersioner(tmp_path)
    before = versioner.digest("/static/css/style.css")
    image.write_text("<svg>two</svg>")
    assert versioner.digest("/static/css/style.css") != before
    assert "/static/icons/icon.svg?v=" in versioner.rewrite('<img src="/static/icons/icon.svg">')



def test_business_asset_urls_share_version_mapping_and_response():
    from types import SimpleNamespace

    from foundation.web.browser_assets import business_asset_response

    versioner = StaticAssetVersioner(ROOT / "web/static")
    for url in (
        "/automation/page.js", "/cluster/page.js", "/devices-console/page.js",
        "/gerrit-dashboard/page.js", "/gms-update-center/page.js",
        "/gms-update-radar/page.js", "/redmine-agent/assets/page.js",
    ):
        response = business_asset_response(url, "application/javascript")
        digest = hashlib.sha256(response.body).hexdigest()
        token = versioner.digest(url)
        assert token
        assert versioner.rewrite(f'<script src="{url}"></script>') == (
            f'<script src="{url}?v={token}"></script>'
        )
        assert response.headers["etag"] == f'"{digest}"'
        assert "private" in response.headers["cache-control"]
        assert "no-cache" in response.headers["cache-control"]
        assert response.headers["x-content-type-options"] == "nosniff"
        versioned_req = SimpleNamespace(query_params={"v": token}, headers={})
        versioned_resp = business_asset_response(url, "application/javascript", request=versioned_req)
        assert "immutable" in versioned_resp.headers["cache-control"]
        not_modified_req = SimpleNamespace(
            query_params={}, headers={"if-none-match": f'W/"{digest}"'}
        )
        not_modified = business_asset_response(url, "application/javascript", request=not_modified_req)
        assert not_modified.status_code == 304


def test_business_asset_digest_changes_after_content_update(tmp_path):
    static = tmp_path / "web/static"
    static.mkdir(parents=True)
    asset = tmp_path / "features/automation/ui/page.js"
    asset.parent.mkdir(parents=True)
    asset.write_text("one")
    url = "/automation/page.js"
    before = StaticAssetVersioner(static, frozen=True).digest(url)
    asset.write_text("two")
    assert StaticAssetVersioner(static, frozen=True).digest(url) != before



def test_browser_deployment_generation_is_content_derived(tmp_path):
    from foundation.web.browser_assets import browser_deployment_generation

    asset = tmp_path / "web/static/js/runtime.js"
    asset.parent.mkdir(parents=True)
    asset.write_text("before")
    before = browser_deployment_generation(tmp_path)
    assert browser_deployment_generation(tmp_path) == before
    asset.write_text("after")
    assert browser_deployment_generation(tmp_path) != before
    asset.write_text("before")
    icon = tmp_path / "web/static/icons/favicons/runtime.svg"
    icon.parent.mkdir(parents=True)
    icon.write_text("runtime data")
    assert browser_deployment_generation(tmp_path) == before


_INCLUDE_RE = re.compile(r"{%\s*include\s+(['\"])([^'\"]+)\1\s*%}")


class _UnflattenedStaticFragmentLoader(FileSystemLoader):
    """Expand static Shell fragments individually without flattening shell.html."""

    def get_source(self, environment, template):
        source, filename, uptodate = super().get_source(environment, template)
        if source.startswith(STATIC_SHELL_FRAGMENT):
            if not environment.keep_trailing_newline:
                source = re.sub(r"(?:\r\n|\r|\n)\Z", "", source)
            expanded = _INCLUDE_RE.sub(
                lambda match: super(_UnflattenedStaticFragmentLoader, self).get_source(environment, match.group(2))[0],
                source,
            )
            return render_static_shell_fragment(expanded, template), filename, uptodate
        return source, filename, uptodate


def _template_context(owner="alice", hostname="first.test"):
    return {
        "config": {"ubuntu_user": owner, "ubuntu_host": hostname},
        "initial_title": f"{owner}'s page",
        "local_worker_id": f"worker-{owner}",
        "request": SimpleNamespace(url=SimpleNamespace(scheme="https", netloc=hostname)),
    }


def test_real_shell_matches_standard_jinja_and_keeps_each_request_context():
    directory = ROOT / "web/shell"
    standard = Jinja2Templates(directory=directory).env
    standard.loader = _UnflattenedStaticFragmentLoader(directory)
    optimized = create_shell_templates(directory, production=True, bundle_assets=False).env
    assert optimized.loader.flattened_entry
    for owner, hostname in [("alice", "first.test"), ("<bob>", "second.test")]:
        values = _template_context(owner, hostname)
        assert optimized.get_template("shell.html").render(values) == standard.get_template("shell.html").render(values)
    with patch.object(optimized.loader, "get_source", side_effect=AssertionError("request read templates")), \
            patch.object(optimized, "compile", side_effect=AssertionError("request compiled templates")):
        first = optimized.get_template("shell.html").render(_template_context("alice"))
        second = optimized.get_template("shell.html").render(_template_context("bob", "second.test"))
    assert "worker-alice" in first and "worker-bob" not in first
    assert "worker-bob" in second and "worker-alice" not in second


def test_development_reload_tracks_nested_fragment_changes(tmp_path):
    (tmp_path / "shell.html").write_text("{% include 'outer.html' %}")
    (tmp_path / "outer.html").write_text("{% include 'inner.html' %}")
    inner = tmp_path / "inner.html"
    inner.write_text("before {{ owner }}")
    templates = create_shell_templates(tmp_path)
    assert templates.env.get_template("shell.html").render(owner="alice") == "before alice"
    timestamp = inner.stat().st_mtime
    inner.write_text("after {{ owner }}")
    os.utime(inner, (timestamp + 2, timestamp + 2))
    assert templates.env.get_template("shell.html").render(owner="bob") == "after bob"


@pytest.mark.parametrize("entry,fragment", [
    ("{% set owner = 'parent' %}{% include 'fragment.html' %}{{ owner }}", "{% set owner = 'child' %}{{ owner }}"),
    ("{% include 'fragment.html' without context %}", "{{ owner|default('anonymous') }}"),
    ("{% include 'fragment.html' %}", "{% for item in items %}{{ item }}{% endfor %}"),
    ("before {%- include 'fragment.html' -%} after", " fragment "),
    ("{% include 'absent.html' ignore missing %}ready", "unused"),
])
def test_scoped_templates_keep_normal_jinja_semantics(tmp_path, entry, fragment):
    (tmp_path / "shell.html").write_text(entry)
    (tmp_path / "fragment.html").write_text(fragment)
    standard = Jinja2Templates(directory=tmp_path).env
    optimized = create_shell_templates(tmp_path, production=True).env
    values = {"owner": "request", "items": ["a", "b"]}
    assert optimized.get_template("shell.html").render(values) == standard.get_template("shell.html").render(values)


def test_scoped_includes_are_also_compiled_before_requests(tmp_path):
    (tmp_path / "shell.html").write_text("{% include 'fragment.html' %}")
    (tmp_path / "fragment.html").write_text("{% for item in items %}{{ item }}{% endfor %}")
    environment = create_shell_templates(tmp_path, production=True).env
    with patch.object(environment, "compile", side_effect=AssertionError("late compilation")):
        assert environment.get_template("shell.html").render(items=["ready"]) == "ready"


@pytest.mark.parametrize("keep_newline", [True, False])
def test_composition_preserves_include_trailing_newlines(tmp_path, keep_newline):
    from bootstrap.shell_templates import ShellTemplateLoader

    (tmp_path / "shell.html").write_text("start\n{% include 'fragment.html' %}\nend\n")
    (tmp_path / "fragment.html").write_text("{% include 'inner.html' %}\n\n")
    (tmp_path / "inner.html").write_text("fragment\n")
    standard = Jinja2Templates(directory=tmp_path).env
    optimized = Jinja2Templates(directory=tmp_path).env
    standard.keep_trailing_newline = optimized.keep_trailing_newline = keep_newline
    optimized.loader = ShellTemplateLoader(tmp_path)
    assert optimized.get_template("shell.html").render() == standard.get_template("shell.html").render()


@pytest.mark.parametrize("tail", ["", "\n<section>other</section>\n"])
@pytest.mark.parametrize("keep_newline", [True, False])
def test_literal_burn_component_keeps_shell_flattened_and_request_independent(tmp_path, tail, keep_newline):
    from bootstrap.shell_templates import ShellTemplateLoader

    (tmp_path / "shell.html").write_text("{{ owner }}{% include 'burn.html' %}" + tail)
    (tmp_path / "burn.html").write_text(
        "<!-- shell-static -->\n{% for kind in ['firmware','gsi'] %}\n"
        '<div id="{{ kind }}-modal">{% include \'frame.html\' %}</div>\n{% endfor %}\n'
    )
    (tmp_path / "frame.html").write_text("<span>frame</span>\n")
    standard = Jinja2Templates(directory=tmp_path).env
    optimized = Jinja2Templates(directory=tmp_path).env
    standard.keep_trailing_newline = optimized.keep_trailing_newline = keep_newline
    optimized.loader = ShellTemplateLoader(tmp_path)
    for owner in ("alice", "<bob>"):
        assert optimized.get_template("shell.html").render(owner=owner) == standard.get_template("shell.html").render(owner=owner)
    assert optimized.loader.flattened_entry


def test_static_shell_component_cannot_freeze_request_values(tmp_path):
    from jinja2 import TemplateSyntaxError

    (tmp_path / "shell.html").write_text("{% include 'burn.html' %}")
    (tmp_path / "burn.html").write_text("<!-- shell-static -->{{ request }}")
    with pytest.raises(TemplateSyntaxError, match="self-contained"):
        create_shell_templates(tmp_path, bundle_assets=False)


def test_static_shell_fragment_cannot_emit_second_pass_template_directives():
    from jinja2 import TemplateSyntaxError

    with pytest.raises(TemplateSyntaxError, match="cannot emit template directives"):
        render_static_shell_fragment("<!-- shell-static -->{% raw %}{{ request }}{% endraw %}", "fixture.html")
