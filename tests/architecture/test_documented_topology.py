"""Keep public architecture views aligned with the canonical topology."""

import re
import xml.etree.ElementTree as ET
from itertools import pairwise
from pathlib import Path

from features.system.topology_view import (
    EDGE_FONT_SIZE,
    NODE_FONT_SIZE,
    NODE_PAD_X,
    _estimate_text_width,
    parse_topology,
    render_topology,
)


ROOT = Path(__file__).resolve().parents[2]
CANONICAL = (ROOT / 'docs/architecture/platform-topology.mmd').read_text(encoding='utf-8').strip()


def _first_mermaid(path: str) -> str:
    content = (ROOT / path).read_text(encoding='utf-8')
    match = re.search(r'```mermaid\n(.*?)\n```', content, re.DOTALL)
    assert match, f'missing Mermaid topology in {path}'
    return match.group(1).strip()


def test_markdown_topologies_match_canonical_definition():
    assert _first_mermaid('README.md') == CANONICAL
    assert _first_mermaid('docs/architecture/overview.md') == CANONICAL


def test_web_architecture_covers_canonical_roles_and_flows():
    page = (ROOT / 'web/templates/architecture.html').read_text(encoding='utf-8')
    data = (ROOT / 'web/static/js/pages/architecture-scene-data.js').read_text(encoding='utf-8')
    assert 'architecture-scene-data.js' in page
    assert 'architecture-scenes.js' in page
    for term in ('Controller', 'Linux Worker A', 'Windows Source', 'Linux Source',
                 'USB/IP', 'Redmine', 'Gerrit', 'Claim / Lease', 'AOAv2',
                 'Tradefed', 'run_id'):
        assert term in data, term
    assert '<details' not in page
    assert '{{' not in page
    assert 'http://&lt;test_host&gt;:5001' not in page

ARCHITECTURE_VIEWS = {
    'platform': 'platform-topology.mmd',
    'usbip': 'usbip-topology.mmd',
    'aoa': 'aoa-topology.mmd',
    'firmware': 'firmware-topology.mmd',
    'test-flow': 'test-flow-topology.mmd',
    'agent-analysis': 'agent-analysis-topology.mmd',
    'identity': 'identity-topology.mmd',
    'knowledge-assistant': 'knowledge-assistant-topology.mmd',
}

ALL_WEB_VIEWS = (
    'platform',
    'identity',
    'usbip',
    'cluster-lease',
    'transfers',
    'firmware',
    'aoa',
    'radar-apk',
    'test-flow',
    'automation-ops',
    'report-defect',
    'agent-analysis',
    'knowledge-assistant',
    'ai-gateway',
)


def test_architecture_views_cover_module_topologies():
    content = (ROOT / 'web/templates/architecture.html').read_text(encoding='utf-8')
    for view_id, source_name in ARCHITECTURE_VIEWS.items():
        assert f'data-arch-pane="{view_id}"' in content
        source = (ROOT / 'docs/architecture' / source_name).read_text(encoding='utf-8')
        assert parse_topology(source), f'{source_name} must define nodes and edges'



