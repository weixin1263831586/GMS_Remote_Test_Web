"""Architecture typography and navigation in the actual browser renderer."""

import os
from pathlib import Path

from tests.runtime_ui.harness import RuntimeUiHarness, expect


VIEWS = ('platform', 'usbip', 'aoa', 'firmware', 'test-flow', 'agent-analysis', 'identity', 'knowledge-assistant')


class RuntimeArchitectureViewsTests(RuntimeUiHarness):
    def test_eight_visual_scenes_have_clear_nodes_and_keep_shared_tabs(self):
        page = self.new_page()
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        expected = {'platform': 7, 'usbip': 7, 'aoa': 7, 'firmware': 10,
                    'test-flow': 13, 'agent-analysis': 11, 'identity': 9, 'knowledge-assistant': 9}
        try:
            self.goto_shell(page)
            page.evaluate("switchPage('architecture', null)")
            page.wait_for_function(
                "document.querySelector('#architecture-iframe').closest("
                "'.embedded-frame-shell').dataset.frameState === 'ready'"
            )
            frame = page.frame_locator('#architecture-iframe')
            child = page.locator('#architecture-iframe').element_handle().content_frame()
            desktop_nodes_visible = """name => {
                const pane = document.querySelector('[data-arch-pane="' + name + '"]');
                const scroll = pane?.querySelector('.arch-scene-scroll');
                if (!scroll || scroll.clientWidth < 666) return false;
                const viewport = scroll.getBoundingClientRect();
                return [...pane.querySelectorAll('.arch-scene-node')].every(node => {
                    const bounds = node.getBoundingClientRect();
                    return bounds.left >= viewport.left - 1 && bounds.right <= viewport.right + 1;
                });
            }"""
            output = os.getenv("GMS_UI_PREVIEW_DIR")
            if output:
                directory = Path(output) / "architecture"
                directory.mkdir(parents=True, exist_ok=True)
                for name in VIEWS:
                    frame.locator(f'[data-arch="{name}"]').click()
                    expect(frame.locator(f'[data-arch-pane="{name}"]')).to_have_attribute(
                        'data-arch-scene-ready', 'true')
                    child.wait_for_function(desktop_nodes_visible, arg=name)
                    page.screenshot(path=str(directory / f'{name}.png'), animations='disabled')
            for name in VIEWS:
                frame.locator(f'[data-arch="{name}"]').click()
                pane = frame.locator(f'[data-arch-pane="{name}"]')
                expect(pane).to_be_visible()
                expect(pane).to_have_attribute('data-arch-scene-ready', 'true')
                expect(pane.locator('.arch-scene-node')).to_have_count(expected[name])
                child.wait_for_function(desktop_nodes_visible, arg=name)
                expect(pane.locator('.arch-scene-sidecard')).to_have_count(2)
                expect(pane.locator('.arch-scene-wires')).to_be_visible()
                # One visible SVG stroke per edge; no duplicate blurred halo.
                self.assertTrue(pane.locator('.arch-scene-wires').evaluate('''svg => {
                    const paths = [...svg.querySelectorAll('.arch-scene-path')];
                    return paths.length > 0 &&
                        svg.querySelectorAll('.arch-scene-path-halo').length === 0 &&
                        paths.every(path => getComputedStyle(path).filter === 'none') &&
                        svg.querySelectorAll('.arch-scene-edge-pill').length === paths.length;
                }'''), name)
                expect(pane.locator('.arch-scene-ground')).to_have_count(0)
                if name == 'test-flow':
                    self.assertTrue(pane.locator('.arch-scene-canvas').evaluate('''canvas => {
                        const logs = canvas.querySelector('[data-scene-node="logs"]');
                        const report = canvas.querySelector('[data-scene-node="report"]');
                        return logs && report && logs.offsetLeft === report.offsetLeft &&
                            logs.offsetWidth === report.offsetWidth;
                    }'''), name)
                # All non-straight routes use rounded Q elbows and avoid
                # passing through the interior of nodes (endpoints excluded).
                self.assertTrue(pane.locator('.arch-scene-wires').evaluate('''svg => {
                    const canvas = svg.parentNode;
                    const boxes = [...canvas.querySelectorAll('.arch-scene-node')].map(n => {
                        const x = parseFloat(n.style.left), y = parseFloat(n.style.top);
                        const w = parseFloat(n.style.width), h = parseFloat(n.style.height);
                        return { left:x+3, right:x+w-3, top:y+3, bottom:y+h-3 };
                    });
                    const paths = [...svg.querySelectorAll('.arch-scene-path')];
                    // Straight-only routes are intentional; verify segments do
                    // not intersect nodes without mandating decorative curves.
                    if (!paths.length) return false;
                    return paths.every(path => {
                        const length = path.getTotalLength();
                        for (let distance=0; distance<=length; distance+=6) {
                            const point=path.getPointAtLength(distance);
                            if (boxes.some(b => point.x>b.left && point.x<b.right
                                && point.y>b.top && point.y<b.bottom)) return false;
                        }
                        return true;
                    });
                }'''), name)
                expect(pane.locator('.arch-scene-scroll')).to_be_visible()
                # Compact chips must stay single-line, preserving the complete
                # value in the title even on narrow Source and Tradefed cards.
                self.assertTrue(pane.locator('.arch-scene-canvas').evaluate('''canvas => {
                    return [...canvas.querySelectorAll('.arch-scene-chip')].every(chip => {
                        const label = chip.querySelector('span');
                        return !!label && getComputedStyle(label).whiteSpace === 'nowrap'
                            && !!chip.title && label.getBoundingClientRect().height < 23;
                    });
                }'''), name)
                if name == 'test-flow':
                    self.assertTrue(pane.locator('.arch-scene-canvas').evaluate('''canvas => {
                        const node = id => canvas.querySelector('[data-scene-node="'+id+'"]');
                        const center = n => n.offsetLeft + n.offsetWidth/2;
                        return ['plan','repair','redmine'].every(id =>
                            Math.abs(center(node(id)) - center(node('plan'))) < 1);
                    }'''), name)
                # Reject extremely short rendered arrow shafts; the labels
                # and arrowheads must have enough clear space to remain legible.
                self.assertTrue(pane.locator('.arch-scene-wires').evaluate('''svg => {
                    const paths = [...svg.querySelectorAll('.arch-scene-path')];
                    return paths.length > 0 && paths.every(path =>
                        path.getTotalLength() >= 43);
                }'''), name)

                self.assertTrue(pane.locator('.arch-scene-canvas').evaluate(
                    "canvas => getComputedStyle(canvas).transform === 'none'"
                ), name)
                expect(pane.locator('.arch-v2-heading')).to_have_count(0)
                expect(pane.locator('.arch-v2-intro')).to_have_count(0)
                self.assertFalse(child.locator('.lead').count(), name)
                self.assertTrue(pane.locator('.arch-scene-canvas').evaluate(
                    "canvas => Number.parseFloat(getComputedStyle(canvas).zoom) > 0"
                ), name)
                expect(pane.locator('.arch-details')).to_have_count(0)
                self.assertTrue(pane.locator('.arch-scene-canvas').evaluate('''canvas => {
                    const box = canvas.getBoundingClientRect();
                    const nodes = [...canvas.querySelectorAll('.arch-scene-node')];
                    return nodes.every(node => {
                        const n = node.getBoundingClientRect();
                        return n.left >= box.left && n.top >= box.top
                            && n.right <= box.right && n.bottom <= box.bottom;
                    });
                }'''), name)
                # Text/chips must fit inside their own node, and the final row
                # must retain a visible margin above the bottom edge.
                self.assertTrue(pane.locator('.arch-scene-canvas').evaluate('''canvas => {
                    const bounds = canvas.getBoundingClientRect();
                    return [...canvas.querySelectorAll('.arch-scene-node')].every(node => {
                        const box = node.getBoundingClientRect();
                        return node.scrollHeight <= node.clientHeight + 3
                            && node.scrollWidth <= node.clientWidth + 3
                            && box.bottom <= bounds.bottom - 10;
                    });
                }'''), name)
                self.assertTrue(pane.locator('.arch-scene-wires').evaluate('''svg => {
                    const bounds = nodes => Array.from(nodes, node => node.getBoundingClientRect());
                    const nodes = bounds(svg.parentNode.querySelectorAll('.arch-scene-node'));
                    const pills = bounds(svg.querySelectorAll('.arch-scene-edge-pill'));
                    const disjoint = (a, b) => a.right <= b.left || a.left >= b.right
                        || a.bottom <= b.top || a.top >= b.bottom;
                    return pills.every((pill, index) => nodes.every(node => disjoint(pill, node))
                        && pills.slice(0, index).every(other => disjoint(pill, other)));
                }'''), name)
                expect(pane.locator('.arch-v2-flow-bottom > .arch-scene-bottom-card')).to_have_count(3)
                expect(pane.locator('.arch-scene-controller-emblem')).to_have_count(0)
                if name == 'platform':
                    cards = pane.locator('.arch-scene-bottom-card')
                    for index, count in enumerate((4, 4, 6)):
                        expect(cards.nth(index).locator('tbody tr')).to_have_count(count)
                    expect(cards.nth(1)).to_contain_text('Bootstrap / Runtime')
                    expect(cards.nth(2)).to_contain_text('证据门禁、结论复核与结果追踪')
                    self.assertTrue(pane.evaluate('''el => {
                        if (innerWidth < 1400 || innerHeight < 780) return true;
                        const graph = el.querySelector('.arch-scene-panel').getBoundingClientRect();
                        const bottom = el.querySelector('.arch-v2-flow-bottom').getBoundingClientRect();
                        return graph.height / (graph.height + bottom.height) >= 0.70;
                    }'''), name)
                self.assertTrue(pane.locator('.arch-scene-scroll').evaluate(
                    'el => el.scrollWidth >= el.clientWidth'), name)

            frame.locator('[data-arch="agent-analysis"]').focus()
            page.keyboard.press('ArrowRight')
            expect(frame.locator('[data-arch="identity"]')).to_have_attribute('aria-selected', 'true')
            page.keyboard.press('ArrowRight')
            expect(frame.locator('[data-arch="knowledge-assistant"]')).to_have_attribute('aria-selected', 'true')
            page.keyboard.press('ArrowRight')
            expect(frame.locator('[data-arch="platform"]')).to_have_attribute('aria-selected', 'true')
            page.keyboard.press('ArrowLeft')
            expect(frame.locator('[data-arch="knowledge-assistant"]')).to_have_attribute('aria-selected', 'true')
            self.assertIn('arch=knowledge-assistant', child.url)
            child.goto(child.url, wait_until='domcontentloaded')
            expect(frame.locator('[data-arch="knowledge-assistant"]')).to_have_attribute('aria-selected', 'true')
            expect(frame.locator('[data-arch-pane="knowledge-assistant"] .arch-scene-node')).to_have_count(9)

            for width, height in ((1920, 1080), (1792, 856), (1280, 720)):
                page.set_viewport_size({'width': width, 'height': height})
                typography = None
                for name in VIEWS:
                    with self.subTest(view=name, width=width, height=height):
                        frame.locator(f'[data-arch="{name}"]').click()
                        child.wait_for_function("""name => {
                            const pane = document.querySelector('[data-arch-pane="' + name + '"]');
                            const scroll = pane.querySelector('.arch-scene-scroll');
                            const bottom = pane.querySelector('.arch-v2-flow-bottom');
                            const canvas = pane.querySelector('.arch-scene-canvas');
                            const boxes = [...canvas.querySelectorAll('.arch-scene-node, .arch-scene-path, .arch-scene-edge-pill, .arch-scene-edge-label')]
                                .map(node => node.getBoundingClientRect());
                            const content = {
                                left: Math.min(...boxes.map(box => box.left)),
                                right: Math.max(...boxes.map(box => box.right)),
                                top: Math.min(...boxes.map(box => box.top)),
                                bottom: Math.max(...boxes.map(box => box.bottom))
                            };
                            const pad = innerWidth > 1190 ? 32 : innerWidth > 760 ? 24 : 16;
                            const frame = canvas.getBoundingClientRect();
                            const viewport = scroll.getBoundingClientRect();
                            const insets = [content.left - frame.left, frame.right - content.right,
                                content.top - frame.top, frame.bottom - content.bottom];
                            if (insets.some(value => Math.abs(value - pad) > 2)
                                || parseFloat(getComputedStyle(bottom).gap) !== 8) return false;
                            const left = viewport.left + scroll.clientLeft;
                            const top = viewport.top + scroll.clientTop;
                            const right = left + scroll.clientWidth;
                            const end = top + scroll.clientHeight;
                            // Center when the diagram fits; on narrow screens keep its leading
                            // edge reachable through ordinary horizontal scrolling.
                            if (frame.width <= scroll.clientWidth + 1
                                && Math.abs((content.left - left) - (right - content.right)) > 2) return false;
                            if (frame.height <= scroll.clientHeight + 1
                                && Math.abs((content.top - top) - (end - content.bottom)) > 2) return false;
                            if (innerWidth >= 1400 && innerHeight >= 780) {
                                const graph = pane.querySelector('.arch-scene-panel').getBoundingClientRect();
                                const cards = bottom.getBoundingClientRect();
                                const utilization = (content.right - content.left) / scroll.clientWidth;
                                return Math.abs(innerHeight - cards.bottom) <= 8
                                    && graph.height / (graph.height + cards.height) >= 0.70
                                    && utilization >= 0.80;
                            }
                            return true;
                        }""", arg=name)
                        metrics = frame.locator(f'[data-arch-pane="{name}"] .arch-scene-canvas').evaluate('''canvas => {
                            const zoom = Number(getComputedStyle(canvas).zoom);
                            const role = selector => [...canvas.querySelectorAll(selector)].map(
                                el => Number.parseFloat(getComputedStyle(el).fontSize) * zoom);
                            const roles = ['.arch-scene-title strong', '.arch-scene-title small',
                                '.arch-scene-chip', '.arch-scene-edge-label'].map(role);
                            const labels = [...canvas.querySelectorAll('[data-scene-edge-label]')];
                            const paths = [...canvas.querySelectorAll('.arch-scene-path')];
                            const refined = new Set(['校验入队','授权召回','规范召回','背景知识',
                                '状态 / 结果','范围内召回','套件准备','结果索引','选定 Source','二选一接入']);
                            const crowded = [];
                            const near = labels.every(group => {
                                const box = group.querySelector('rect').getBBox();
                                const path = paths[Number(group.dataset.sceneEdgeLabel)];
                                const length = path.getTotalLength();
                                let distance = Infinity;
                                for(let s=0;s<=length;s+=2){
                                    const p=path.getPointAtLength(s);
                                    const dx=Math.max(box.x-p.x,0,p.x-box.x-box.width);
                                    const dy=Math.max(box.y-p.y,0,p.y-box.y-box.height);
                                    distance=Math.min(distance,Math.hypot(dx,dy)*zoom);
                                }
                                const label = group.querySelector('text').textContent;
                                // At desktop sizes the refined labels must not sit on
                                // any part of their own wire, including rounded bends.
                                if (innerWidth >= 1400 && refined.has(label) && distance < 3)
                                    crowded.push(label);
                                return distance<=24;
                            });
                            return {roles, near, crowded, count: labels.length, paths: paths.length};
                        }''')
                        self.assertEqual(metrics['count'], metrics['paths'], name)
                        self.assertTrue(metrics['near'], name)
                        self.assertEqual(metrics['crowded'], [], (name, width, height))
                        sizes = [values[0] for values in metrics['roles']]
                        for values in metrics['roles']:
                            self.assertLess(max(values)-min(values), 0.15, name)
                        if typography is None:
                            typography = sizes
                        else:
                            for actual, expected_size in zip(sizes, typography):
                                self.assertAlmostEqual(actual, expected_size, delta=0.15, msg=name)

            page.set_viewport_size({'width': 600, 'height': 900})
            for name in VIEWS:
                frame.locator(f'[data-arch="{name}"]').click()
                pane = frame.locator(f'[data-arch-pane="{name}"]')
                self.assertTrue(child.evaluate(
                    '() => document.documentElement.scrollWidth <= window.innerWidth'), name)
                self.assertTrue(pane.locator('.arch-scene-scroll').evaluate(
                    'el => el.scrollWidth > el.clientWidth'), name)
            self.assert_no_page_errors(errors)
        finally:
            page.close()

    def test_architecture_plain_reload_and_shared_hard_refresh(self):
        """Exercise the real Shell and child shortcut listeners; reload via Chromium CDP."""
        page = self.new_page()
        try:
            # The isolated Controller cannot resolve a host user for the probe,
            # which would otherwise open the username prompt over the frame.
            page.add_init_script("localStorage.setItem('gms_username_127.0.0.1', 'ui-admin')")
            self.goto_shell(page)
            page.evaluate("switchPage('architecture', null)")
            frame = page.frame_locator('#architecture-iframe')

            def assert_view(name):
                expect(frame.locator(f'[data-arch="{name}"]')).to_have_attribute('aria-selected', 'true')
                expect(frame.locator(f'[data-arch-pane="{name}"]')).to_be_visible()
                expect(frame.locator('.arch-tab[aria-selected="true"]')).to_have_count(1)
                expect(frame.locator('[data-arch-pane]:not([hidden])')).to_have_count(1)

            def reload_shell(hard=False):
                if hard:
                    session = page.context.new_cdp_session(page)
                    try:
                        with page.expect_navigation(wait_until='domcontentloaded'):
                            session.send('Page.reload', {'ignoreCache': True})
                    finally:
                        session.detach()
                else:
                    page.reload(wait_until='domcontentloaded')
                expect(page.locator('#page-architecture')).to_be_visible(timeout=15000)
                expect(page.locator('#architecture-iframe')).to_be_visible(timeout=15000)

            frame.locator('[data-arch="identity"]').click()
            assert_view('identity')
            reload_shell()
            assert_view('identity')

            # Both focused contexts publish the same global refresh generation.
            # Synthetic key events exercise the document listener, while CDP
            # performs the actual cache-bypassing reload (browser chrome shortcuts
            # are not reliably delivered by headless Playwright keyboard.press).
            for in_child, shortcut in ((False, {'key': 'R', 'ctrlKey': True, 'shiftKey': True}),
                                       (True, {'key': 'F5', 'ctrlKey': True})):
                frame.locator('[data-arch="knowledge-assistant"]').click()
                child = self.frame_for(page, '#architecture-iframe')
                target = child if in_child else page
                target.evaluate("""options => window.dispatchEvent(
                    new KeyboardEvent('keydown', {...options, bubbles: true}))""", shortcut)
                generation = page.evaluate('() => GmsPageRefresh.generation()')
                self.assertTrue(generation)
                reload_shell(hard=True)
                assert_view('platform')
                child = self.frame_for(page, '#architecture-iframe')
                self.assertTrue(child.evaluate('() => window.gmsForceFirstTab'))
                self.assertNotIn('arch=', child.url)
                self.assertEqual(child.evaluate(
                    "() => gmsPrivateSessionStorage.getItem('gms_architecture_view')"), 'platform')
                self.assertEqual(page.evaluate('() => GmsPageRefresh.generation()'), generation)
                self.assertEqual(page.evaluate("() => gmsPrivateSessionStorage.getItem('gms_page_refresh_seen:architecture')"), generation)
                self.assertFalse(child.evaluate("() => GmsPageRefresh.consume('architecture')"))
                reload_shell()
                assert_view('platform')
                frame.locator('[data-arch="usbip"]').click()
                reload_shell()
                assert_view('usbip')
        finally:
            page.close()
