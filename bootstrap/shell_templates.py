"""Compile the split Shell as one template without caching request data."""

from __future__ import annotations

import re
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined, TemplateNotFound, TemplateSyntaxError, meta, nodes
from markupsafe import Markup
from starlette.templating import Jinja2Templates

from bootstrap.shell_assets import ShellRuntimeBundle, ShellStylesBundle
from foundation.web.browser_assets import StaticAssetVersioner


_INCLUDE = re.compile(r"{%\s*include\s+(['\"])([^'\"]+)\1\s*%}")


STATIC_SHELL_FRAGMENT = "<!-- shell-static -->"

_BURN_DIALOGS = (
    {
        "kind": "firmware",
        "icon": "chip",
        "title": "固件烧写",
        "close": "closeFirmwareModal",
        "submit": "submitFirmwareBurn",
        "toggle": "toggleFirmwareAoa",
        "open_profile": "openFirmwareAoaProfile",
        "declaration": "固件",
        "aoa_label": "自动完成开机向导并开启 USB 调试",
        "aoa_hint": "一次一台本地 USB 设备；开机后自动回放并验证 ADB。",
        "artifact_title": "镜像与脚本",
        "header_action_html": Markup(
            '<label class="ui-choice-row" data-ui-type-weight="regular">'
            '<input type="checkbox" id="firmware-erase-flash" '
            'data-change="updateFirmwareEraseNotice" aria-describedby="firmware-erase-notice" />'
            "擦除 Flash</label>"
        ),
        "primary_field_id": "firmware-path",
        "primary_field_label": "固件文件",
        "primary_field_placeholder": "选择本机文件或输入服务器固件路径",
        "primary_local_html": Markup(
            '<button class="btn-small" data-click="browseLocalFileForFirmware" '
            'data-busy-size="short" aria-label="本机选择 固件文件">本机</button>\n'
        ),
        "primary_remote_action": "browseRemoteFileForFirmware",
        "extra_fields_html": Markup(""),
        "notice_html": Markup(
            '<div class="ui-confirm-risk tech-notice tech-notice--warning" '
            'id="firmware-erase-notice" role="status">固件烧写可能清除数据，请确认目标设备。</div>'
        ),
    },
    {
        "kind": "gsi",
        "icon": "package",
        "title": "烧写GSI镜像",
        "close": "closeGsiModal",
        "submit": "submitGsiBurn",
        "toggle": "toggleGsiAoa",
        "open_profile": "openGsiAoaProfile",
        "declaration": " GSI ",
        "aoa_label": "GSI 启动后按需恢复 USB 调试",
        "aoa_hint": "仅支持具备可信基础固件回执的 Worker 本地 USB 设备；验证镜像后按需恢复 ADB。",
        "artifact_title": "镜像与脚本",
        "header_action_html": Markup(
            '<label class="ui-choice-row" data-ui-type-weight="regular">'
            '<input type="checkbox" id="gsi-gki" checked aria-label="GKI" '
            'data-change="syncGsiBootMode" />GKI</label>'
        ),
        "primary_field_id": "gsi-script",
        "primary_field_label": "GSI 烧写脚本",
        "primary_field_placeholder": "请选择 GSI 烧写脚本",
        "primary_local_html": Markup(""),
        "primary_remote_action": "browseLocalFileForGsiScript",
        "extra_fields_html": Markup(
            '\n                            <div class="firmware-artifact-row">\n'
            '                                <label for="gsi-system">System 镜像</label>\n'
            '                                <div class="input-with-btn">\n'
            '                                    <input class="ui-control ui-control--dense" type="text" '
            'id="gsi-system" placeholder="请选择 System 镜像" />\n'
            '                                    <button class="btn-small" data-click="pickLocalGsiSystemFile" '
            'data-busy-size="short" aria-label="本机选择 System 镜像">本机</button>\n'
            '                                    <button class="btn-small" data-click="browseLocalFileForGsiSystem" '
            'data-busy-size="plain" aria-label="选择 System 镜像">服务器</button>\n'
            "                                </div>\n"
            "                            </div>\n"
            '                            <div class="firmware-artifact-row">\n'
            '                                <label for="gsi-vendor" id="gsi-boot-label">Vendor Boot 镜像:</label>\n'
            '                                <div class="input-with-btn">\n'
            '                                    <input class="ui-control ui-control--dense" type="text" '
            'id="gsi-vendor" placeholder="选择 Vendor Boot 镜像（可选）" />\n'
            '                                    <button class="btn-small" data-click="browseLocalFileForGsiVendor" '
            'data-busy-size="short" aria-label="本机选择 Vendor Boot 镜像:">本机</button>\n'
            '                                    <button class="btn-small" data-click="browseRemoteFileForGsiVendor" '
            'data-busy-size="plain" aria-label="选择 Vendor Boot 镜像:">服务器</button>\n'
            "                                </div>\n"
            "                            </div>"
        ),
        "notice_html": Markup(
            '<div class="ui-confirm-risk tech-danger-message" role="status">'
            "GSI 烧写会在需要时自动解锁 Bootloader（通常会清除设备数据），并处理分区删除、镜像烧写和设备重启。</div>"
        ),
    },
)
_BURN_DIALOG_KEYS = frozenset(_BURN_DIALOGS[0].keys())