def test_business_flows_show_real_ownership_and_monitoring_boundaries():
    sources = ROOT / 'docs' / 'architecture'
    usb_nodes, usb_edges = parse_topology((sources / 'usbip-topology.mmd').read_text(encoding='utf-8'))
    assert '虚拟 USB' in usb_nodes['DevWorker']
    assert any(start == 'DevWorker' and end == 'Tools' for start, end, *_ in usb_edges)
    assert not any(start == 'Tools' and end == 'DevWorker' for start, end, *_ in usb_edges)

    firm_nodes, firm_edges = parse_topology((sources / 'firmware-topology.mmd').read_text(encoding='utf-8'))
    assert 'Windows' in firm_nodes['SourceHost']
    assert any(start == 'SourceHost' and end == 'SourceDev' for start, end, *_ in firm_edges)
    assert not any(start == 'Worker' and end == 'SourceDev' for start, end, *_ in firm_edges)

    assert ('Ctrl', 'WinSrc', 'SSH / bind', '-.->') in usb_edges
    assert ('Ctrl', 'LinuxSrc', 'SSH / bind', '-.->') in usb_edges
    assert ('Ctrl', 'Worker', 'Poll 响应 / attach', '-.->') in usb_edges
    assert ('Worker', 'Ctrl', 'Poll / ACK', '-->') in usb_edges
    _, test_edges = parse_topology((sources / 'test-flow-topology.mmd').read_text(encoding='utf-8'))
    assert ('Worker', 'Job', '事件 / ACK', '-->') in test_edges
    _, agent_edges = parse_topology((sources / 'agent-analysis-topology.mmd').read_text(encoding='utf-8'))
    assert ('References', 'Collect', '引用正文', '-->') in agent_edges
    assert ('Collect', 'Review', '预检证据包', '-->') in agent_edges
    assert ('Planner', 'Monitor', 'run_id 查询', '-.->') in agent_edges
    assert ('Monitor', 'Reply', '状态 / 结果', '-->') in agent_edges

    page = (ROOT / 'web/templates/architecture.html').read_text(encoding='utf-8')
    for name in ARCHITECTURE_VIEWS:
        assert f'id="arch-tab-{name}"' in page
        assert f'data-arch-pane="{name}"' in page
    data = (ROOT / 'web/static/js/pages/architecture-scene-data.js').read_text(encoding='utf-8')
    assert 'run_id' in data and 'Linux Source' in data
    assert '监控恢复复用原任务步骤' in data
    assert '查询完成不等于分析完成' in data


def test_architecture_views_render_as_local_svg():
    for source_name in ARCHITECTURE_VIEWS.values():
        source = (ROOT / 'docs/architecture' / source_name).read_text(encoding='utf-8')
        svg = ET.fromstring(render_topology(source, source_name=source_name))
        assert svg.attrib['data-topology-source'] == source_name


def test_architecture_page_script_is_external_for_strict_csp():
    content = (ROOT / 'web/templates/architecture.html').read_text(encoding='utf-8')
    assert '/static/js/pages/architecture-view.js' in content
    assert '<script>' not in content
    script = (ROOT / 'web/static/js/pages/architecture-view.js').read_text(encoding='utf-8')
    shared = (ROOT / 'web/static/js/embedded-workspace.js').read_text(encoding='utf-8')
    assert '/static/js/embedded-workspace.js' in content
    assert content.index('/static/js/embedded-workspace.js') < content.index('/static/js/pages/architecture-view.js')
    tabs = (ROOT / 'web/static/js/workspace-tabs.js').read_text(encoding='utf-8')
    assert content.index('/static/js/workspace-tabs.js') < content.index('/static/js/embedded-workspace.js')
    assert 'GmsWorkspaceTabs?.handlePrimaryKeydown' in shared
    for token in ('ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'):
        assert token in tabs
        assert token not in script
    for token in ('GmsPageRefresh.tabs.selectMarkup', 'GmsPageRefresh.tabs.write'):
        assert token in script
    session = (ROOT / 'web/static/js/browser-session.js').read_text(encoding='utf-8')
    assert "tab.setAttribute('aria-selected'" in session
    assert 'gmsWritePrivateStorage' in session
    for token in ('embedded-focus-active-tab', 'embedded-sidebar-arrow'):
        assert token in shared
        assert token not in script
    assert 'GmsEmbeddedWorkspace.markReady()' in script


