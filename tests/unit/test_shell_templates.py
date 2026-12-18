"""Split templates render without per-request compilation or context reuse."""

import os
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from jinja2 import FileSystemLoader
from starlette.templating import Jinja2Templates

from bootstrap.shell_templates import STATIC_SHELL_FRAGMENT, create_shell_templates, render_static_shell_fragment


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


ROOT = Path(__file__).resolve().parents[2]


def context(owner="alice", hostname="first.test"):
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
        values = context(owner, hostname)
        assert optimized.get_template("shell.html").render(values) == standard.get_template("shell.html").render(values)
    with patch.object(optimized.loader, "get_source", side_effect=AssertionError("request read templates")), \
            patch.object(optimized, "compile", side_effect=AssertionError("request compiled templates")):
        first = optimized.get_template("shell.html").render(context("alice"))
        second = optimized.get_template("shell.html").render(context("bob", "second.test"))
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

    from bootstrap.shell_templates import render_static_shell_fragment

    with pytest.raises(TemplateSyntaxError, match="cannot emit template directives"):
        render_static_shell_fragment("<!-- shell-static -->{% raw %}{{ request }}{% endraw %}", "fixture.html")
