import re
import unittest
from html.parser import HTMLParser
from pathlib import Path

from tests.contract.snapshot_tools import read_page_scripts, read_shell_template


# 事件名与 tests/test_inline_handler_ratchet.py 的 INLINE_HANDLER_RE 保持
# 一致（act-bridge 支持的全集，含 = 两侧空白），防止新事件名（如
# keypress/toggle）绕过解析校验却仍受 CSP 限制。
CALL_ATTR_RE = re.compile(
    r'\bon(?:click|change|input|submit|keydown|keyup|keypress|load|error|'
    r'mouseover|mouseout|focus|blur|dblclick|dragstart|dragend|dragover|'
    r'dragenter|drop|toggle|contextmenu|scroll)\s*=\s*["\']([^"\']+)["\']'
)
# act-bridge 委托目标：data-click="fnName" 等（值为函数名，非表达式）。
DELEGATED_TARGET_RE = re.compile(
    r'data-(?:click|change|input|submit|keydown|keyup|keypress|dblclick|'
    r'dragstart|dragend|dragover|dragenter|drop|toggle|blur|focus|error|load|'
    r'mouseover|mouseout)=["\']'
    r'([A-Za-z_$][\w$]*)["\']'
)
FUNCTION_RE = re.compile(r'\bfunction\s+([A-Za-z_$][\w$]*)\s*\(')
WINDOW_ASSIGN_RE = re.compile(r'\bwindow\.([A-Za-z_$][\w$]*)\s*=')
CONST_FUNCTION_RE = re.compile(
    r'\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*'
    r'(?:async\s*)?(?:function\b|\([^)]*\)\s*=>|[A-Za-z_$][\w$]*\s*=>)'
)
BUILTINS = {
    "Array",
    "Boolean",
    "Date",
    "JSON",
    "Math",
    "Number",
    "Object",
    "Promise",
    "String",
    "alert",
    "clearTimeout",
    "confirm",
    "console",
    "decodeURIComponent",
    "document",
    "encodeURIComponent",
    "event",
    "fetch",
    "if",
    "navigator",
    "setTimeout",
    "this",
    "window",
}


def read_text(path: str) -> str:
    if path == "web/shell/shell.html":
        return read_shell_template()
    if path == "features/redmine/ui/page.js":
        return read_page_scripts("features/redmine/ui/page.html")
    if path == "features/automation/ui/page.js":
        # 2026-09-30 automation 领域拆分：page.js 变成入口 chunk，域逻辑在
        # 同目录兄弟 chunk（page.html 按 script 顺序引用）；拼接读取与
        # redmine 既有特判一致，断言盯得住拆分后的全部源码。
        return read_page_scripts("features/automation/ui/page.html")
    return Path(path).read_text(encoding="utf-8", errors="ignore")


def read_shell_bundle() -> str:
    """shell.html 及其外置脚本（CSP 前置迁移后 shell 主脚本已拆分到
    web/static/js/shell/shell-*.js）。断言面向"shell 前端整体"，
    组合读取避免迁移后断言盯不住源码；仅纳入模板实际引用的 shell
    脚本，孤儿文件不能替 wiring 断言兜底。"""
    html = read_shell_template()
    parts = [html]
    sources = re.findall(
        r'<script\b[^>]*\bsrc=["\']([^"\']+)["\']', html, re.IGNORECASE
    )
    for source in sources:
        source_path = source.split("?", 1)[0]
        if not source_path.startswith("/static/js/shell/"):
            continue
        js_file = Path("web/static") / source_path.removeprefix("/static/")
        if js_file.is_file():
            parts.append(read_text(str(js_file)))
    return "\n".join(parts)


def read_all_frontend_js() -> str:
    """Read navigation.js + shell modules + all page modules as one string."""
    parts = [read_text("web/static/js/navigation.js")]
    shell_dir = Path("web/static/js/shell")
    if shell_dir.is_dir():
        for js_file in sorted(shell_dir.glob("*.js")):
            parts.append(read_text(str(js_file)))
    pages_dir = Path("web/static/js/pages")
    if pages_dir.is_dir():
        for js_file in sorted(pages_dir.glob("*.js")):
            parts.append(read_text(str(js_file)))
    return "\n".join(parts)


def read_common_css() -> str:
    """shell 通用样式表：common.css 已按顶层分节边界拆分为 4 个连续分块
    （common-components/-layout/-page.css，按 link 顺序空串拼接即等价原
    文件逐字节）。断言面向"通用样式整体"，组合读取避免拆分后断言盯不
    住源码；仅纳入模板实际引用的 common 分块，孤儿文件不兜底。"""
    html = read_shell_template()
    parts = []
    for href in re.findall(
        r'<link\b[^>]*\bhref=["\']([^"\']+)["\']', html, re.IGNORECASE
    ):
        href_path = href.split("?", 1)[0]
        if not href_path.startswith("/static/css/common"):
            continue
        css_file = Path("web/static") / href_path.removeprefix("/static/")
        if css_file.is_file():
            parts.append(read_text(str(css_file)))
    return "".join(parts)


def declared_functions(text: str) -> set[str]:
    return (
        set(FUNCTION_RE.findall(text))
        | set(WINDOW_ASSIGN_RE.findall(text))
        | set(CONST_FUNCTION_RE.findall(text))
        | BUILTINS
    )


def inline_handler_calls(text: str) -> list[tuple[str, str]]:
    calls = []
    for body in CALL_ATTR_RE.findall(text):
        for name in re.findall(r'(?<![\.\w$])([A-Za-z_$][\w$]*)\s*\(', body):
            if name not in BUILTINS:
                calls.append((name, body))
    return calls


class FilePickerNestingParser(HTMLParser):
    """Identify delegated chooser triggers wrapping their own input."""

    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input",
            "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self):
        super().__init__()
        self.stack = []
        self.conflicts = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "input" and attributes.get("type", "").lower() == "file":
            input_id = attributes.get("id")
            if input_id and any(
                parent.get("data-click") == "_actClickById"
                and parent.get("data-a0") == input_id
                for _, parent in self.stack
            ):
                self.conflicts.append((input_id, self.getpos()[0]))
        if tag not in self.VOID:
            self.stack.append((tag, attributes))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self.VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                del self.stack[index:]
                break