def test_architecture_page_uses_shared_styles_and_full_width():
    content = (ROOT / 'web/templates/architecture.html').read_text(encoding='utf-8')
    # Shared styles must preserve the full-width page and strict script policy.
    css = (ROOT / 'web/static/css/architecture-layers.css').read_text(encoding='utf-8')
    v2_css = (ROOT / 'web/static/css/architecture.css').read_text(encoding='utf-8')
    sizing = (ROOT / 'web/static/css/ui-sizing.css').read_text(encoding='utf-8')
    # The architecture iframe uses the shared 8px page-edge primitive.
    # The legacy `main { margin: 0 auto; }` rule was intentionally removed.
    assert '<main class="ui-page-edge">' in content
    assert '--ui-page-edge: 8px;' in sizing
    # The full-width contract lives in the `.architecture-v2 main` rule; assert
    # the declaration instead of one exact rule body, which also carries the
    # scroll ownership of the same element.
    architecture_main = re.search(r'\.architecture-v2 main\{([^}]*)\}', v2_css)
    assert architecture_main, 'missing .architecture-v2 main rule'
    assert 'max-width:none' in architecture_main.group(1)
    assert 'main { max-width' not in css
    assert '<style>' not in content


def test_architecture_registered_as_embedded_tab_focus_frame():
    switching = (ROOT / 'web/static/js/shell/shell-page-switching.js').read_text(encoding='utf-8')
    assert "architecture: 'architecture-iframe'" in switching


def _svg_text(element: ET.Element | None) -> str:
    if element is None:
        return ''
    return ''.join(element.itertext())


def _box(element: ET.Element) -> tuple[float, float, float, float]:
    x, y = float(element.attrib['x']), float(element.attrib['y'])
    return (x, y, x + float(element.attrib['width']), y + float(element.attrib['height']))


def _overlaps(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    gap: float = 0,
) -> bool:
    return not (a[2] + gap <= b[0] or b[2] + gap <= a[0] or a[3] + gap <= b[1] or b[3] + gap <= a[1])


def _points(group: ET.Element) -> list[tuple[float, float]]:
    path = group.find('{http://www.w3.org/2000/svg}path').attrib['d']
    values = [float(item) for item in re.findall(r'-?\d+(?:\.\d+)?', path)]
    return list(zip(values[::2], values[1::2]))


def _hits_box(a, b, box):
    (x1, y1), (x2, y2) = a, b
    left, top, right, bottom = box
    if x1 == x2:
        return left < x1 < right and min(y1, y2) < bottom and max(y1, y2) > top
    return top < y1 < bottom and min(x1, x2) < right and max(x1, x2) > left


def test_diagram_template_keeps_text_and_routes_clear():
    ns = '{http://www.w3.org/2000/svg}'
    dimensions = set()
    for source_name in ARCHITECTURE_VIEWS.values():
        source = (ROOT / 'docs/architecture' / source_name).read_text(encoding='utf-8')
        svg = ET.fromstring(render_topology(source, source_name=source_name))
        _, _, width, height = map(float, svg.attrib['viewBox'].split())
        assert width == 1240 and height <= 640, source_name
        groups = svg.findall(f'{ns}g')
        nodes = {g.attrib['data-node']: _box(g.find(f'{ns}rect')) for g in groups if 'data-node' in g.attrib}
        edges = [g for g in groups if 'data-source' in g.attrib]
        captions = []
        for group in groups:
            text = group.find(f'{ns}text')
            if text is None:
                continue
            is_node = 'data-node' in group.attrib
            size = NODE_FONT_SIZE if is_node else EDGE_FONT_SIZE
            assert text.attrib['font-size'] == str(size)
            assert 'textLength' not in text.attrib and 'transform' not in text.attrib
            rect = _box(group.find(f'{ns}rect'))
            assert 0 <= rect[0] < rect[2] <= width and 0 <= rect[1] < rect[3] <= height
            for line in text.findall(f'{ns}tspan'):
                estimated = _estimate_text_width(_svg_text(line), size)
                assert estimated <= rect[2] - rect[0] - (NODE_PAD_X * 2 if is_node else 16), (
                    f'{source_name}: text overflows: {_svg_text(line)}'
                )
            if is_node:
                dimensions.add((rect[2] - rect[0], rect[3] - rect[1]))
            else:
                captions.append((group, rect))
                points = _points(group)
                assert group.find(f'{ns}rect').attrib['fill'] == 'none'
                nearest = min(
                    max(rect[0] - max(a[0], b[0]), min(a[0], b[0]) - rect[2], 0)
                    + max(rect[1] - max(a[1], b[1]), min(a[1], b[1]) - rect[3], 0)
                    for a, b in pairwise(points)
                )
                assert nearest == 8, f'{source_name}: caption should sit beside its arrow'
                for node in nodes.values():
                    assert not _overlaps(rect, node), f'{source_name}: caption covers a node: {_svg_text(text)}'
        boxes = list(nodes.values()) + [rect for _, rect in captions]
        for i, rect in enumerate(boxes):
            for other in boxes[i + 1:]:
                assert not _overlaps(rect, other), f'{source_name}: diagram boxes overlap'
        for edge in edges:
            points = _points(edge)
            for a, b in pairwise(points):
                assert a[0] == b[0] or a[1] == b[1], f'{source_name}: diagonal arrow'
                for node in nodes.values():
                    assert not _hits_box(a, b, node), f'{source_name}: arrow crosses a node: {edge.attrib}'
                for _group, rect in captions:
                    assert not _hits_box(a, b, rect), f'{source_name}: arrow crosses a caption: {edge.attrib}'
    assert dimensions == {(208, 72)}


