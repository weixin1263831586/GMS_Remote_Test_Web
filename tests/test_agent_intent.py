import re
import unittest

from tests.contract.snapshot_tools import read_shell_template


EXPECTED_SIDEBAR_PAGES = {
    "test": "测试界面",
    "desktop": "主机桌面",
    "terminal": "主机终端",
    "users": "用户管理",
    "devices": "设备管理",
    "devices-console": "设备串口",
    "reports": "报告管理",
    "report-analysis": "报告分析",
    "apk-analysis": "APK分析",
    "test-suites": "测试套件",
    "api-docs": "系统接口",
    "architecture": "系统架构",
    "websites": "常用网址",
    "tools": "常用工具",
    "security-audit": "安全审计",
    "gms-assistant": "GMS助手",
    "automation": "GMS ATS",
    "cluster": "主机集群",
    "redmine-agent": "Redmine看板",
    "gerrit-dashboard": "Gerrit看板",
    "notes": "知识空间",
    "agent": "私人助理",
}


class AgentIntentTests(unittest.TestCase):
    def test_devices_console_follows_device_management_in_default_navigation(self):
        template = read_shell_template()
        pages = re.findall(r'class="sidebar-item" data-page="([^"]+)"', template)
        devices_index = pages.index("devices")
        self.assertEqual(pages[devices_index + 1], "devices-console")
        guide_entries = re.findall(r"<th>([^<]*)</th>", template)
        guide_devices_index = guide_entries.index("设备管理")
        self.assertEqual(guide_entries[guide_devices_index + 1], "设备串口")

    def test_context_reference_follows_recent_or_explicit_category(self):
        from features.assistant.context import resolve_reference, update_context

        session = {}
        update_context(session, category="device", entities={"devices": ["device-a", "device-b"]})
        update_context(session, category="report", entities={"reports": ["report-a"]})
        self.assertEqual(resolve_reference(session, "第一个")["entities"], {"reports": ["report-a"]})
        self.assertEqual(resolve_reference(session, "它的详情")["entities"], {"reports": ["report-a"]})
        self.assertEqual(resolve_reference(session, "第二台设备")["entities"], {"devices": ["device-b"]})
        self.assertFalse(resolve_reference(session, "第二个")["resolved"])
        self.assertFalse(resolve_reference(session, "那个APK任务")["resolved"])

    def test_context_apk_ordinal_passes_required_task_id(self):
        from features.assistant.context import update_context
        from features.assistant.intent import resolve

        session = {}
        update_context(session, category="device", entities={"devices": ["device-a", "device-b"]})
        update_context(session, category="apk", entities={"tasks": ["task-a", "task-b"]})
        intent = resolve("第二个", session)
        self.assertEqual(intent.stage, "context")
        self.assertEqual(intent.tool_name, "apk_status")
        self.assertEqual(intent.params, {"task_id": "task-b"})

    def test_agent_can_navigate_to_automation_page(self):
        from features.assistant.intent import resolve

        intent = resolve("打开 GMS ATS", {})

        self.assertEqual(intent.tool_name, "navigate")
        self.assertEqual(intent.params["page"], "automation")
        self.assertGreaterEqual(intent.confidence, 0.9)

    def test_agent_resolves_cluster_ats_and_wiki_queries(self):
        from features.assistant.intent import resolve

        cases = {
            "集群状态": ("cluster_status", {}),
            "ATS运行记录": ("automation_runs", {}),
            "知识空间搜索 GTS 前置条件": (
                "knowledge_search",
                {"q": "GTS 前置条件"},
            ),
            "知识空间问答：CTS 网络怎么配置": (
                "knowledge_ask",
                {"question": "CTS 网络怎么配置"},
            ),
            "知识库搜索 GTS 前置条件": (
                "knowledge_search",
                {"q": "GTS 前置条件"},
            ),
            "知识库问答：CTS 网络怎么配置": (
                "knowledge_ask",
                {"question": "CTS 网络怎么配置"},
            ),
            "问个人知识库：CTS 网络怎么配置": (
                "knowledge_ask",
                {"question": "CTS 网络怎么配置"},
            ),
            "问知识空间：CTS 网络怎么配置": (
                "knowledge_ask",
                {"question": "CTS 网络怎么配置"},
            ),
        }
        for message, (tool_name, params) in cases.items():
            with self.subTest(message=message):
                intent = resolve(message, {})
                self.assertEqual(intent.tool_name, tool_name)
                self.assertEqual(intent.params, params)

    def test_previous_nav_labels_keep_routing_after_rename(self):
        from features.assistant.intent import resolve

        for label, page in (("对话Agent", "agent"), ("对话 Agent", "agent"), ("个人知识库", "notes")):
            with self.subTest(label=label):
                intent = resolve(f"打开 {label}", {})
                self.assertEqual((intent.tool_name, intent.params["page"]), ("navigate", page))

    def test_agent_navigation_aliases_cover_all_sidebar_pages(self):
        from features.assistant.intent import _NAV_ALIASES, resolve

        template = read_shell_template()
        for page, label in EXPECTED_SIDEBAR_PAGES.items():
            with self.subTest(page=page):
                self.assertIn(f'data-page="{page}"', template)
                self.assertIn(page, set(_NAV_ALIASES.values()))

                intent = resolve(f"打开 {label}", {})
                self.assertEqual(intent.tool_name, "navigate")
                self.assertEqual(intent.params["page"], page)

    def test_page_overview_and_display_names_cover_all_sidebar_pages(self):
        from features.assistant.response import _page_display_name, generate_page_overview, page_quick_actions

        overview = generate_page_overview()
        quick_actions = page_quick_actions()
        self.assertEqual(
            {item["page"]: item["label"] for item in quick_actions},
            EXPECTED_SIDEBAR_PAGES,
        )
        for page, label in EXPECTED_SIDEBAR_PAGES.items():
            with self.subTest(page=page):
                self.assertEqual(_page_display_name(page), label)
                self.assertIn(label, overview)