class FrontendIntegrityTests(unittest.TestCase):
    def test_delegated_file_picker_does_not_wrap_its_native_input(self):
        # Scan shell and feature HTML, including templates not currently mounted.
        # Dynamic JS-built dialogs are covered by native chooser runtime tests.
        paths = [*Path("web/shell").rglob("*.html"), *Path("features").rglob("*.html")]
        self.assertTrue(paths)
        conflicts = []
        for path in paths:
            parser = FilePickerNestingParser()
            parser.feed(path.read_text(encoding="utf-8"))
            conflicts.extend(f"{path}:{line}: {input_id}" for input_id, line in parser.conflicts)
        self.assertEqual(conflicts, [])

    def test_anchor_badges_consume_evidence_level_not_verified(self):
        """ADR 0014 锚点徽标消费后端真实产出的 evidence_level 三态。

        回归钉：后端 anchor_verification 从不产出 ``verified`` 键（单测
        assertNotIn 钉死），徽标读错字段名会让三态在唯一消费 UI 上全部
        退化为灰色"未验证"且测试不可见（全局审查 P0）。
        """
        page = read_text("web/static/js/pages/report-failure-workbench.js")
        self.assertNotIn("v.verified", page)
        self.assertIn("evidence_level", page)
        self.assertIn("path_matched", page)
        self.assertIn("path_missing", page)
        # 回挂键必须与后端 (repo, path) 复合键一致，防止同 path 异 repo
        # 交叉绑定。
        self.assertIn("${v.anchor.repo || ''}/${v.anchor.path || ''}", page)

    def test_daily_brief_analysis_button_has_a_global_modal_handler(self):
        page = (
            read_text("features/redmine/ui/page.html")
            + "\n"
            + read_text("features/redmine/ui/page.js")
        )

        self.assertIn('data-click="showDailyBriefIssue"', page)
        self.assertIn("window.showDailyBriefIssue = showDailyBriefIssue;", page)
        reader = read_text("features/redmine/ui/core.js")
        self.assertIn("EmbeddedModalController.registerDynamic(modal,", reader)
        self.assertIn("showDailyBriefAnalysisModal(modal);", read_text("features/redmine/ui/daily-brief.js"))

    def test_admin_elevation_survives_page_and_tab_initialization_until_ttl(self):
        api = read_text("web/static/js/api.js")

        auth_start = api.index("async function ensureAuthenticatedBeforeAppStart()")
        auth_end = api.index("function applyRoleBasedUiAccess()", auth_start)
        auth_source = api[auth_start:auth_end]
        self.assertIn("const status = await fetchAuthStatus();", auth_source)
        self.assertNotIn("/api/auth/elevation/reset", api)
        self.assertNotIn("resetElevationForNewBrowserTab", api)

    def test_cluster_dashboard_excludes_offline_devices_from_distribution(self):
        cluster_page = read_page_scripts("features/cluster/ui/page.html")
        semantics = read_text("web/static/js/shell/status-semantics.js")
        dash_states_start = semantics.index("const CLUSTER_DASH_STATES =")
        dash_states_end = semantics.index("]);", dash_states_start)

        self.assertIn(
            "const dashboardDevices=state.devices.filter(d=>d.state!=='offline')",
            cluster_page,
        )
        self.assertNotIn("'offline'", semantics[dash_states_start:dash_states_end])
        self.assertIn("window.GmsStatusSemantics?.CLUSTER_DASH_STATES", cluster_page)
        # 设备分布由环形图改为按 Worker 堆叠条，仍必须排除离线设备。
        self.assertIn(
            "String(d.state||'').toLowerCase()!=='offline'",
            cluster_page,
        )
        self.assertIn(
            "设备状态分布 (${active.length})",
            cluster_page,
        )
        self.assertIn(
            "String(device.state||'').toLowerCase()!=='offline'&&matches",
            cluster_page,
        )
        self.assertIn("暂无匹配的在线设备", cluster_page)

    def test_host_pages_share_short_lived_cluster_directory(self):
        shell = read_shell_bundle()
        workspace_devices = read_text("web/static/js/shell/workspace-devices.js")
        terminal = read_text("web/static/js/shell/shell-terminal.js")
        terminal_start = terminal.index("async function loadTerminalClusterHosts()")
        terminal_end = terminal.index("function applyTerminalHost", terminal_start)

        self.assertIn("async function loadClusterHostDirectory(force = false)", shell)
        self.assertIn(
            "const directoryHosts = await loadClusterHostDirectory()", terminal
        )
        self.assertNotIn("fetch('/api/cluster/hosts'", terminal[terminal_start:terminal_end])
        self.assertIn("hosts = await window.loadClusterHostDirectory()", workspace_devices)

    def test_page_initialization_is_deduplicated_and_rejections_are_handled(self):
        shell = read_shell_bundle()

        # 页面初始化统一走 GmsPageLifecycle：新导航取消旧初始化（去重），
        # 认证等待可被取消，异常按“取消 vs 真实失败”区分处理。
        self.assertIn(
            "const context = {\n"
            "                page: pageName, controller: new AbortController(), status: 'loading',\n"
            "                scope: window.GmsResources.scope('page:' + pageName)\n"
            "            };",
            shell,
        )
        self.assertIn("window.GmsPageLifecycle.cancel();", shell)
        self.assertIn("runPageInitializers(pageName, signal)", shell)
        self.assertIn("if (isApiRequestCancelled(error, signal))", shell)
        self.assertIn("initializePageSafely(pageName)", shell)
        # 首次呈现和刷新恢复经由 switchPage 进入同一初始化路径。
        boot = read_text("web/static/js/shell/shell-main.js")
        self.assertIn("switchPage(targetPage, null, {initial: true})", boot)
        self.assertNotIn("initializePageSafely(", boot)
        self.assertNotIn("dataset.lazyLoadedAt", shell)
        self.assertIn(
            "const signal = AbortSignal.any([\n"
            "                context.controller.signal, context.scope.signal, ...(documentSignal ? [documentSignal] : [])\n"
            "            ]);",
            shell,
        )

    def test_shell_stops_boot_when_navigation_bundle_is_unavailable(self):
        shell = read_shell_bundle()
        navigation = read_text("web/static/js/navigation.js")

        self.assertIn("window.GmsNavigationReady !== true", shell)
        self.assertTrue(
            navigation.rstrip().endswith("window.GmsNavigationReady = true;")
        )

    def test_system_status_pages_use_consistent_chinese_loading_copy(self):
        for path in (
            "features/gms/ui/page.html",
        ):
            with self.subTest(path=path):
                text = read_text(path)
                self.assertNotIn("Loading...", text)
                self.assertIn("加载中…", text)

    def test_report_page_reuses_recent_data_and_parallelizes_initial_requests(self):
        reports = read_text("web/static/js/pages/test-reports.js")
        navigation = read_text("web/static/js/navigation.js")
        shell = read_shell_bundle()

        self.assertIn("const REPORTS_REENTRY_CACHE_MS = 10000", reports)
        self.assertIn("const [data] = await Promise.all([", reports)
        self.assertIn("reportsLastQueryKey === queryKey", reports)
        self.assertIn("window.clusterWorkersSnapshot", reports)
        self.assertIn("if (reportsRequests.has(url))", reports)
        self.assertIn("window.preloadTestReports = preloadTestReports", reports)
        self.assertIn("scheduleDeferredPagePreload(initialPage)", navigation)
        self.assertIn("const clusterModeReady = initializeClusterMode()", navigation)
        self.assertIn("await Promise.all([clusterModeReady, configReady])", navigation)
        self.assertRegex(shell, r'/static/js/pages/test-reports\.js')
        self.assertRegex(shell, r'/static/js/navigation\.js')
        self.assertIn("testTypeLower === 'apts'", navigation)
        self.assertIn("APTS使用GTS测试套件", navigation)
        self.assertIn("testTypeLower === 'gts-interactive'", navigation)
        self.assertIn("GTS-INTERACTIVE使用GTS测试套件", navigation)
        test_shell = read_text("web/shell/pages/test.html")
        self.assertIn('<option value="GTS-INTERACTIVE">GTS-INTERACTIVE</option>', test_shell)

    def test_server_file_browser_uses_resolved_suite_path(self):
        navigation_text = read_all_frontend_js()

        self.assertIn("state.config?.effective_ubuntu_user", navigation_text)
        self.assertIn("state.config?.effective_suites_path", navigation_text)
        self.assertIn("await loadFileDirectory(rememberedFileBrowserPath(path))", navigation_text)
        self.assertIn("path: getDefaultSuitesPath()", navigation_text)
        self.assertEqual(
            len(re.findall(
                r"/home/\$\{(?:defaultUser|getDefaultUbuntuUser\(\))\}/GMS-Suite",
                navigation_text,
            )),
            1,  # the fallback inside getDefaultSuitesPath itself
        )

    def test_main_app_inline_handlers_resolve_to_global_functions(self):
        main_text = read_shell_bundle()
        script_paths = list(Path("web/static/js").glob("*.js"))
        script_paths.extend(Path("web/static/js/shell").glob("*.js"))
        script_paths.extend(Path("web/static/js/pages").glob("*.js"))
        script_text = "\n".join(path.read_text(encoding="utf-8", errors="ignore") for path in script_paths)
        combined = main_text + "\n" + script_text
        funcs = declared_functions(combined)

        missing = sorted({f"{name}: {body}" for name, body in inline_handler_calls(main_text) if name not in funcs})

        self.assertEqual(missing, [])

    def test_act_bridge_targets_resolve_to_globals(self):
        """act-bridge 委托目标（data-click/data-change/...）必须解析到全局函数。

        inline onXXX 已全部迁移为 act-bridge 声明式属性（CSP 收紧前置），
        分发时按名称查 window；这里静态校验所有页面引用的目标都有定义
        （含惰性 window.* 赋值），防止点击时才在控制台报 no function。
        """
        # 嵌入式页面脚本 + shell 全部 JS + shell.html
        sources = [read_shell_bundle()]
        for base in (
            Path("web/static/js"),
            Path("features/redmine/ui"),
            Path("features/automation/ui"),
            Path("features/cluster/ui"),
            Path("features/devices/ui"),
            Path("features/gerrit/ui"),
            Path("features/gms/ui"),
        ):
            sources.extend(
                read_text(str(p))
                for p in sorted(base.rglob("*.js"))
                if "vendor" not in p.parts
            )
        combined = "\n".join(sources)
        funcs = declared_functions(combined)

        missing = sorted(set(DELEGATED_TARGET_RE.findall(combined)) - funcs)
        self.assertEqual(
            missing, [], "act-bridge 委托目标未定义（运行时会 console.error 并让 E2E 变红）"
        )

    def test_embedded_dashboard_inline_handlers_resolve_locally(self):
        for label, paths in [
            (
                "redmine",
                [
                    "features/redmine/ui/page.html",
                    "features/redmine/ui/page.js",
                ],
            ),
            # CSP 前置迁移：gerrit/update-monitor/mainline 脚本外置 page.js。
            (
                "gerrit",
                [
                    "features/gerrit/ui/page.html",
                    "features/gerrit/ui/page.js",
                ],
            ),
            (
                "mainline",
                [
                    "features/gms/ui/page.html",
                    "features/gms/ui/page.js",
                ],
            ),
            (
                "automation",
                [
                    "features/automation/ui/page.html",
                    "features/automation/ui/page.js",
                ],
            ),
            (
                "cluster",
                [
                    "features/cluster/ui/page.html",
                    "features/cluster/ui/page.js",
                ],
            ),
        ]:
            with self.subTest(page=label):
                text = "\n".join(read_text(path) for path in paths)
                funcs = declared_functions(text)
                missing = sorted({f"{name}: {body}" for name, body in inline_handler_calls(text) if name not in funcs})

                self.assertEqual(missing, [])

    def test_cluster_admission_label_renders_reasons(self):
        """Cluster 派发阻断标签必须携带原因（fcba5c1 admission 统一的 UI 面）。

        admission_reasons 由后端 worker_admission_state 产出；UI 侧的
        原因词表与拼接函数丢失时，"已阻止派发"会退化成裸布尔文案，
        CI 需要能捕获（外审：文案回归此前无断言固定）。
        """
        management = read_text("features/cluster/ui/management.js")
        self.assertIn("ADMISSION_REASON_LABELS", management)
        for reason in (
            "offline", "draining", "low_disk", "low_memory",
            "max_jobs", "external_tradefed",
        ):
            self.assertIn(f"{reason}:", management)
        self.assertIn("worker.admission_reasons||[]", management)
        self.assertIn("admissionReasonSuffix(worker)", management)
        self.assertIn("已阻止派发", management)

    def test_cluster_dashboard_has_stable_refresh_and_safe_dynamic_actions(self):
        html = read_text("features/cluster/ui/page.html")
        # 拆分为 chunk 后断言面覆盖 page.html 声明的全部脚本（与 redmine
        # 同模式，见 snapshot_tools.read_page_scripts）。
        script = read_page_scripts("features/cluster/ui/page.html")

        for control_id in ("refresh", "reload-library"):
            self.assertRegex(
                html,
                rf'id="{control_id}" class="[^"]*refresh-action[^"]*',
            )
        # 顶部操作区与 Tab 同行（Redmine 看板同构）：管理 Tab 的搜索与
        # 添加主机由 selectClusterDashboardTab 按 active tab 切显隐。
        self.assertRegex(html, r'class="dash-tabs-actions(?: [^"]+)?"')
        self.assertIn('id="show-onboarding"', html)
        self.assertIn('class="section-head-copy"', html)
        self.assertIn('id="cluster-search"', html)
        self.assertIn('id="job-status-filter"', html)
        self.assertIn('<th>任务</th><th>用户</th><th>Worker</th>', html)
        self.assertIn("if(refreshPromise)return await refreshPromise", script)
        self.assertIn("Promise.allSettled", script)
        self.assertIn("'/api/cluster/jobs?include_active=true'", script)
        self.assertIn("Boolean(job.monitor_only)", script)
        self.assertIn('data-action="redeploy-worker"', script)
        self.assertNotIn('onclick="redeployWorker(', script)
        self.assertIn("function setClusterRefreshBusy(busy)", script)
        # busy 只切 disabled/aria-busy；重写 textContent 会吞掉按钮里的 SVG 图标。
        self.assertIn("button.setAttribute('aria-busy',busy?'true':'false')", script)
        # 概览 Tab 刷新时强制重拉趋势数据（合并原 dash-refresh-charts 语义）。
        self.assertIn("if(document.querySelector('.dash-tab.active')?.dataset.dashTab==='dashboard')dashTrendLastFetch=0;refresh(true)", script)
        self.assertIn("scheduleDashboardChartsResize", script)
        self.assertIn("state.status.enabled&&clusterWorkspace.scope_mode==='cluster'", script)
        self.assertIn("renderModeStatus();", script)
        self.assertNotIn("renderJobForm()", script)
        self.assertNotIn('集群模式已启用 · 本机', script)
        self.assertNotIn('集群能力已启用', script)
        self.assertIn('>测试终端日志 (${esc(formatBytes(stdout.size_bytes))})</a>', script)
        self.assertIn('data-action="open-job-report-file"', script)
        self.assertIn('data-action="download-job-report"', script)
        self.assertIn("window.parent.downloadReport", script)
        self.assertIn("window.parent.openReportSuiteDirectory", script)
        self.assertIn("test_result_failures_suite.html", script)
        self.assertNotIn("job-artifact-card", script)
        self.assertIn("redmine_issue_id:job.request?.redmine_issue_id||'',origin_page:'cluster'", script)
        self.assertIn("window.GmsEmbeddedWorkspace?.navigate('reports',context)", script)

        navigation = read_all_frontend_js()
        self.assertIn("const filePath = targetFile ? `${targetPath}/${targetFile}` : '';", navigation)
        self.assertIn("setSuiteBrowserHighlightedPath(filePath)", navigation)
        self.assertIn(
            "const explicitTestNavigation = contextSource === 'navigate' && context.origin_page === 'test'",
            navigation,
        )
        self.assertIn("if (explicitTestNavigation && contextJobId)", navigation)

    def test_opengrok_tool_icon_does_not_probe_the_external_service(self):
        shell = read_shell_bundle()
        icon_auto = read_text("web/static/js/shell/icon-auto.js")

        self.assertIn("PRODUCT_BRANDING.tool_icon_overrides", icon_auto)
        self.assertIn("const overrideIcon = tool?.title ? PRODUCT_TOOL_ICON_OVERRIDES[tool.title] : '';", icon_auto)
        self.assertNotIn("/default/img/apple-touch-icon.png", shell)
        self.assertNotIn("/default/img/apple-touch-icon.png", icon_auto)

    def test_login_explains_client_ssh_account_and_finishes_identity_prefill(self):
        shell = read_shell_bundle()
        api_script = read_text("web/static/js/shell/auth-gate.js")

        # 简化后每项信息只出现一次：placeholder 给格式示例，help 一句话区分。
        self.assertIn("管理员账号，或 用户名@客户端IP（SSH 账号）。", shell)
        self.assertIn("管理员用平台密码；客户端用 SSH 密码。", shell)
        self.assertIn("identity.includes('@')", api_script)
        self.assertIn("usernameInput.placeholder.includes('正在读取客户端身份')", api_script)
        self.assertIn("此处不使用客户端 SSH 账号", api_script)
        self.assertIn("请输入该客户端账号的 SSH 密码。", api_script)
        self.assertIn("loginHost !== String(result.client_ip || '')", api_script)

    def test_account_switch_modal_keeps_choices_above_concise_help(self):
        markup = read_text("web/shell/dialogs/client-account-switch.html")
        # The switch control is shell-only, so its dialog copy lives with the
        # shell module rather than the startup bundle.
        switch = read_text("web/static/js/shell/account-switch.js")
        styles = read_text("web/static/css/modal-tech-cases.css")

        # Account controls appear immediately after the header; help remains below.
        choices = markup.index('class="client-account-switch-options"')
        status = markup.index('id="client-account-switch-status"')
        identity = markup.index('id="client-account-switch-identity"')
        self.assertLess(choices, status)
        self.assertLess(status, identity)
        self.assertNotIn('class="tech-intro"', markup)
        self.assertNotIn('class="modal-info-text"', markup)
        self.assertIn('仅切换网页登录账号，需输入目标账号密码。', markup)
        self.assertIn('客户端保持不变：', markup)
        self.assertIn('仅切换网页登录账号，需输入目标账号密码。', switch)
        self.assertIn('.tech-dialog--client-account-switch .client-account-switch-help', styles)
        for key in ('admin', 'client'):
            self.assertIn(f'data-a0="{key}"', markup)

    def test_page_title_rows_use_the_shared_header_component(self):
        """页面标题行组件化：几何单点收敛（components/page-header*.html +
        .page-header-row），页面只保留标题文本与动作内容。

        历史：22 页各自内联微调（margin/padding/text-transform）导致标题
        字形顶出现 17/19.4/28px 三种落点。组件化后新增页面不得再写
        section-title 内联样式。"""
        components_dir = Path("web/shell/components")
        for fragment in ("page-header.html", "page-header-actions.html", "page-header-end.html"):
            self.assertTrue((components_dir / fragment).is_file(), fragment)
        css = read_text("web/static/css/common.css")
        self.assertIn(".page-header-row", css)
        # 页面主标题的 18px/24px 语义层级由 typography.css 单点控制。
        self.assertIn("line-height: var(--ui-type-line-page)", css)

        pages = sorted(Path("web/shell/pages").glob("*.html"))
        adopted = [
            page.name for page in pages
            if "components/page-header.html" in page.read_text(encoding="utf-8")
        ]
        expected_exceptions = {"test.html"}  # 面板内小标题（非页级标题行）
        top_level_titles = {
            name for name in {p.name for p in pages} - expected_exceptions
        }
        self.assertEqual(set(adopted), top_level_titles, "标题行必须统一走组件")

        # 回归：组件化页面不得再给 section-title 写内联样式（例外页除外）。
        for page in pages:
            with self.subTest(page=page.name):
                if page.name in expected_exceptions:
                    continue
                self.assertNotIn('class="section-title" style=', page.read_text(encoding="utf-8"))

    def test_firmware_share_copy_explains_public_download(self):
        navigation = read_all_frontend_js()

        self.assertIn("分享链接已复制，无需登录即可打开下载", navigation)
        self.assertNotIn("分享链接已复制，已登录客户端可直接打开下载", navigation)

    def test_firmware_upload_stages_before_burn_and_keeps_errors_retryable(self):
        firmware = read_text("web/static/js/pages/firmware-burn.js")
        chunks = read_text("web/static/js/uploads/chunk-transfer.js")
        shell = read_shell_bundle()

        self.assertIn("window.uploadViaUnifiedTransfer(", firmware)
        self.assertIn("uploadedTransferId = transferSession.transfer_id;", firmware)
        self.assertIn("burnForm.append('transfer_id', uploadedTransferId)", firmware)
        # Chunks/uploads use the shared XHR/fetch transport helpers without raw XMLHttpRequest.
        self.assertNotIn("new XMLHttpRequest()", chunks)
        self.assertEqual(chunks.count("window.gmsCreateXhr()"), chunks.count("await window.gmsSendXhr("))
        self.assertGreater(chunks.count("window.gmsCreateXhr()"), 0)
        self.assertIn("error?.name !== 'AbortError'", chunks)
        self.assertIn("window.GmsApi.requestRaw('/api/transfers'", chunks)
        self.assertIn("/complete", chunks)
        # Source declares the script path; runtime generates its cache tag.
        self.assertRegex(shell, r'/static/js/chunk-upload\.js"')
        self.assertNotIn("普通固件烧写需要 ADB 设备", firmware)
        self.assertRegex(shell, r'/static/js/pages/firmware-burn\.js')
        # 提权过期（403 elevation_required）时：分片不再整块重试，
        # 烧录页弹出管理员提权后续传，elevation 状态检查失败不 fail-open。
        self.assertIn("transferHttpError", chunks)
        self.assertIn("error.elevationRequired", chunks)
        self.assertIn("uploadError?.elevationRequired", chunks)
        self.assertIn("onReElevate", firmware)
        self.assertIn("继续固件上传（管理员验证已过期）", firmware)
        elevation = read_text("web/static/js/pages/auth-elevation.js")
        self.assertIn(
            "_clearLocalElevation();",
            elevation,
        )

    def test_firmware_download_progress_uses_upload_progress_bar_not_log_rows(self):
        websocket = read_text("web/static/js/shell/websocket-manager.js")
        logging_js = read_text("web/static/js/shell/logging.js")

        self.assertIn("function routeFirmwareDownloadProgress", websocket)
        self.assertIn("Download\\s+Image", websocket)
        self.assertIn("updateProgressBar(percentage, '', '固件下载')", websocket)
        self.assertIn("if (routeFirmwareDownloadProgress(data.log))", websocket)
        self.assertIn("function _formatFileProgressElapsed", logging_js)
        self.assertIn("function _formatFileProgressLabel", logging_js)
        self.assertIn("耗时 ${formatted}", logging_js)
        self.assertIn("{ taskKey: title }", logging_js)
        self.assertIn("_clearFileProgressClock(info);", logging_js)
        self.assertIn("info.dataset.liveElapsedStart", logging_js)

    def test_burn_session_silences_duplicate_usb_and_auto_refresh_logs(self):
        """烧写会话期间 devices_changed/自动刷新不重复打印；迁移日志是唯一叙述。

        wait_for_boot 逐事件上报「消失（重枚举中）/adbd 半死/已就绪」，全局
        USB 变化行与 [自动刷新] 行在等待窗口内是同一物理事件的重复叙述；
        手动刷新与烧写会话之外的插拔行为不变。
        """
        burn = read_text("web/static/js/pages/firmware-burn.js")
        websocket = read_text("web/static/js/shell/websocket-manager.js")
        devices = read_text("web/static/js/shell/workspace-devices.js")

        self.assertIn("function isFirmwareBurnSessionActive()", burn)
        self.assertIn("isFirmwareBurnSessionActive()", websocket)
        self.assertIn("isFirmwareBurnSessionActive()", devices)
        self.assertIn("source !== 'manual'", devices)

    def test_gsi_burn_starts_and_stops_fastboot_transition_refresh(self):
        navigation = read_all_frontend_js()

        self.assertIn(
            "stopDeviceProtocolRefresh = startBurnDeviceProtocolRefresh(devices)",
            navigation,
        )
        self.assertIn("stopDeviceProtocolRefresh();", navigation)
        self.assertIn("loadDevices(true, {silent: true})", navigation)

    def test_cluster_mode_switch_stays_on_page_and_desktop_elevates_first(self):
        navigation = read_all_frontend_js()
        shell = read_shell_bundle()

        toggle_start = navigation.index("async function toggleClusterMode()")
        toggle_end = navigation.index("window.toggleClusterMode", toggle_start)
        self.assertNotIn("switchPage('test')", navigation[toggle_start:toggle_end])

        desktop_initializer = """if (pageName === 'desktop') {
                if (!await ensureTerminalElevation(false, '打开主机桌面', '主机桌面')) return;
                signal.throwIfAborted();
                await ensureDesktopInitialized();"""
        self.assertIn(desktop_initializer, shell)

    def test_test_host_uses_one_cluster_worker_selector(self):
        main_text = read_shell_bundle()
        navigation = read_all_frontend_js()

        self.assertEqual(len(re.findall(r'id=["\']cluster-worker["\']', main_text)), 1)
        self.assertNotRegex(main_text, r'id=["\']ubuntu-host["\']')
        self.assertRegex(
            main_text,
            r'<label>测试主机:</label>\s*<select id="cluster-worker"',
        )
        load_start = navigation.index("async function loadClusterWorkers(forceRefresh = false)")
        load_end = navigation.index("async function resolveClusterHost", load_start)
        load_source = navigation[load_start:load_end]
        self.assertNotIn("select.style.visibility", load_source)
        self.assertIn("await initializeClusterMode()", load_source)
        self.assertIn("if (!optionsUnchanged)", load_source)
        self.assertIn("select.value !== selectedWorkerId", load_source)
        self.assertIn("select.dataset.workersLoaded = 'true'", load_source)
        self.assertIn("testHostSelect.disabled = !enabled || !workersLoaded", navigation)
        self.assertIn(
            "currentPage === 'test' && typeof loadClusterWorkers === 'function'",
            navigation,
        )

    def test_skill_toolbar_prefers_installer_and_labels_zip_as_offline_only(self):
        shell = read_shell_bundle()
        navigation = read_all_frontend_js()

        self.assertIn('data-click="copySkillInstallCommand"', shell)
        self.assertIn("安装/更新命令", shell)
        self.assertNotIn('data-click="downloadSkillsZip"', shell)
        self.assertIn("function buildSkillInstallCommand()", navigation)
        self.assertIn("function copySkillInstallCommand()", navigation)
        # 未指定 CA 时使用系统信任链；显式 CA 保留原值，下载失败向外返回。
        transport = '(set -o pipefail; curl ${GMS_INSTALL_CA_CERT:+--cacert "$GMS_INSTALL_CA_CERT"} -fsSL '
        self.assertIn(transport, navigation)
        self.assertIn(
            '"${window.location.origin}/api/agent/install.sh" | bash -s -- --paircode-prompt)',
            navigation,
        )
        self.assertIn(transport + '"{{ request.url.scheme }}://', shell)
        self.assertIn('bash -s -- --paircode-prompt', shell)
        self.assertIn('安装器随后固定 CA 并严格校验下载', shell)
        self.assertIn("path === '/api/agent/install.sh'", navigation)

    def test_architecture_page_matches_controller_worker_control_plane(self):
        architecture = read_text("web/templates/architecture.html")
        scene_data = read_text("web/static/js/pages/architecture-scene-data.js")
        renderer = read_text("web/static/js/pages/architecture-scenes.js")

        for label in (
            "Controller",
            "Linux Worker A",
            "Linux Worker B",
            "Heartbeat / Poll",
            "Windows Source",
            "Linux Source",
            "USB/IP",
            "ADB",
        ):
            self.assertIn(label, scene_data)
        self.assertIn("architecture-scene-data.js", architecture)
        self.assertIn("architecture-scenes.js", architecture)
        self.assertIn("arch-scene-wires", renderer)
        self.assertNotIn("<details", architecture)
        self.assertNotIn("http://&lt;test_host&gt;:5001", architecture)

    def test_suite_share_links_keep_slashes_readable(self):
        navigation = read_all_frontend_js()
        share_start = navigation.index("function buildSuiteBrowserLink(")
        share_end = navigation.index("async function initTestSuiteBrowserPage", share_start)
        share_source = navigation[share_start:share_end]

        self.assertIn("buildReadablePathQuery(params)", share_source)
        self.assertIn("#test-suites?${readableQuery}", share_source)
        self.assertIn("params.set('worker_id', workerId)", share_source)
        self.assertNotIn("workerId && !isLocalWorkspaceWorker(workerId)", share_source)
        self.assertIn("params.get('host') || workspaceLocalWorkerId()", navigation)

    def test_suite_download_and_inline_urls_keep_path_slashes_readable(self):
        navigation = read_all_frontend_js()

        self.assertIn(
            "return params.toString().replace(/%2F/gi, '/')",
            navigation,
        )
        self.assertIn(
            "'noopener,noreferrer'",
            navigation,
        )
        self.assertIn("preview.opener = null", navigation)
        self.assertIn(
            "window.GmsResources.download(`${endpoint}?${buildReadablePathQuery(params)}`",
            navigation,
        )
        self.assertIn(
            "/api/test/suites/download-dir?${buildReadablePathQuery(params)}",
            navigation,
        )

    def test_public_shell_never_embeds_configured_vnc_password(self):
        main_text = read_shell_bundle()

        self.assertNotIn("config.vnc_password", main_text)
        self.assertNotIn("DEFAULT_VNC_PASSWORD", main_text)
        self.assertNotIn("new-host-vnc-password", main_text)
        self.assertIn("/api/desktop/novnc/access", main_text)

    def test_desktop_async_mount_cannot_replace_another_worker(self):
        main_text = read_shell_bundle()

        self.assertIn("function hostWorkspaceMountIsCurrent", main_text)
        self.assertIn("generation === hostWorkspace.renderGeneration", main_text)
        self.assertIn(
            "hostWorkspace.panes[index]?.hostId === expectedHostId",
            main_text,
        )
        self.assertIn(
            "mountHostWorkspaceDesktop(index, host, body, generation, pane.hostId, paneGeneration, recovery)",
            main_text,
        )
        self.assertIn(
            "paneGeneration !== (hostWorkspace.paneGenerations.get(index) || 0)",
            main_text,
        )

    def test_terminal_pane_refresh_does_not_render_all_panes(self):
        main_text = read_shell_bundle()
        refresh = re.search(
            r"async function refreshTerminalWorkspacePane\(i, recovery=null\)\{(?P<body>.*?)\n        \}",
            main_text,
            re.DOTALL,
        )

        self.assertIsNotNone(refresh)
        body = refresh.group("body")
        self.assertIn("disposeTerminalWorkspaceInstance(i, Boolean(recovery?.signal))", body)
        self.assertIn("mountTerminalWorkspacePane(i,pane", body)
        self.assertNotIn("renderTerminalWorkspace()", body)

    def test_terminal_workspace_deduplicates_pending_pane_mounts(self):
        main_text = read_shell_bundle()

        self.assertIn("mountingPanes:new Map()", main_text)
        self.assertIn("!terminalWorkspace.mountingPanes.has(index)", main_text)
        self.assertIn("terminalWorkspace.mountingPanes.set(index,mountToken)", main_text)
        self.assertIn("terminalWorkspace.mountingPanes.get(index) === mountToken", main_text)
        self.assertIn("terminalWorkspace.mountingPanes.clear()", main_text)

    def test_notification_toggle_waits_for_notification_script(self):
        shell = read_shell_bundle()
        notifications = read_text("web/static/js/notifications.js")

        self.assertRegex(shell, r'/static/js/notifications\.js"[^>]*\bdefer\b')
        self.assertNotIn('onclick="toggleNotificationPanel()"', shell)
        self.assertIn('id="notification-toggle" class="notification-toggle" title="消息通知" disabled', shell)
        self.assertIn(
            "notificationToggle.addEventListener('click', toggleNotificationPanel)",
            notifications,
        )
        self.assertIn("notificationToggle.disabled = false", notifications)

    def test_device_shell_uses_visible_adb_workspace_without_timer_injection(self):
        main_text = read_shell_bundle()

        self.assertIn("mode: 'adb'", main_text)
        self.assertIn("serialNo: rawSerial", main_text)
        self.assertIn("workerId", main_text)
        self.assertIn("mode:terminalMode", main_text)
        self.assertIn("serial_no:serialNo", main_text)
        self.assertIn("shellReady:false", main_text)
        self.assertIn("if(instance.mode==='adb')", main_text)
        self.assertIn("const adbCommand=", main_text)
        self.assertNotIn("setTimeout(sendShell", main_text)
        self.assertNotIn("input: `adb -s ${rawSerial} shell", main_text)

    def test_host_workspaces_wait_for_directory_and_recover_expired_elevation(self):
        main_text = read_shell_bundle()

        self.assertIn("await mergeClusterDesktopHosts()", main_text)
        self.assertIn("const hostsReady = initDesktopHosts()", main_text)
        self.assertIn("canUseLocalBootstrap", main_text)
        self.assertIn("m.elevation_required", main_text)
        self.assertIn("m.credential_required", main_text)
        self.assertIn("showDevicePasswordModal(m.device_host,'terminal',", main_text)
        self.assertIn("recoverTerminalElevation(instance", main_text)
        self.assertIn("refreshHostWorkspacePane(index, recovery)", main_text)
        self.assertIn("refreshTerminalWorkspacePane(index)", main_text)
        self.assertIn("ensureTerminalElevation(false, '打开主机桌面', '主机桌面')", main_text)
        self.assertIn("ensureTerminalElevation(true, '打开主机桌面', '主机桌面')", main_text)
        self.assertIn("frame.allow = 'clipboard-read; clipboard-write'", main_text)

    def test_suite_host_selector_and_assistant_url_start_in_stable_layout(self):
        main_text = read_shell_bundle()
        navigation_text = read_all_frontend_js()

        self.assertRegex(
            main_text,
            r'<label (?=[^>]*data-multi-host-control)[^>]*>主机\s*'
            r'<select id="suite-worker-select"[^>]+disabled[^>]*>\s*<option value="">正在加载主机',
        )
        self.assertIn("_suiteWorkerSelectorPromise", navigation_text)
        self.assertRegex(main_text, r'<input type="url" id="gms-assistant-url"[^>]*autocomplete="off"')

    def test_suite_report_copy_modal_uses_worker_and_suite_choices(self):
        main_text = read_shell_bundle()
        common_text = read_common_css()
        navigation_text = read_all_frontend_js()

        self.assertIn('id="btn-copy-test-report"', main_text)
        self.assertIn('id="report-copy-modal"', main_text)
        self.assertRegex(
            main_text,
            r'<div class="modal-content modal-xl [^"]*tech-dialog--report-copy modal-pin modal-pin-standard"',
        )
        self.assertIn('id="report-copy-source-worker"', main_text)
        self.assertIn('id="report-copy-source-report"', main_text)
        self.assertIn('id="report-copy-target-worker"', main_text)
        self.assertIn('id="report-copy-target-suite"', main_text)
        self.assertNotIn("#report-copy-modal .report-copy-modal-content", common_text)
        self.assertIn("function reportCopySuiteLabel(suite)", navigation_text)
        self.assertIn(
            ".sort((left, right) => left.name.localeCompare(right.name))",
            navigation_text,
        )
        self.assertIn("/api/cluster/suites/report-copies", navigation_text)
        self.assertIn("source_worker_id: sourceWorkerId", navigation_text)
        self.assertIn("target_worker_id: targetWorkerId", navigation_text)

    def test_manual_suite_refresh_forces_reload_and_has_busy_feedback(self):
        main_text = read_shell_bundle()
        navigation_text = read_all_frontend_js()

        self.assertRegex(main_text, r'<button(?=[^>]*\bid="refresh-suites-btn")(?=[^>]*\bclass="btn-xxs ui-refresh-action ui-control ui-control--dense")(?=[^>]*\bdata-busy-size="plain")[^>]*>')
        self.assertIn('data-click="refreshTestSuites"', main_text)
        self.assertIn("await loadTestSuites(true)", navigation_text)
        self.assertIn("setActionButtonBusy(button, true, '刷新中')", navigation_text)
        self.assertIn("setActionButtonBusy(button, false)", navigation_text)
        self.assertIn(
            "if (!forceRefresh && _loadSuitesInFlight && _loadSuitesInFlight.workerId === requestedWorker)",
            navigation_text,
        )
        self.assertIn("_loadSuitesInFlight?.controller.abort()", navigation_text)

    def test_report_compare_modal_and_entries_are_wired(self):
        main_text = read_shell_bundle()
        navigation_text = read_all_frontend_js()

        self.assertIn('id="report-compare-modal"', main_text)
        self.assertIn('id="test-results-compare-btn"', main_text)
        self.assertIn('data-click="compareSelectedTestResults"', main_text)
        self.assertIn('id="report-compare-base"', main_text)
        self.assertIn('id="report-compare-target"', main_text)
        self.assertIn('id="report-compare-list"', main_text)
        self.assertIn('report-compare-pane-headers', main_text)
        self.assertIn('data-click="navigateReportCompareDiff"', main_text)
        self.assertIn("function parseFailuresSuiteHtml(htmlText)", navigation_text)
        self.assertIn("function diffFailureMaps(baseMap, targetMap, baseName, targetName)", navigation_text)
        self.assertIn("test_result_failures_suite.html", navigation_text)

    def test_single_mode_hides_multi_host_controls_and_sidebar_has_descriptions(self):
        main_text = read_shell_bundle()
        navigation_text = read_all_frontend_js()

        self.assertIn("SIDEBAR_PAGE_DESCRIPTIONS", main_text)
        self.assertIn("sidebar-description", main_text)
        self.assertIn("white-space: nowrap", main_text)
        self.assertIn("选择 CTS/GTS/VTS/STS 等套件", main_text)
        self.assertIn('class="sidebar-text">${text}</span>', main_text)
        self.assertIn("data-multi-host-control", main_text)
        self.assertIn("workspace-scope-single", main_text)
        self.assertIn("body.workspace-scope-pending [data-multi-host-control]", main_text)
        self.assertIn(
            "includeCluster\n                        ? window.GmsApi.requestRaw('/api/cluster/status'",
            main_text,
        )
        self.assertIn(
            "await mgmtLoadGroups(signal);\n                window.GmsApi.requireActiveRequest(signal);",
            main_text,
        )
        self.assertIn("workspace-scope-pending", main_text)
        self.assertIn("host-workspace-ready", main_text)
        self.assertIn("terminal-workspace-status-single", main_text)
        self.assertIn("applyHostWorkspaceScopeMode", main_text)
        self.assertIn("body.workspace-scope-single .reports-host-filter", main_text)
        self.assertIn("body.classList.add(enabled ? 'workspace-scope-cluster' : 'workspace-scope-single')", navigation_text)

    def test_terminal_page_switch_avoids_hidden_or_duplicate_resize(self):
        page_switching = read_text("web/static/js/shell/shell-page-switching.js")
        main_text = read_shell_bundle() + read_text("web/static/js/shell/shell-terminal.js")

        self.assertIn("!page.classList.contains('active')", main_text)
        self.assertIn("cols === instance.lastResizeCols", main_text)
        self.assertIn("rows === instance.lastResizeRows", main_text)
        self.assertIn("applyTerminalHost(previous, false, false)", main_text)
        self.assertNotIn("else if (!terminalInitialized)", page_switching)
        self.assertNotIn("pendingCommand && terminalInitialized", page_switching)

    def test_terminal_defaults_come_from_runtime_config_not_jinja(self):
        terminal = read_text("web/static/js/shell/shell-terminal.js")
        shell_config = read_text("web/static/js/shell/shell-config.js")
        host_management = read_text("web/static/js/shell/shell-host-management.js")
        head = read_text("web/shell/components/head.html")

        # 外置静态脚本不经 Jinja：默认 SSH 端点只能来自
        # gms-runtime-config 数据标签（root 路由注入的单一真值）。
        self.assertNotIn("{{ config.ubuntu_host }}", terminal)
        self.assertNotIn("{{ config.ubuntu_user }}", terminal)
        self.assertIn("__GMS_BOOTSTRAP__.ubuntu_host", terminal)
        self.assertIn('__GMS_BOOTSTRAP__.ubuntu_user', terminal)
        self.assertIn("ubuntu_host: config.ubuntu_host || ''", shell_config)
        self.assertIn("ubuntu_user: config.ubuntu_user || ''", shell_config)
        self.assertIn("bootstrap.ubuntu_user, bootstrap.ubuntu_host", host_management)
        self.assertIn('"ubuntu_host": {{ (ubuntu_host | default(\'\')) | tojson }}', head)
        # 终端页隐藏块中的死控件（主机下拉/状态条/连接标签）已随
        # workspace pane 迁移一并移除，模板不再残留这些 id。
        terminal_page = read_text("web/shell/pages/terminal.html")
        for stale_id in ("terminal-host-select", "terminal-status", "terminal-connection-label"):
            self.assertNotIn(stale_id, terminal_page)

    def test_terminal_input_gate_uses_backend_ready_signal(self):
        terminal = read_text("web/static/js/shell/shell-terminal.js")

        # WebSocket 传输层打开 ≠ 后端会话就绪：onopen 只能进入"连接中"，
        # terminal_ready 由服务端 terminal_connected 消息唯一置位。
        self.assertIn("let terminalReady = false;", terminal)
        self.assertIn("let terminalSessionGeneration = 0;", terminal)
        self.assertIn("updateTerminalTransportStatus();", terminal)
        connected_index = terminal.index("msg.type === 'terminal_connected'")
        self.assertIn(
            "terminalReady = true;",
            terminal[connected_index:connected_index + 400],
        )
        # 输入门控必须检查 terminalReady，而不是 isTerminalConnected/OPEN。
        self.assertIn(
            "if (!terminalReady || !terminalSocket || terminalSocket.readyState !== WebSocket.OPEN) {",
            terminal,
        )
        self.assertNotIn("if (isTerminalConnected && terminalSocket", terminal)

        # silentMode.buffer 必须跟会话代际绑定：复位入口统一清空，
        # 旧会话残留不得污染下一次提示符检测。
        self.assertIn("function resetTerminalSessionState()", terminal)
        self.assertEqual(terminal.count("silentMode.buffer = [];"), 2)
        self.assertIn(
            "silentMode.active && silentMode.generation === terminalSessionGeneration",
            terminal,
        )

    def test_device_management_inventory_is_scoped_by_single_cluster_mode(self):
        main_text = read_shell_bundle()
        navigation_text = read_all_frontend_js()

        self.assertIn("requestedDevicesManagementScope", main_text)
        self.assertIn("const includeCluster = requestedScope === 'cluster'", main_text)
        self.assertIn("data-cluster-mode-only", main_text)
        self.assertIn("managementGroupsForView", main_text)
        self.assertIn("currentPage === 'devices'", navigation_text)
        self.assertIn("loadDevicesManagement().catch", navigation_text)

    def test_device_management_renders_fastboot_and_plural_usbip_ids(self):
        main_text = read_shell_bundle()
        controls = read_text("web/static/js/shell/system-settings.js")

        self.assertIn("device.protocol === 'fastboot'", main_text)
        self.assertIn("states.includes('fastboot')", main_text)
        self.assertIn("config.usbip_vid_pids", controls)
        # 部署拓扑为只读展示：VID:PID 列表以逗号连接渲染，Web 端不提交
        # 去重（saveConfig 只保留 local_server）。
        self.assertIn("config.usbip_vid_pids.join(', ')", controls)
        self.assertRegex(main_text, r'test-control\.js')

    def test_unselectable_devices_stay_selected_but_render_unchecked(self):
        navigation = read_text("web/static/js/navigation.js")
        workspace_devices = read_text("web/static/js/shell/workspace-devices.js")
        browser = read_text("web/static/js/pages/test-suite-browser-devices.js")

        # loadDevices：只从选中集合删除已消失的设备，回填仅按存在性判断；
        # 不可选（占用/状态异常）设备保留勾选状态，恢复可选后自动回选。
        self.assertIn("if (!currentIds.has(id)) {", workspace_devices)
        self.assertIn("if (currentIds.has(id)) state.selectedDevices.add(id);", workspace_devices)
        # device_lock_update：被占用不取消勾选，仅由渲染层隐藏勾选。
        self.assertNotIn("state.selectedDevices.delete(deviceId);", navigation)
        self.assertNotIn("syncWorkspaceDeviceSelection", navigation)
        # 渲染兜底：不可选设备的复选框不显示勾选。
        self.assertIn(
            "const isSelected = selectable && state.selectedDevices.has(deviceId);",
            browser,
        )

    def test_automation_api_handles_non_json_errors_without_unhandled_promises(self):
        automation_text = read_text("features/automation/ui/page.js")

        self.assertIn("window.GmsApi.requestJson(path", automation_text)
        transport = read_text("web/static/js/browser-session.js")
        self.assertIn("if (!(error instanceof SyntaxError)) throw error;", transport)
        self.assertIn("throw responseError(response, null", transport)
        self.assertIn("loadRuns().catch(err => toast(err.message))", automation_text)
        self.assertIn("loadBuildJobs().catch(err => toast(err.message))", automation_text)

    def test_automation_task_list_first_paint_shares_loading_orbit(self):
        html = read_text("features/automation/ui/page.html")
        automation_text = read_text("features/automation/ui/page.js")

        # 首屏任务列表由独立的 [data-list-loading] 容器挂载共享阶段动画，
        # 空态文本 span 初始隐藏，避免与 Shell 骨架重复且保持语义独立。
        self.assertIn(
            '<div id="task-list-empty" class="ui-empty-state">'
            '<div data-list-loading data-loading-orbit="正在加载自动化任务…" data-loading-orbit-stage></div>'
            '<span id="task-list-empty-message" hidden></span>',
            html,
        )
        self.assertIn("showAtsListLoading('task');", automation_text)
        self.assertIn("showAtsListLoading('plan');", automation_text)
        self.assertIn("setLoadingOrbit(host, kind === 'task' ? '正在加载自动化任务…' : '正在加载定时计划…', true)", automation_text)
        self.assertNotIn("['dashboard-stats', '正在加载任务统计...']", automation_text)
        self.assertIn("setLoadingOrbit(qs('ops-events'), '正在加载运维事件...', true);", automation_text)
        # 仅未取消的首次加载失败覆盖空态失败文案；取消请求保留状态供后续重试。
        self.assertIn("if (!signal.aborted && first) {", automation_text)
        self.assertIn("label.textContent = '加载失败，请刷新重试';", automation_text)
        self.assertNotIn("clearTaskListLoading", automation_text)

    def test_local_software_reconfigure_elevates_via_unified_api(self):
        cluster_text = read_page_scripts("features/cluster/ui/page.html")
        function_text = cluster_text.split(
            "async function reconfigureLocalSoftware(button)",
            1,
        )[1].split("async function redeployWorker", 1)[0]
        self.assertIn(
            "api('/api/cluster/workers/local/software/reconfigure'",
            function_text,
        )
        self.assertIn("elevation:'重新配置 Controller / Local Worker Software'", function_text)
        self.assertNotIn("window.parent", function_text)
        self.assertIn("if (!state.authRequired)", read_all_frontend_js())

    def test_user_actions_reuse_shared_geometry_and_safe_event_binding(self):
        main_text = read_shell_bundle()
        navigation_text = read_all_frontend_js()
        css_text = read_common_css()

        self.assertIn('class="ui-table-actions"', main_text)
        self.assertNotIn("ui-table-actions--end", main_text)
        self.assertNotIn("user-action-placeholder", main_text)
        self.assertIn('class="btn-xxs btn-danger user-remove-button"', navigation_text)
        self.assertIn('data-remove-user=', navigation_text)
        self.assertIn('renderUserRemoveCell(user, normalizedStatus)', main_text)
        self.assertIn('disabled aria-disabled="true"', navigation_text)
        self.assertNotIn('onclick="removeUser(', main_text)
        self.assertNotIn(".user-actions-grid", css_text)
        self.assertNotIn(".user-remove-button {", css_text)

    def test_config_override_device_mutations_prompt_before_request(self):
        main_text = read_shell_bundle()

        self.assertIn("elevationLabel: '应用设备 RRO 配置覆盖'", main_text)
        self.assertIn("elevationLabel: '撤销设备 RRO 配置覆盖'", main_text)
        self.assertNotIn("allowAnonymousDev: true", main_text)
        self.assertIn("return await apiCall(path + sep + qs", main_text)
        self.assertIn("`已配置 ${entryCount} 项；Overlay ${", main_text)
        self.assertNotIn("`已应用 ${entryCount", main_text)

    def test_modal_pages_support_escape_close(self):
        # 2026-09 shell-main 领域拆分：Escape 关闭本体在 modal.js(ModalManager)，
        # shell 侧持有 ModalManager open/close 调用的模块按拆分后归属列出。
        for label, paths in [
            (
                "main",
                [
                    "web/shell/shell.html",
                    "web/static/js/shell/shell-device-groups.js",
                    "web/static/js/shell/shell-device-uiaction.js",
                    "web/static/js/shell/shell-device-config-viewer.js",
                    "web/static/js/shell/shell-device-override.js",
                    "web/static/js/shell/shell-page-switching.js",
                    "web/static/js/shell/shell-knowledge-external.js",
                    "web/static/js/shell/shell-knowledge-upload.js",
                    "web/static/js/shell/shell-personal-knowledge.js",
                ],
            ),
            (
                "redmine",
                [
                    "features/redmine/ui/page.html",
                    "features/redmine/ui/page.js",
                ],
            ),
            (
                "gerrit",
                [
                    "features/gerrit/ui/page.html",
                    "features/gerrit/ui/page.js",
                ],
            ),
        ]:
            with self.subTest(page=label):
                text = "\n".join(read_text(path) for path in paths)
                self.assertIn('class="modal', text)
                self.assertTrue("Escape" in text or "ModalManager" in text)

    def test_user_facing_result_prompts_avoid_blocking_alerts(self):
        main_text = read_shell_bundle()
        self.assertNotIn("alert(", main_text)
        self.assertIn("gms-dashboard-notification", main_text)
        self.assertIn("redmine-agent-notification", main_text)
        self.assertIn("gms-update-monitor-notification", main_text)

        # Gerrit/更新中心的 notifyUser 随 CSP 前置迁移外置到 page.js。
        for path in [
            "features/redmine/ui/page.js",
            "features/gerrit/ui/page.js",
            "features/gms/ui/page.js",
        ]:
            with self.subTest(path=path):
                text = read_text(path)
                self.assertIn("function notifyUser", text)
                shared = read_text("web/static/js/toast.js")
                if path == "features/redmine/ui/page.js":
                    text += read_text("features/redmine/ui/core.js")
                    self.assertIn("createWorkspaceNotifier", text)
                    self.assertIn("redmine-agent-notification", text)
                elif path == "features/gerrit/ui/page.js":
                    self.assertIn("createWorkspaceNotifier", text)
                    self.assertIn("gms-dashboard-notification", text)
                else:
                    self.assertIn("createWorkspaceNotifier", text)
                    self.assertIn("gms-update-monitor-notification", text)
                self.assertIn("showDashboardToast", shared)
                self.assertIn("publishWorkspaceNotification", shared)
                self.assertIn("window.parent.postMessage", shared)
                self.assertIn("location.origin", shared)
                self.assertNotIn("}, '*')", shared)
                self.assertNotIn("}, '*')", text)
                self.assertNotIn("alert(", text)

        bridge = read_text("web/static/js/shell/shell-main.js")
        self.assertIn("e.origin !== window.location.origin", bridge)
        self.assertIn("frame.contentWindow === e.source", bridge)
        self.assertNotIn("_sendParentNotification", read_text("features/redmine/ui/page.js"))

    def test_modal_ids_and_function_declarations_are_not_duplicated(self):
        checked_paths = [
            "web/shell/shell.html",
            *[
                str(path)
                for path in sorted(Path("web/static/js/shell").glob("*.js"))
            ],
            "features/redmine/ui/page.html",
            "features/redmine/ui/page.js",
            "features/gerrit/ui/page.html",
            "features/gerrit/ui/page.js",
            "features/gms/ui/page.html",
            "features/gms/ui/page.js",
            "features/automation/ui/page.html",
            "features/automation/ui/page.js",
            *[str(path) for path in Path("web/static/js").glob("*.js")],
            *[str(path) for path in Path("web/static/js/pages").glob("*.js")],
        ]
        for path in checked_paths:
            with self.subTest(path=path):
                text = read_text(path)
                modal_ids = re.findall(r'<[^>]+id=["\']([^"\']+)["\'][^>]+class=["\'][^"\']*\bmodal\b', text)
                duplicate_modal_ids = sorted({item for item in modal_ids if modal_ids.count(item) > 1})
                self.assertEqual(duplicate_modal_ids, [])

                function_names = FUNCTION_RE.findall(text)
                duplicate_functions = sorted({item for item in function_names if function_names.count(item) > 1})
                self.assertEqual(duplicate_functions, [])

    def test_websites_category_dnd_binding_is_idempotent(self):
        """网站页双渲染后类别拖放不得重复触发（前端审查回归钉）。

        renderToolsGrid 有双渲染路径（服务器同步 + 本地回退各渲染
        一次，server-sync.js 两处 setTimeout(initDragAndDrop)），两次
        绑定可能命中同一批新 DOM；没有 dndBound 守卫时同一
        .category-section 绑两份 drop，moveCategory 连续执行两次，
        分类被移到错误位置。
        手工验证：常用网址页触发一次会改数据的操作（如保存分类，
        会走 render→bind 两条路径）后，把任一分类拖到相邻位置，
        分类应只移动一格、不跳位。
        """
        dnd = read_text("web/static/js/shell/dnd-sort.js")
        self.assertIn("function initDragAndDrop()", dnd)
        self.assertIn("if (section.dataset.dndBound === 'true') return;", dnd)
        self.assertIn("section.dataset.dndBound = 'true';", dnd)
        server_sync = read_text("web/static/js/shell/server-sync.js")
        self.assertEqual(
            server_sync.count("window.GmsResources.timeout(() => initDragAndDrop(), 100)"), 2
        )

    def test_vpn_route_check_escapes_server_derived_interpolations(self):
        """路由检查弹框的服务端派生插值必须全部转义（安全回归钉）。

        checkRouting 的 result.* 来自 Ping API 响应（含 fallback 本地
        拼装的路由命令），未转义直接进 innerHTML 即存储型 XSS；
        data-command 属性上下文同样必须经 escapeHtml（其转义 & < >
        " '，足以覆盖双引号属性）。same_network 为布尔三元、固定
        文案，不属于转义对象。
        """
        vpn = read_text("web/static/js/pages/vpn-control.js")
        for fragment in (
            "escapeHtml(result.test_host_ip",
            "escapeHtml(result.test_network",
            "escapeHtml(result.client_ip",
            "escapeHtml(result.client_network",
            "escapeHtml(result.latency",
            "escapeHtml(result.route_commands?.linux?.[2]",
            "escapeHtml(result.route_commands?.windows?.[2]",
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, vpn)
        self.assertIn('data-command="${escapeHtml(result.route_commands?.linux?.[2] || \'\')}"', vpn)
        # 棘轮：这些键不允许再出现未转义的裸插值（${result.x 形式）。
        for raw in (
            "${result.test_host_ip",
            "${result.test_network",
            "${result.client_ip",
            "${result.client_network",
            "${result.latency",
            "${result.route_commands",
        ):
            with self.subTest(raw=raw):
                self.assertNotIn(raw, vpn)

    def test_agent_polling_stops_when_leaving_agent_page(self):
        """离开 Agent 页必须停止会话轮询（前端审查回归钉）。

        agentPollTimer 每 3s 拉一次 /api/agent/sessions/...；SPA 切页
        不销毁页面，不停止就会在后台一直打接口。所有页内导航都汇
        聚到 switchPage，在离开 agent 页时调用 stopAgentPolling；
        关闭标签页时整个 JS 上下文销毁，定时器随之消亡。
        """
        agent = read_text("web/static/js/pages/conversational-agent.js")
        self.assertIn("function stopAgentPolling()", agent)
        self.assertIn('agentPollTimer = window.gmsStartPolling(fetchAgentSession', agent)
        self.assertIn('agentPollTimer?.stop();', agent)
        self.assertIn('agentPollFlight?.controller.abort();', agent)
        switching = read_text("web/static/js/shell/shell-page-switching.js")
        self.assertIn(
            "if (pageName !== 'agent' && typeof stopAgentPolling === 'function') stopAgentPolling();",
            switching,
        )

    def test_api_call_has_no_client_identity_dead_layer(self):
        """api.js 不得再有 client identity 死层（前端审查回归钉）。

        getClientIdentityHeaders 恒返回 {}、applyClientIdentityHeadersToXhr
        只是空遍历：既不携带身份（身份经 Cookie/会话），又让每次调用
        看起来"设置了"请求头，属于纯误导性死代码，已在全前端移除。
        """
        for path in ["web/static/js/api.js", "web/static/js/navigation.js", *[
            str(p) for p in Path("web/static/js").glob("*.js")
        ], *[
            str(p) for p in Path("web/static/js/shell").glob("*.js")
        ], *[
            str(p) for p in Path("web/static/js/pages").glob("*.js")
        ]]:
            with self.subTest(path=path):
                text = read_text(path)
                self.assertNotIn("getClientIdentityHeaders", text)
                self.assertNotIn("applyClientIdentityHeadersToXhr", text)
        api = read_text("web/static/js/api.js")
        self.assertIn("headers: {}", api)