def test_web_topology_preserves_every_node_and_directed_edge():
    for source_name in ARCHITECTURE_VIEWS.values():
        _assert_graph_preserved(source_name)


def _assert_graph_preserved(source_name):
    source = (ROOT / 'docs/architecture' / source_name).read_text(encoding='utf-8')
    nodes, edges = parse_topology(source)
    svg = ET.fromstring(render_topology(source, source_name))
    stem = source_name.removesuffix('-topology.mmd')
    marker = 'topology-arrow' if stem == 'platform' else f'topology-{stem}-arrow'
    groups = svg.findall('{http://www.w3.org/2000/svg}g')
    rendered_nodes = {
        group.attrib['data-node']: _svg_text(group.find('{http://www.w3.org/2000/svg}text'))
        for group in groups
        if 'data-node' in group.attrib
    }
    rendered_edges = [
        (
            group.attrib['data-source'],
            group.attrib['data-target'],
            _svg_text(group.find('{http://www.w3.org/2000/svg}text')),
            group.attrib['data-edge-style'],
        )
        for group in groups
        if 'data-source' in group.attrib
    ]
    assert rendered_nodes == nodes
    assert rendered_edges == edges
    # 单向边与实线回报通道用蓝色箭头；虚线命令通道用紫色专属箭头。
    expected_markers = {
        (start, end): (f'url(#{marker}-cmd)' if style == '-.->' else f'url(#{marker})')
        for start, end, _, style in edges
    }
    assert {
        (group.attrib['data-source'], group.attrib['data-target']): group.find(
            '{http://www.w3.org/2000/svg}path'
        ).attrib['marker-end']
        for group in groups
        if 'data-source' in group.attrib
    } == expected_markers

