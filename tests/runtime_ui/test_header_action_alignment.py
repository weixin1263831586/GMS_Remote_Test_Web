"""One title-action geometry template for segmented navigation and action headers.

Layout buttons, view tabs and Assistant session actions share the same 24px
outer capsule, zero-gap geometry and page-frame border alignment.
"""

import json
import os
from pathlib import Path

from tests.runtime_ui.harness import RuntimeUiHarness


class HeaderActionAlignmentTests(RuntimeUiHarness):
    def test_segmented_action_groups_share_top_and_height(self):
        page = self.new_page()
        evidence = {}
        try:
            self.goto_shell(page)
            for width, height in ((1912, 914), (1440, 900), (960, 720),
                                  (680, 800), (390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                geometry = page.evaluate(
                    """() => {
                        const names = ['terminal', 'users', 'desktop', 'security-audit', 'notes', 'devices', 'agent'];
                        const pages = [...document.querySelectorAll(
                            '.main-container > .page-content')];
                        const oldActive = pages.map(node => node.classList.contains('active'));
                        const oldBodyClass = document.body.className;
                        const samples = {};
                        try {
                            document.body.classList.remove(
                                'workspace-scope-single', 'workspace-scope-pending');
                            document.body.classList.add('workspace-scope-cluster');
                            for (const name of names) {
                                const root = document.getElementById('page-' + name);
                                const oldReady = root.classList.contains('host-workspace-ready');
                                const actions = root.querySelector('.page-header-actions');
                                const group = root.querySelector(
                                    '.page-header-actions > .ui-segmented');
                                if (!actions || !group) throw Error(
                                    'Missing header action template for ' + name);
                                const oldDisplay = group.style.display;
                                pages.forEach(node => node.classList.toggle(
                                    'active', node === root));
                                root.classList.add('host-workspace-ready');
                                // Reveal permission-controlled groups, without masking a missing flex role.
                                if (oldDisplay === 'none') group.style.removeProperty('display');
                                try {
                                    actions.scrollLeft = actions.scrollWidth;
                                    const rootBox = root.getBoundingClientRect();
                                    const actionBox = actions.getBoundingClientRect();
                                    const groupBox = group.getBoundingClientRect();
                                    const boxes = [...group.querySelectorAll('button')]
                                        .map(node => node.getBoundingClientRect())
                                        .filter(rect => rect.width > 0 && rect.height > 0);
                                    const buttons = boxes.map(rect => rect.height);
                                    const visibleButtons = [...group.querySelectorAll('button')]
                                        .filter(node => node.getBoundingClientRect().width > 0);
                                    const danger = group.querySelector('.btn-danger-quiet');
                                    const colorProbe = document.createElement('span');
                                    colorProbe.style.color = 'var(--danger-color, #f06b78)';
                                    group.append(colorProbe);
                                    const dangerColor = getComputedStyle(colorProbe).color;
                                    colorProbe.remove();
                                    samples[name] = {
                                        gaps: boxes.slice(1).map((rect, i) => rect.left - boxes[i].right),
                                        buttonRadii: visibleButtons.map(node => getComputedStyle(node).borderRadius),
                                        role: group.getAttribute('role'),
                                        actions: visibleButtons.map(node => node.dataset.click),
                                        dangerColorPreserved: !danger || getComputedStyle(danger).color === dangerColor,
                                        top: groupBox.top - rootBox.top,
                                        right: rootBox.right - groupBox.right,
                                        actionTop: actionBox.top - rootBox.top,
                                        headerBottom: root.querySelector('.page-header-row').getBoundingClientRect().bottom,
                                        frameTop: rootBox.top + parseFloat(getComputedStyle(root, '::after').top),
                                        groupBottom: groupBox.bottom,
                                        height: groupBox.height,
                                        buttons, count: buttons.length,
                                        display: getComputedStyle(group).display,
                                        segmented: group.classList.contains('ui-segmented'),
                                        oneRow: boxes.every(rect => Math.abs(rect.top - boxes[0].top) <= 1),
                                        contained: boxes.every(rect => rect.top >= groupBox.top - 1 && rect.bottom <= groupBox.bottom + 1 && rect.left >= groupBox.left - 1 && rect.right <= groupBox.right + 1),
                                        nonOverlapping: boxes.every((rect, i) => i === 0 || rect.left >= boxes[i-1].right - 1),
                                        whiteSpace: getComputedStyle(group).whiteSpace,
                                        visible: getComputedStyle(group).display !== 'none',
                                        radius: getComputedStyle(group).borderRadius,
                                        background: getComputedStyle(group).backgroundColor,
                                        border: getComputedStyle(group).borderTopWidth,
                                        activeBackground: getComputedStyle(group.querySelector("button.active") || group.querySelector("button")).backgroundColor,
                                        activeImage: getComputedStyle(group.querySelector("button.active") || group.querySelector("button")).backgroundImage,
                                    };
                                } finally {
                                    group.style.display = oldDisplay;
                                    root.classList.toggle('host-workspace-ready', oldReady);
                                }
                            }
                        } finally {
                            pages.forEach((node, i) => node.classList.toggle(
                                'active', oldActive[i]));
                            document.body.className = oldBodyClass;
                        }
                        return samples;
                    }"""
                )
                evidence[str(width)] = geometry
                self.assertEqual(len(geometry), 7)
                tops = [item["top"] for item in geometry.values()]
                heights = [item["height"] for item in geometry.values()]
                for name, item in geometry.items():
                    with self.subTest(width=width, page=name):
                        self.assertTrue(item["visible"], item)
                        self.assertGreaterEqual(item["count"], 1, item)
                        self.assertTrue(item["oneRow"], item)
                        self.assertTrue(item["contained"], item)
                        self.assertTrue(item["nonOverlapping"], item)
                        self.assertLessEqual(item["groupBottom"], item["headerBottom"] + .5, item)
                        # Segmented capsules paint a 1px inset border instead of a CSS border.
                        self.assertEqual(item["groupBottom"] - 1, item["frameTop"], item)
                        if name in ("users", "security-audit", "notes", "devices"):
                            self.assertTrue(item["segmented"], item)
                            self.assertEqual(item["display"], "flex", item)
                        if name == "notes":
                            self.assertEqual(item["count"], 3, item)
                        if name == "devices":
                            self.assertEqual(item["count"], 2, item)
                        if name == "agent":
                            self.assertEqual(item["count"], 3, item)
                            self.assertEqual(item["role"], "group", item)
                            self.assertEqual(item["actions"], [
                                "newAgentSession", "cancelAgentSession", "exportAgentSessionTranscript",
                            ], item)
                            self.assertEqual(item["gaps"], [0, 0], item)
                            self.assertEqual(item["buttonRadii"], ["0px"] * 3, item)
                            self.assertTrue(item["dangerColorPreserved"], item)
                            for key in ("radius", "background", "border"):
                                self.assertEqual(item[key], geometry["users"][key], item)
                        self.assertAlmostEqual(item["top"], 8, delta=0.75, msg=str(item))
                        self.assertAlmostEqual(item["right"], 8, delta=0.75, msg=str(item))
                        self.assertAlmostEqual(item["actionTop"], 8,
                                               delta=0.75, msg=str(item))
                        self.assertAlmostEqual(item["height"], 24,
                                               delta=0.75, msg=str(item))
                        for buttonHeight in item["buttons"]:
                            self.assertAlmostEqual(
                                buttonHeight, 24, delta=0.75,
                                msg=str(item),
                            )
                for key in ("radius", "background", "border", "activeBackground", "activeImage"):
                    self.assertEqual(geometry["devices"][key], geometry["users"][key], (width, key, geometry))
                self.assertLessEqual(max(tops) - min(tops), 0.75, geometry)
                self.assertLessEqual(max(heights) - min(heights), 0.75, geometry)
            target = os.getenv("GMS_UI_PREVIEW_DIR")
            if target:
                directory = Path(target)
                directory.mkdir(parents=True, exist_ok=True)
                (directory / "header-action-alignment.json").write_text(
                    json.dumps(evidence, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
        finally:
            page.close()


    def test_reports_and_suites_share_rightmost_host_field(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            for width, height in ((1920, 1080), (1792, 856), (1440, 900), (960, 720)):
                page.set_viewport_size({"width": width, "height": height})
                result = page.evaluate("""() => {
                    const pages = [...document.querySelectorAll('.main-container > .page-content')];
                    const active = pages.map(el => el.classList.contains('active'));
                    const bodyClass = document.body.className;
                    const samples = {};
                    try {
                        document.body.classList.remove('workspace-scope-single', 'workspace-scope-pending');
                        document.body.classList.add('workspace-scope-cluster');
                        for (const [name, id] of [['reports', 'reports-worker-filter'],
                                                  ['test-suites', 'suite-worker-select']]) {
                            const root = document.getElementById('page-' + name);
                            pages.forEach(el => el.classList.toggle('active', el === root));
                            const actions = root.querySelector('.page-header-actions');
                            const field = actions.querySelector('.ui-header-host-field');
                            const select = document.getElementById(id);
                            const oldDisplay = field.style.display;
                            if (oldDisplay === 'none') field.style.removeProperty('display');
                            try {
                                actions.scrollLeft = actions.scrollWidth;
                                const r = root.getBoundingClientRect();
                                const f = field.getBoundingClientRect();
                                const s = select.getBoundingClientRect();
                                const checkbox = root.querySelector('#filter-user-checkbox');
                                const prior = checkbox && checkbox.closest('label').getBoundingClientRect();
                                samples[name] = {
                                    left: s.left, right: s.right, width: s.width, height: s.height,
                                    top: s.top - r.top, inset: r.right - s.right,
                                    fieldWidth: f.width, fieldRight: f.right,
                                    labelGap: getComputedStyle(field).gap,
                                    labelColor: getComputedStyle(field).color,
                                    last: actions.lastElementChild === field,
                                    checkboxGap: prior ? f.left - prior.right : null
                                };
                            } finally {
                                field.style.display = oldDisplay;
                            }
                        }
                    } finally {
                        pages.forEach((el, i) => el.classList.toggle('active', active[i]));
                        document.body.className = bodyClass;
                    }
                    return samples;
                }""")
                reports, suites = result["reports"], result["test-suites"]
                with self.subTest(width=width):
                    for item in (reports, suites):
                        self.assertTrue(item["last"], item)
                        self.assertAlmostEqual(item["width"], 200, delta=1)
                        self.assertAlmostEqual(item["height"], 24, delta=1)
                        self.assertAlmostEqual(item["inset"], 8, delta=1)
                    for key in ("left", "right", "top", "fieldWidth", "fieldRight"):
                        self.assertAlmostEqual(reports[key], suites[key], delta=1, msg=str(result))
                    self.assertEqual(reports["labelGap"], suites["labelGap"])
                    self.assertEqual(reports["labelColor"], suites["labelColor"])
                    self.assertAlmostEqual(reports["checkboxGap"], 8, delta=1)
        finally:
            page.close()
