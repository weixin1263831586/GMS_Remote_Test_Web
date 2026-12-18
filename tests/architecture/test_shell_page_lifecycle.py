"""Shell pages share one lifecycle entry, and Markdown stays on one renderer."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from tests.architecture.page_resource_scope import (
    REGISTRY_EXEMPT,
    assignment_before,
    blocks_of,
    creation_sites,
    line_of,
    scope_text,
)


ROOT = Path(__file__).resolve().parents[2]
PAGES = ROOT / 'web/shell/pages'
SWITCHER = ROOT / 'web/static/js/shell/shell-page-switching.js'
RENDERER = 'web/static/js/markdown-renderer.js'


REGISTRY = 'web/static/js/embedded-ui/resource-registry.js'


def _first_party_js_files() -> list[Path]:
    return sorted(
        [
            *(
                path
                for path in (ROOT / 'web/static/js').rglob('*.js')
                if '/vendor/' not in path.relative_to(ROOT).as_posix()
            ),
            *(ROOT / 'features').glob('*/ui/*.js'),
            *(ROOT / 'features').glob('*/*/ui/*.js'),
        ]
    )


def _html_templates() -> list[Path]:
    return sorted(
        [
            *(ROOT / 'web/shell').rglob('*.html'),
            *(ROOT / 'web/templates').rglob('*.html'),
            *(ROOT / 'features').glob('*/ui/*.html'),
            *(ROOT / 'features').glob('*/*/ui/*.html'),
        ]
    )


class ShellPageLifecycleTests(unittest.TestCase):
    def test_every_shell_page_uses_the_shared_lifecycle(self):
        pages = sorted(path.stem for path in PAGES.glob('*.html'))
        self.assertEqual(len(pages), 22)
        for stem in pages:
            html = (PAGES / f'{stem}.html').read_text(encoding='utf-8')
            self.assertIn(f'id="page-{stem}"', html)
        switcher = SWITCHER.read_text(encoding='utf-8')
        title_block = switcher.split('const PAGE_TITLES = {', 1)[1].split('};', 1)[0]
        titles = set(re.findall(r"'([a-z0-9-]+)':", title_block))
        self.assertEqual(titles, set(pages))
        self.assertIn('initializePageSafely(pageName);', switcher)
        self.assertIn(
            "window.addEventListener('pagehide', () => window.GmsPageLifecycle.cancel());",
            switcher,
        )
        for token in (
            "GmsResources.scope('page:' + pageName)",
            'context.scope.dispose()',
            'scopeFor(pageName)',
            'viewScopeFor(pageName, view)',
            'activateView(pageName, view)',
        ):
            self.assertIn(token, switcher)

    def test_switcher_never_registers_a_handler_before_it_is_declared(self):
        # The resource registry attaches a listener at registration time, so a
        # handler still inside its temporal dead zone throws at page init
        # ("Cannot access 'ready' before initialization") on every reload.
        switcher = SWITCHER.read_text(encoding='utf-8')
        for match in re.finditer(
            r'GmsResources\.listen\(\s*[\w.]+\s*,\s*[\'"][^\'"]+[\'"]\s*,\s*([A-Za-z_$][\w$]*)',
            switcher,
        ):
            handler = match.group(1)
            declarations = [
                found.start()
                for found in re.finditer(
                    rf'\b(?:const|let|var)\s+{re.escape(handler)}\s*=|function\s+{re.escape(handler)}\s*\(',
                    switcher,
                )
            ]
            self.assertTrue(declarations, f'{handler} is registered but never declared in the switcher')
            self.assertLess(
                min(declarations), match.start(),
                f'{handler} is registered before it is declared (temporal dead zone)',
            )

    def test_subtabs_and_workspaces_activate_view_scopes(self):
        expected_calls = {
            'web/static/js/shell/shell-aoa.js': "activateView('devices'",
            'web/static/js/shell/shell-knowledge-external.js': "activateView('notes'",
            'web/static/js/pages/agent-access.js': "activateView('users'",
            'web/static/js/pages/security-audit.js': "activateView('security-audit'",
            'web/static/js/pages/apk-analysis.js': "activateView('apk-analysis'",
            'web/static/js/pages/architecture-view.js': 'activateView?.(name)',
            'features/automation/ui/page.js': 'activateView?.(base)',
            'features/cluster/ui/page.js': 'activateView?.(target)',
            'features/devices/ui/page.js': 'activateView?.(',
            'features/gerrit/ui/page.js': 'activateView(tab)',
            'features/redmine/ui/core.js': 'activateView(target)',
        }
        for relative, token in expected_calls.items():
            with self.subTest(path=relative):
                self.assertIn(token, (ROOT / relative).read_text(encoding='utf-8'))

    def test_markdown_engine_stays_in_the_shared_renderer(self):
        offenders = []
        for path in _first_party_js_files():
            relative = path.relative_to(ROOT).as_posix()
            if relative == RENDERER:
                continue
            text = path.read_text(encoding='utf-8')
            if 'markdownit(' in text or 'DOMPurify' in text:
                offenders.append(relative)
        self.assertEqual(offenders, [])

    def test_every_interval_owner_also_clears_it(self):
        offenders = []
        for path in _first_party_js_files():
            relative = path.relative_to(ROOT).as_posix()
            text = path.read_text(encoding='utf-8')
            if relative == REGISTRY:
                self.assertIn('clearInterval(', text)
                continue
            if 'setInterval(' in text:
                offenders.append(relative)
        self.assertEqual(offenders, [])

    def test_feature_workspaces_use_resource_registry_timeouts(self):
        offenders = []
        raw_timeout = re.compile(r'(?<!\.)\bsetTimeout\s*\(')
        exempt = {'web/static/js/pages/gms-assistant-boot.js'}
        targets = sorted([
            *(ROOT / 'features').glob('**/ui/*.js'),
            *(ROOT / 'web/static/js/pages').glob('*.js'),
            *(ROOT / 'web/static/js/shell').glob('*.js'),
        ])
        for path in targets:
            relative = path.relative_to(ROOT).as_posix()
            if relative in exempt:
                continue
            for lineno, line in enumerate(path.read_text(encoding='utf-8').splitlines(), start=1):
                code = line.split('//', 1)[0]
                if raw_timeout.search(code):
                    offenders.append(f'{relative}:{lineno}')
        self.assertEqual(
            offenders,
            [],
            'Use window.GmsResources.timeout() in feature/shell/page modules so timers release cleanly: '
            + ', '.join(offenders),
        )

    def test_observers_are_registered_from_the_function_that_creates_them(self):
        """A registration must live in the creating function, not a nearby line."""
        offenders = []
        ctor = r'\bnew\s+(ResizeObserver|MutationObserver|IntersectionObserver)\s*\('
        for path in _first_party_js_files():
            relative = path.relative_to(ROOT).as_posix()
            if relative in REGISTRY_EXEMPT:
                continue
            text = path.read_text(encoding='utf-8')
            blocks = blocks_of(text)
            for match in creation_sites(ctor, text):
                scope = scope_text(text, match.start(), blocks)
                assigned = assignment_before(text, match.start(), r'new\s+\w+Observer')
                var_name = assigned.group(1).split('.')[-1] if assigned else ''
                if not (
                    (var_name and f'.observe({var_name}' in scope)
                    or 'GmsResources.observe(' in scope
                ):
                    offenders.append(f'{relative}:{line_of(text, match.start())}')
        self.assertEqual(offenders, [])

    def test_sockets_and_dynamic_iframes_are_registered_from_their_creating_function(self):
        socket_offenders = []
        iframe_offenders = []
        for path in _first_party_js_files():
            relative = path.relative_to(ROOT).as_posix()
            if relative in REGISTRY_EXEMPT:
                continue
            text = path.read_text(encoding='utf-8')
            blocks = blocks_of(text)
            for match in creation_sites(r'\bgmsCreateSocket\s*\(', text):
                scope = scope_text(text, match.start(), blocks)
                assigned = assignment_before(text, match.start(), r'gmsCreateSocket')
                var_name = assigned.group(1).split('.')[-1] if assigned else ''
                if not (var_name and f'.socket({var_name}' in scope):
                    socket_offenders.append(f'{relative}:{line_of(text, match.start())}')
            for match in creation_sites(r'document\.createElement\(\s*[\'"]iframe[\'"]\s*\)', text):
                scope = scope_text(text, match.start(), blocks)
                assigned = assignment_before(text, match.start(), r'document\.createElement')

                var_name = assigned.group(1).split('.')[-1] if assigned else ''
                if var_name and f'.iframe({var_name}' in scope:
                    continue
                if 'GmsResources.iframe(' in scope:
                    continue
                iframe_offenders.append(f'{relative}:{line_of(text, match.start())}')
        self.assertEqual(socket_offenders, [])
        self.assertEqual(iframe_offenders, [])

    def test_no_modal_double_display_ownership(self):
        modal_ids: set[str] = set()
        for html_path in _html_templates():
            html = html_path.read_text(encoding='utf-8')
            for match in re.finditer(
                r'class=["\'](?:[^"\']*\s)?modal(?:\s[^"\']*)?["\'][^>]*\bid=["\']([^"\']+)["\']'
                r'|id=["\']([^"\']+)["\'][^>]*class=["\'](?:[^"\']*\s)?modal(?:\s[^"\']*)?["\']',
                html,
            ):
                modal_ids.add(match.group(1) or match.group(2))
        self.assertGreater(len(modal_ids), 0)
        offenders = []
        for path in _first_party_js_files():
            relative = path.relative_to(ROOT).as_posix()
            if relative == 'web/static/js/modal.js':
                continue
            lines = path.read_text(encoding='utf-8').splitlines()
            for idx, line in enumerate(lines, 1):
                if '.style.display' not in line or '=' not in line.split('.style.display', 1)[1]:
                    continue
                for modal_id in modal_ids:
                    if modal_id in line:
                        offenders.append(f'{relative}:{idx} ({modal_id})')
        self.assertEqual(offenders, [])


if __name__ == '__main__':
    unittest.main()