def test_eight_views_use_one_visual_scene_without_duplicate_expanders():
    page = (ROOT / 'web/templates/architecture.html').read_text(encoding='utf-8')
    renderer = (ROOT / 'web/static/js/pages/architecture-scenes.js').read_text(encoding='utf-8')
    data = (ROOT / 'web/static/js/pages/architecture-scene-data.js').read_text(encoding='utf-8')
    css = (ROOT / 'web/static/css/architecture-scenes.css').read_text(encoding='utf-8')
    assert '<body class="architecture-v2">' in page
    assert 'workspace-tabs.css' in page
    assert 'architecture-scenes.css' in page
    assert 'architecture-scene-data.js' in page
    assert 'architecture-scenes.js' in page
    assert page.count('data-arch-pane=') == len(ALL_WEB_VIEWS)
    assert page.count('arch-v2-flow-bottom') == len(ALL_WEB_VIEWS)
    assert '<details' not in page and '{{' not in page
    for view in ALL_WEB_VIEWS:
        assert (f"'{view}':" in data or f'{view}:' in data), view
    assert '<p class="lead">' not in page
    assert 'arch-v2-heading' not in page
    assert 'arch-v2-intro' not in page
    assert '逻辑架构示意 · 不代表实时健康状态' not in page
    assert 'function fitScenes()' in renderer
    assert "canvas.style.zoom" in renderer
    assert 'function contentBounds(canvas,includeLabels=true)' in renderer
    assert 'shape.getBBox()' in renderer
    assert 'graph.w||1200' in renderer
    assert 'scaleX(' not in renderer
    assert 'min-height:535px' not in css
    assert "getPropertyValue('--scene-content-inset')" in renderer
    assert '--scene-content-inset:32px' in css
    assert '--scene-content-inset:24px' in css
    assert '--scene-content-inset:16px' in css
    assert 'flex:none;margin:auto' in css
    assert 'arch-scene-controller-emblem' not in renderer + css
    assert 'arch-v2-bottom--platform' not in page + renderer + css
    assert 'arch-scene-platform-bottom' not in page + renderer + css
    assert "if(id==='platform')" not in renderer
    assert '.workspace-tab{' not in css and '.workspace-tabs{' not in css


def test_scene_data_respects_poll_and_worker_source_boundaries():
    data = (ROOT / 'web/static/js/pages/architecture-scene-data.js').read_text(encoding='utf-8')
    for token in ('Poll / 命令', 'Poll / attach', 'Poll 响应 / attach', '二选一接入',
                  '本地 Worker / Windows Source', 'Redmine 后台执行',
                  '设备执行 Worker', '按需登记 / 分析'):
        assert token in data, token
    assert "'M650 166 H549','report','Poll / ACK'" in data
    assert "'M650 298 H549','report','Poll / ACK'" in data


def test_scene_markers_reverse_at_start_and_nodes_retain_icons():
    js = (ROOT / 'web/static/js/pages/architecture-scenes.js').read_text(encoding='utf-8')
    css = (ROOT / 'web/static/css/architecture-scenes.css').read_text(encoding='utf-8')
    assert 'auto-start-reverse' in js
    assert 'arch-scene-node-icon .arch-scene-icon' in css
    assert 'arch-scene-lane' in css

def test_agent_runtime_is_not_embedded_in_controller_scene():
    data = (ROOT / 'web/static/js/pages/architecture-scene-data.js').read_text(encoding='utf-8')
    for token in ('Controller / 工具网关', 'kkagent / CLI', 'Service Token',
                  '权限与审计', 'Redmine 后台执行', '设备执行 Worker'):
        assert token in data, token

def test_architecture_routes_have_fixed_size_arrowheads_and_soft_elbows():
    js = (ROOT / 'web/static/js/pages/architecture-scenes.js').read_text(encoding='utf-8')
    css = (ROOT / 'web/static/css/architecture-scenes.css').read_text(encoding='utf-8')
    assert 'markerUnits="userSpaceOnUse"' in js
    assert 'function roundedRoute(value)' in js
    assert "d+=' L'+fmt(x1)" in js
    assert 'arch-scene-path-halo--command' not in css
    assert 'arch-scene-path-halo--report' not in css
    assert 'arch-scene-ground' not in css
    assert 'arch-scene-path-halo' not in js
    assert 'arch-scene-ground' not in js
    assert 'stroke-width:1.9;filter:none' in css