class WorkspaceIdentityRegressions(unittest.TestCase):
    """第二轮代码评审遗留回归：serial 含 ":" 不得被误判为 Worker 前缀；
    Reports/Suite 页不得改写全局 Test Worker。"""

    def test_workspace_keeps_local_colon_serial(self):
        # workspace-context single 模式过滤只剥离已知 localWorkerId 前缀；
        # localhost:port / ip:5555 这类 serial 不再按"包含冒号"误删。
        text = read_text("web/static/js/workspace-context.js")
        self.assertNotIn(
            "!value.includes(':') ||",
            text,
            "normalize 不得按'是否含冒号'丢弃设备（ADB TCP/Proxy serial 含冒号）",
        )
        self.assertIn("knownWorkerIds", text)

    def test_report_worker_filter_does_not_change_test_worker(self):
        text = read_text("web/static/js/pages/test-reports.js")
        switch_body_start = text.index("async function switchReportsWorker()")
        switch_body = text[switch_body_start:text.index("}", text.index("loadTestReports", switch_body_start))]
        self.assertNotIn(
            "GmsWorkspace?.update",
            switch_body,
            "Reports 筛选不得写全局 workspace worker_id",
        )
        self.assertNotIn(
            "syncWorkspaceWorkerSelectors",
            switch_body,
            "Reports 筛选不得联动其他页面的 Worker 选择器",
        )
        # 全局联动 helper 也不得回写 reports filter
        devices_text = read_text("web/static/js/shell/workspace-devices.js")
        sync_start = devices_text.index("function syncWorkspaceWorkerSelectors")
        sync_body = devices_text[sync_start:devices_text.index("}", sync_start + 100)]
        # 检查选择器数组本身（忽略说明注释里的提及）。
        selector_ids = re.findall(r"'([a-z-]+)'", sync_body)
        self.assertNotIn(
            "reports-worker-filter",
            selector_ids,
            "全局联动 helper 不得把 Test Worker 写进 Reports 筛选器",
        )

    def test_suite_browser_worker_does_not_change_test_worker(self):
        text = read_text("web/static/js/pages/test-suite-browser.js")
        switch_start = text.index("async function switchSuiteWorker()")
        switch_body = text[switch_start:text.index("window.switchSuiteWorker", switch_start)]
        self.assertNotIn(
            "GmsWorkspace?.update",
            switch_body,
            "Suite Browser 切换 Worker 不得写全局 workspace",
        )
        self.assertNotIn(
            "state.testing = false",
            switch_body,
            "浏览 Worker 套件不得重置测试运行状态",
        )

    def test_start_test_ownership_check_uses_inventory_not_colon_split(self):
        text = read_text("web/static/js/pages/test-control.js")
        self.assertNotIn(
            "deviceId.split(':', 1)[0]",
            text,
            "startTest 归属校验必须走 state.devices inventory，不得按冒号切分",
        )

    def test_clear_logs_removes_visible_unscoped_and_pending_entries(self):
        text = read_text("web/static/js/shell/logging.js")
        self.assertIn("const queuedWorker = String(_logQueue[index].workerId || '')", text)
        self.assertIn("_logQueue.splice(index, 1)", text)
        self.assertIn("const nodeWorker = String(node.dataset.workerId || '')", text)
        self.assertIn("!scope || !nodeWorker || nodeWorker === scope", text)
        test_control = read_text("web/static/js/pages/test-control.js")
        self.assertIn("const workerId = workspaceWorkerId();", test_control)
        self.assertIn("clearWorkerLogs(workerId);", test_control)

    def test_virtual_log_viewer_splits_multiline_entries(self):
        text = read_text("web/static/js/embedded-ui/log-viewer.js")
        self.assertIn("const lines = normalizeChunk(item).split('\\n');", text)
        self.assertIn("const lines = normalizeChunk(String(item.text ?? '')).split('\\n');", text)

    def test_modal_visibility_is_owned_exclusively_by_modal_manager(self):
        """ModalManager 是 .modal 对话框可见性的唯一真源。

        状态双写（ModalManager.close 之外再写 modal.style.display /
        classList 'show'）会产生 Escape 后仍残留的 .modal.show（E2E 已复现）。

        静态扫描规则：
        - 任何 modal 语境目标（变量/选择器含 "modal"）上的
          .style.display = 与 .classList.add/remove('show') 都违规；
        - 非 modal 元素（进度条/侧栏项/下载链接等）的 display 操作不算；
        - 'show' 类的 add/remove 仅在上下文含 toast/dismiss/drawer/
          tooltip 等非对话框覆盖层时豁免（toast 不是 ModalManager 管辖）；
        - web/static/js/modal.js 是实现本体，豁免。
        """
        allowed_files = {
            "web/static/js/modal.js",
            # iframe 内独立应用（redmine/gerrit）的 modal 可见性实现本体：
            # 共享控制器 embedded-ui/modal-controller.js（各页面经全局
            # showModal/hideModal 别名委托，不加载 Shell 的 modal.js）。
            "web/static/js/embedded-ui/modal-controller.js",
        }
        # shell.html 中合法的 display 写入目标（非对话框元素）。
        allowed_display_targets: set[str] = set()
        non_modal_overlay_words = ("toast", "dismiss", "drawer", "tooltip", "skeleton")
        modal_target_re = re.compile(r"modal", re.IGNORECASE)
        # 只匹配"写入"；(?!=) 排除 `=== ` 比较（读取 display 做判断是合法的）。
        display_re = re.compile(
            r"([\w$\)'\]]+)\.style\.display\s*=(?!=)"
        )
        show_re = re.compile(r"\.classList\.(?:add|remove|toggle)\(\s*['\"]show['\"]")
        candidates = ["web/shell/shell.html"]
        for directory in ("web/static/js", "features"):
            candidates.extend(str(p) for p in Path(directory).rglob("*.js"))
        candidates.extend(str(p) for p in Path("features").rglob("*.html"))
        violations: list[str] = []
        for path in sorted(set(candidates)):
            if path in allowed_files:
                continue
            text = read_text(path)
            for pattern in (display_re, show_re):
                for match in pattern.finditer(text):
                    line = text[: match.start()].count("\n") + 1
                    context = text[max(0, match.start() - 160): match.end() + 40]
                    context_lower = context.lower()
                    if pattern is display_re:
                        target = match.group(1)
                        last_segment = re.split(r"[\W]", target)[-1]
                        if last_segment in allowed_display_targets:
                            continue
                        # 只针对 modal 语境目标（按目标名判断；上下文里
                        # 出现其他 modal 字样不代表本写入针对对话框）。
                        if not modal_target_re.search(target):
                            continue
                    else:
                        # toast/dismiss 等非对话框覆盖层豁免
                        if any(word in context_lower for word in non_modal_overlay_words):
                            continue
                        # 目标与上下文都不涉及 modal 时不动（gerrit/redmine
                        # iframe 内页有自己的栈实现，通过专属类名管理）
                        if not modal_target_re.search(context):
                            continue
                    violations.append(f"{path}:{line}: {match.group(0).strip()}")
        self.assertEqual(
            violations,
            [],
            "modal 可见性只能由 ModalManager.open/close 控制（web/static/js/modal.js）：\n"
            + "\n".join(violations),
        )

    def test_elevation_gateway_is_unified_across_shell_and_feature_uis(self):
        # 1. Business JS in both web/static/js and features/ must never call
        #    requestElevatedAccess directly; HTTP flows rely on apiCall/GmsApi.requestJson
        #    403 interception, and non-HTTP flows (WebSocket/SSE/chunk upload) call
        #    window.GmsApi.requestElevation.
        direct_call_re = re.compile(
            r"\b(?:window\.(?:parent\??\.)?)?requestElevatedAccess\s*\("
        )
        allowed_direct_owners = {
            "web/static/js/pages/auth-elevation.js",
            "web/static/js/browser-session.js",
        }
        gateway_violations: list[str] = []
        for directory in ("web/static/js", "features"):
            for path in sorted(Path(directory).rglob("*.js")):
                rel = str(path)
                if rel in allowed_direct_owners or "/tests/" in rel or rel.endswith("_test.js"):
                    continue
                text = read_text(rel)
                for match in direct_call_re.finditer(text):
                    line = text[: match.start()].count("\n") + 1
                    gateway_violations.append(f"{rel}:{line}: {match.group(0)}")
                if "allowAnonymousDev" in text:
                    gateway_violations.append(f"{rel}: forbidden allowAnonymousDev flag")
        self.assertEqual(
            gateway_violations,
            [],
            "业务代码不得直接调用 requestElevatedAccess 或传 allowAnonymousDev，须统一经 GmsApi 网关：\\n"
            + "\n".join(gateway_violations),
        )

        # 1b. api.js and browser-session.js share one 403 elevation challenge kernel,
        #     and auth-elevation.js broadcasts elevation/reset across tabs.
        self.assertIn("window.GmsApi.handleElevationChallenge(", read_text("web/static/js/api.js"))
        self.assertIn("handleElevationChallenge(", read_text("web/static/js/browser-session.js"))
        self.assertIn("gms_auth_elevation_sync", read_text("web/static/js/pages/auth-elevation.js"))

        # 2. Only auth-elevation.js and state.js may mutate state.elevatedUntil or call _markElevated.
        state_mutation_re = re.compile(r"\bstate\.elevatedUntil\s*=(?!=)|\b_markElevated\s*\(")
        allowed_elevation_owners = {
            "web/static/js/pages/auth-elevation.js",
            "web/static/js/state.js",
        }
        state_violations: list[str] = []
        for directory in ("web/static/js", "features"):
            for path in sorted(Path(directory).rglob("*.js")):
                rel = str(path)
                if rel in allowed_elevation_owners or "/tests/" in rel:
                    continue
                text = read_text(rel)
                for match in state_mutation_re.finditer(text):
                    line = text[: match.start()].count("\n") + 1
                    state_violations.append(f"{rel}:{line}: {match.group(0).strip()}")
        self.assertEqual(
            state_violations,
            [],
            "提权状态仅允许由 auth-elevation.js（window.AuthElevation）维护：\n"
            + "\n".join(state_violations),
        )

        # 3. Elevate dialog ARIA contract must stay wired; sidebar elevation bar is removed.
        elevate_html = read_text("web/shell/dialogs/elevate.html")
        self.assertIn('aria-labelledby="elevate-modal-title"', elevate_html)
        self.assertIn('aria-describedby="elevate-modal-desc"', elevate_html)
        self.assertIn('form="elevate-form"', elevate_html)
        sidebar_html = read_text("web/shell/components/sidebar.html")
        self.assertNotIn('id="elevation-status-bar"', sidebar_html)