def render_static_shell_fragment(source: str, name: str) -> str:
    """Expand literal-only component descriptors without freezing request data."""
    environment = Environment(autoescape=True, undefined=StrictUndefined, keep_trailing_newline=True)
    environment.globals.clear()
    tree = environment.parse(source, name=name)
    undeclared = meta.find_undeclared_variables(tree)
    if list(meta.find_referenced_templates(tree)):
        raise TemplateSyntaxError("static Shell fragment must be self-contained", 1, name=name)
    if Path(name).as_posix() == "dialogs/burn.html" and undeclared and undeclared <= _BURN_DIALOG_KEYS:
        template = environment.from_string(source)
        rendered = "".join(template.render(**dialog) for dialog in _BURN_DIALOGS)
    elif undeclared:
        raise TemplateSyntaxError("static Shell fragment must be self-contained", 1, name=name)
    else:
        rendered = environment.from_string(source).render()
    if any(delimiter in rendered for delimiter in ("{{", "{%", "{#")):
        raise TemplateSyntaxError("static Shell fragment cannot emit template directives", 1, name=name)
    return rendered


class _ScopedTemplateError(Exception):
    """A template requires Jinja's normal include scope or whitespace rules."""


class ShellTemplateLoader(FileSystemLoader):
    def __init__(self, directory, *, runtime_bundle=None, style_bundle=None, asset_versioner=None):
        super().__init__(directory)
        self.runtime_bundle = runtime_bundle
        self.style_bundle = style_bundle
        self.asset_versioner = asset_versioner

    def _versioned_source(self, environment, template):
        source, filename, current = super().get_source(environment, template)
        if self.asset_versioner is None:
            return source, filename, current
        return (self.asset_versioner.rewrite(source), filename,
                lambda: current() and self.asset_versioner.is_current())

    def get_source(self, environment, template):
        if template != "shell.html":
            return self._versioned_source(environment, template)
        self.flattened_entry = False
        sources = {}
        checks = []

        def expand(name, stack=()):
            if name in stack:
                raise TemplateSyntaxError("cyclic Shell include", 1, name=name)
            if name in sources:
                return sources[name][0]
            source, filename, current = super(ShellTemplateLoader, self).get_source(environment, name)
            checks.append(current)
            tree = environment.parse(source, name=name, filename=filename)
            includes = list(tree.find_all(nodes.Include))
            matches = list(_INCLUDE.finditer(source))
            # Literal component descriptors are context-free; other scoped
            # Jinja statements retain normal include semantics.
            static_fragment = source.startswith(STATIC_SHELL_FRAGMENT)
            if (not name.endswith(".html")
                    or (not static_fragment and
                        any(not isinstance(node, (nodes.Output, nodes.Include)) for node in tree.body))
                    or len(includes) != len(matches)
                    or any(not isinstance(node.template, nodes.Const)
                           or node.template.value != match.group(2)
                           or not node.with_context or node.ignore_missing
                           for node, match in zip(includes, matches))):
                raise _ScopedTemplateError
            if name != template and not environment.keep_trailing_newline:
                # Jinja drops one final newline when rendering each included
                # file. Preserve that rule when composing their source text.
                source = re.sub(r"(?:\r\n|\r|\n)\Z", "", source)
            assembled = _INCLUDE.sub(lambda match: expand(match.group(2), (*stack, name)), source)
            if static_fragment:
                assembled = render_static_shell_fragment(assembled, name)
                # A loop may emit a final newline even when its source has
                # none. Preserve that output at the end of the parent file.
                if name != template:
                    assembled += "{# static Shell fragment boundary #}"
            sources[name] = (assembled, filename)
            return assembled

        try:
            source = expand(template)
        except _ScopedTemplateError:
            return self._versioned_source(environment, template)
        if self.asset_versioner is not None:
            source = self.asset_versioner.rewrite(source)
            checks.append(self.asset_versioner.is_current)
        for bundle in (self.style_bundle, self.runtime_bundle):
            if bundle is not None:
                source, asset = bundle.rewrite(source)
                if asset is not None:
                    checks.append(asset.is_current)
        self.flattened_entry = True
        return source, sources[template][1], lambda: all(check() for check in checks)


def _warm_templates(environment, name, seen=None):
    seen = set() if seen is None else seen
    if name in seen:
        return
    seen.add(name)
    environment.get_template(name)
    if name == "shell.html" and environment.loader.flattened_entry:
        return
    source = environment.loader.get_source(environment, name)[0]
    for dependency in meta.find_referenced_templates(environment.parse(source)):
        if dependency:
            try:
                _warm_templates(environment, dependency, seen)
            except TemplateNotFound:
                # Optional includes/fallback lists retain their runtime
                # behavior. A required missing template still fails on use.
                continue


def create_shell_templates(
    directory: str | Path, *, production: bool = False, bundle_assets: bool = True,
) -> Jinja2Templates:
    directory = Path(directory)
    templates = Jinja2Templates(directory=directory)
    static_directory = directory.parent / "static"
    build_assets = bundle_assets and static_directory.is_dir()
    templates.runtime_bundle = ShellRuntimeBundle(static_directory) if build_assets else None
    templates.style_bundle = ShellStylesBundle(static_directory) if build_assets else None
    templates.asset_versioner = StaticAssetVersioner(static_directory, frozen=production) if build_assets else None
    templates.env.loader = ShellTemplateLoader(
        directory, runtime_bundle=templates.runtime_bundle, style_bundle=templates.style_bundle,
        asset_versioner=templates.asset_versioner,
    )
    # Deployed source is immutable for the lifetime of a process. Development
    # still reloads changes in any fragment, including nested includes.
    templates.env.auto_reload = not production
    templates.env.globals["url_for"] = lambda endpoint, filename="": (
        f"/static/{filename}" if endpoint == "static" else f"/{endpoint}"
    )
    # Compile before serving requests; globals/config/user data remain bound
    # separately for each response rather than caching rendered HTML.
    # API-only application fixtures/deployments may not contain the Web shell.
    if (directory / "shell.html").is_file():
        _warm_templates(templates.env, "shell.html")
    return templates