def test_scene_edges_leave_minimum_arrow_clearance():
    """Compact nodes must still leave readable links between ports.

    The authored M/H/V source paths are axis-aligned and use scene-space
    coordinates. The renderer adds 5px endpoint insets and smooth elbows.
    """
    data = (ROOT / 'web/static/js/pages/architecture-scene-data.js').read_text(encoding='utf-8')
    routes = re.findall(r"\['(M\d+ \d+(?: [HV]\d+)*)','(?:data|command|report|both)'", data)
    assert len(routes) >= 72, 'expected all eight scenes, not a partial extraction'
    for route in routes:
        values = re.findall(r'[MHV]|\d+', route)
        assert values[0] == 'M'
        x, y = int(values[1]), int(values[2])
        total = 0
        for op, value in zip(values[3::2], values[4::2]):
            target = int(value)
            if op == 'H':
                total += abs(target - x)
                x = target
            else:
                assert op == 'V', f'unexpected diagonal route: {route}'
                total += abs(target - y)
                y = target
        assert total >= 55, f'arrow too short ({total}px): {route}'


def test_report_receives_centered_direct_arrow_from_worker_results():
    data = (ROOT / 'web/static/js/pages/architecture-scene-data.js').read_text(encoding='utf-8')
    assert "['logs','Worker 原生结果','results / logs','chart','channel',965,58,214,184" in data
    assert "['report','报告浏览 / 登记','按需登记 / 分析','book','external',965,310,214,184" in data
    assert "['M1072 242 V310','report','结果索引'" in data


def test_diagnostic_topology_preserves_knowledge_and_execution_boundaries():
    source = (ROOT / 'docs/architecture/agent-analysis-topology.mmd').read_text(encoding='utf-8')
    nodes, edges = parse_topology(source)
    assert '背景知识' in nodes['Knowledge']
    assert ('Knowledge', 'Review', '背景知识', '-->') in edges
    assert '证据门禁' in nodes['Review'] and '结论复核' in nodes['Review']
    data = (ROOT / 'web/static/js/pages/architecture-scene-data.js').read_text(encoding='utf-8')
    for term in ('Evidence Gate', 'Claim Review', 'background', 'Android Internals Wiki',
                 'Android CDD / Web', 'owner 授权 PDF / HTML', '不进入公共索引',
                 '结论与建议（非执行）', '设备操作须另行授权', '诊断结果消费'):
        assert term in data, term


def test_web_firmware_and_platform_preserve_execution_ownership():
    data = (ROOT / 'web/static/js/pages/architecture-scene-data.js').read_text(encoding='utf-8')
    assert "'M335 196 H285 V402 H234','command','受控协同'" in data
    firmware = data.split(' firmware: {', 1)[1].split(" 'test-flow': {", 1)[0]
    assert "['local_w','本地 USB Worker'" in firmware
    assert "['win_src','Windows Source Agent'" in firmware
    assert "['source_dev','Source 物理设备'" in firmware
    assert 'Linux USB/IP 整包烧写不支持' in firmware
    assert '重建 USB/IP' in firmware


def test_scene_routes_attach_to_nodes_and_keep_all_labels_visible():
    data = (ROOT / 'web/static/js/pages/architecture-scene-data.js').read_text(encoding='utf-8')
    for view in ALL_WEB_VIEWS:
        key = f"'{view}':" if '-' in view else f'{view}:'
        scene = data.split(key, 1)[1].split('legend:', 1)[0]
        nodes = [tuple(map(int, match)) for match in re.findall(
            r"^\s*\['[^']+','[^']+','[^']+','[^']+','[^']+',(\d+),(\d+),(\d+),(\d+),",
            scene, re.MULTILINE)]
        boxes = [(x, y, x + w, y + h) for x, y, w, h in nodes]
        routes = re.findall(
            r"\['(M\d+ \d+(?: [HV]\d+)*)','(?:data|command|report|both)','([^']+)',(\d+),(\d+)(?:,\{[^}]+\})?\]",
            scene)
        assert boxes and routes, view
        labels = []
        for route, label, lx, ly in routes:
            parts = re.findall(r'[MHV]|\d+', route)
            x, y = map(int, parts[1:3])
            points = [(x, y)]
            for op, value in zip(parts[3::2], parts[4::2]):
                x, y = (int(value), y) if op == 'H' else (x, int(value))
                points.append((x, y))
            for px, py in (points[0], points[-1]):
                assert any((px in (left, right) and top <= py <= bottom) or
                           (py in (top, bottom) and left <= px <= right)
                           for left, top, right, bottom in boxes), (view, route)
            for a, b in pairwise(points):
                assert not any(_hits_box(a, b, box) for box in boxes), (view, route)
            width = min(190, max(46, 14 + sum(12 if ord(ch) > 127 else 7 for ch in label)))
            lx, ly = int(lx), int(ly)
            rect = (lx - width / 2, ly - 15, lx + width / 2, ly + 6)
            assert not any(_overlaps(rect, box) for box in boxes), (view, label)
            assert not any(_overlaps((rect[0]-5, rect[1]-3, rect[2]+5, rect[3]+3), box)
                           for box in labels), (view, label)
            labels.append(rect)


def test_identity_and_knowledge_topologies_preserve_authorization_boundaries():
    sources = ROOT / 'docs' / 'architecture'
    nodes, edges = parse_topology((sources / 'identity-topology.mmd').read_text(encoding='utf-8'))
    assert all(term in nodes['Identity'] for term in ('User', 'Actor', 'Owner', 'Host'))
    assert ('Machine', 'Identity', '受控凭据', '-.->') in edges
    assert ('Permission', 'Business', '权限门禁', '-.->') in edges
    assert ('Business', 'Private', 'Owner', '-->') in edges
    assert ('Business', 'Public', '公共权限', '-->') in edges
    nodes, edges = parse_topology((sources / 'knowledge-assistant-topology.mmd').read_text(encoding='utf-8'))
    assert 'Owner' in nodes['Private'] and '独立属主' in nodes['Public']
    assert ('Index', 'Retrieve', '范围内召回', '-->') in edges
    assert ('Assistant', 'Retrieve', '查询', '-.->') in edges
    assert ('Evidence', 'Answer', '引用核验', '-->') in edges
    data = (ROOT / 'web/static/js/pages/architecture-scene-data.js').read_text(encoding='utf-8')
    for term in ('公共知识库仅管理员可维护', '不进入公共索引', '证据不足', 'Host ID 仅按需'):
        assert term in data


def test_fourteen_views_enforce_code_truth_and_safety_invariants():
    data = (ROOT / 'web/static/js/pages/architecture-scene-data.js').read_text(encoding='utf-8')
    required_terms = (
        'review_required',
        'safe_release',
        'session_id + connection_generation',
        'device_claims.generation',
        'TaskProfile',
        'local_only=True',
        'ProviderCircuitBreaker',
        'mark-and-sweep',
        'Fernet',
        'artifact-stage',
        'JADX',
        'DiagnosisReadModel',
        'serve-time',
        'suggested_reply',
        'Version Match',
        'AI Execution Ledger',
        'GatewayResponse',
        'status_snapshot',
        'adb-hub',
        'PlanSchedule',
        'RetryPolicy',
        'test_result_failures_suite.html',
        'fuse_rankings',
    )
    for term in required_terms:
        assert term in data, f'missing architectural invariant: {term}'
    forbidden_claims = (
        '租约到期自动释放设备锁',
        '看门狗强制释放',
        '可视化编排编译-烧写-测试',
        '签发一次性或短时下载 Token',
        '一键关联或草拟 Redmine 缺陷单',
        '首台验证失败时暂停扩散',
        '对称加密落库存储',
        'Cron 夜间',
        '写入 DiagnosisReadModel',
    )
    for claim in forbidden_claims:
        assert claim not in data, f'forbidden fabricated claim present: {claim}'
