"""
Agent Tool Registry — 注册所有项目 API 为可调用的 Agent 工具。

从 features.system.API_DOCS_LIST 种子数据构建工具目录，
附加关键词索引用于意图匹配。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any


# ==================== Data Structures ====================

@dataclass
class AgentTool:
    """一个可被 Agent 调用的工具（映射到一个 API 端点）。"""
    name: str                       # snake_case 工具名，如 "devices_list"
    category: str                   # 分类: device, test, report, system, ...
    description: str                # 中文描述
    api_path: str                   # "/api/devices/list"
    method: str                     # GET / POST / DELETE / WebSocket
    params: list[dict[str, Any]]    # 参数定义
    keywords: list[str]             # 匹配关键词 (中英文)
    is_readonly: bool               # True=查询类，无副作用
    is_dangerous: bool              # True=烧写/删除等破坏性操作
    requires_confirm: bool          # True=执行前需确认
    executor_ref: str               # "features.devices.api:function_name"
    response_type: str              # list / detail / status / file / stream

    label: str = ""

    @property
    def display_name(self) -> str:
        return self.label or self.description.split("（")[0].split("(")[0].strip()


@dataclass
class ScoredTool:
    """带分数的工具匹配结果。"""
    tool: AgentTool
    score: float


# ==================== Keyword Supplements ====================
# 按接口分类补充检索关键词。

_CATEGORY_KEYWORDS: dict[str, list[str]] = {
    "sdk": ["SDK", "sdk", "源码源", "编译服务器"],
    "device": ["设备", "device", "adb", "设备列表", "设备管理", "设备信息", "连接设备",
               "手机", "安卓设备", "device list", "device info"],
    "test": ["测试", "test", "跑测试", "启动测试", "运行测试", "CTS", "VTS", "GTS", "STS", "GSI",
             "APTS", "测试套件", "测试模块", "测试用例", "test case", "test module",
             "开始测试", "停止测试", "测试状态", "测试日志", "tradefed", "retry", "重试"],
    "report": ["报告", "report", "测试报告", "报告分析", "报告下载", "报告删除",
               "分析报告", "诊断", "diagnosis", "失败分析", "failure"],
    "desktop": ["桌面", "desktop", "VNC", "vnc", "远程桌面", "noVNC", "桌面控制"],
    "terminal": ["终端", "terminal", "SSH", "ssh", "命令行", "shell", "上传文件", "file upload"],
    "users": ["用户", "user", "在线用户", "用户列表", "用户管理", "用户名", "username"],
    "config": ["配置", "config", "设置", "系统配置", "configuration"],
    "system": ["系统", "system", "健康", "health", "API", "接口", "文档", "docs", "help",
               "帮助", "技能", "skills", "websocket"],
    "ssh": ["SSH", "ssh", "SSH服务", "sshd", "ping", "连通性", "路由", "route"],
    "vpn": ["VPN", "vpn", "虚拟专用网", "VPN连接", "VPN状态"],
    "usbip": ["USB", "usbip", "USB共享", "ADB转发", "adb-forward", "端口转发"],
    "file": ["文件", "file", "上传", "upload", "源码搜索", "opengrok", "搜索代码"],
    "burn": ["烧写", "burn", "flash", "固件", "firmware", "GSI", "镜像", "刷机",
             "烧录"],
    "apk": ["APK", "apk", "反编译", "APK反编译", "反编译APK", "jadx", "源码分析", "decompile",
            "manifest", "权限", "源码查看", "android package"],
    "notification": ["通知", "notification", "消息", "提醒"],
    "audit": ["审计", "audit", "安全审计", "访问日志"],
    "assets": ["工具", "tools", "网址", "favicon", "图标"],
    "agent": ["agent", "对话", "会话", "session", "能力", "capabilities"],
    "redmine": ["Redmine", "redmine", "工单", "问题单", "统计", "待回复"],
    "gerrit": ["Gerrit", "gerrit", "代码评审", "变更", "change", "review", "提交"],
    "automation": ["ATS", "GMS ATS", "自动化流水线", "自动化任务", "automation"],
    "cluster": ["集群", "cluster", "Worker", "集群任务", "主机集群"],
    "build": ["构建", "build", "编译任务", "构建任务", "编译服务器", "lunch"],
    "knowledge": ["知识库", "Wiki", "文档", "知识问答", "knowledge", "笔记"],
    "serial": ["串口", "serial", "ttyUSB", "uart", "串口日志", "串口采集"],
    "ops": ["运维", "ops", "熔断", "kill switch", "磁盘", "磁盘清理", "告警"],
    "email": ["邮件", "email", "发邮件", "发件箱", "SMTP", "outbox"],
    "gms": ["GMS更新", "GMS更新中心", "豁免", "exemption", "Mainline", "安全公告", "SPL", "CVE"],
}

# 按 API path 模式补充额外关键词
_PATH_KEYWORDS: dict[str, list[str]] = {
    "/api/devices/bootloader": ["bootloader", "锁定", "解锁", "lock", "unlock"],
    "/api/devices/reboot": ["重启", "reboot", "重启设备"],
    "/api/devices/remount": ["remount", "挂载", "读写"],
    "/api/devices/wifi": ["wifi", "WiFi", "无线网络", "网络连接"],
    "/api/devices/shell": ["shell", "命令", "adb shell", "执行命令"],
    "/api/devices/scrcpy": ["scrcpy", "屏幕", "投屏", "screen", "镜像"],
    "/api/test/start": ["启动测试", "开始测试", "跑", "执行测试", "run test", "start test"],
    "/api/test/stop": ["停止测试", "终止测试", "stop test", "取消测试"],
    "/api/test/suites": ["测试套件", "套件", "可用套件", "suite list", "test suite"],
    "/api/test/status": ["测试状态", "运行状态", "测试进度", "test status"],
    "/api/reports/download": ["下载报告", "download report", "报告文件"],
    "/api/reports/delete": ["删除报告", "delete report", "移除报告"],
    "/api/desktop/vnc": ["VNC", "vnc", "桌面", "远程"],
    "/api/burn/firmware": ["烧写固件", "firmware burn", "刷固件"],
    "/api/burn/gsi": ["烧写GSI", "GSI burn", "刷GSI", "刷系统"],
    "/api/vpn/connect": ["连接VPN", "VPN连接", "vpn connect"],
    "/api/vpn/disconnect": ["断开VPN", "VPN断开", "vpn disconnect"],
    "/api/vpn/status": ["VPN状态", "VPN连接状态"],
    "/api/usbip/connect": ["USB共享", "USB连接", "usbip connect"],
    "/api/usbip/disconnect": ["USB断开", "usbip disconnect"],
    "/api/adb-forward": ["ADB转发", "端口转发", "adb forward"],
    "/api/opengrok/search": ["源码搜索", "代码搜索", "opengrok"],
    "/api/tailscale/status": ["tailscale", "Tailscale状态", "tailscale status", "Tailscale"],
    "/api/knowledgebase/search": ["知识库", "知识库搜索", "kb search", "knowledge base"],
    "/api/knowledgebase/stats": ["知识库统计", "kb stats"],
    "/api/security-audit/logs": ["审计日志", "访问日志", "audit logs", "安全日志"],
    "/api/notifications": ["通知", "消息", "未读通知", "notifications"],
}

# 按路径标记只读/危险/需确认
_READONLY_PATHS = {
    "GET": True, "WebSocket": True,
}
_DANGEROUS_PATHS = {
    "/api/burn/firmware", "/api/burn/gsi",
    "/api/reports/delete",
    "/api/devices/bootloader-lock", "/api/devices/bootloader-unlock",
    "/api/devices/factory-reset",
    "/api/config/update",
}
_CONFIRM_PATHS = {
    "/api/test/start", "/api/test/stop", "/api/test/clean",
    "/api/burn/firmware", "/api/burn/gsi",
    "/api/devices/reboot", "/api/devices/remount",
    "/api/devices/bootloader-lock", "/api/devices/bootloader-unlock",
    "/api/devices/factory-reset",
    "/api/devices/wifi",
    "/api/vpn/connect", "/api/vpn/disconnect",
    "/api/reports/delete", "/api/config/update",
    "/api/usbip/connect", "/api/usbip/disconnect",
    "/api/usbip/install",
}

# 响应类型推断
_RESPONSE_TYPE_MAP = {
    "/api/devices/list": "list",
    "/api/devices/management": "list",
    "/api/devices/user-locked": "list",
    "/api/devices/info": "detail",
    "/api/devices/bootloader-status": "status",
    "/api/test/suites": "list",
    "/api/test/status": "status",
    "/api/test/logs/stream": "stream",
    "/api/reports/list": "list",
    "/api/reports/download": "file",
    "/api/system/health": "status",
    "/api/users/list": "list",
    "/api/vpn/status": "status",
    "/api/usbip/status": "status",
    "/api/desktop/vnc/status": "status",
    "/api/files/list": "list",
}

_EXECUTOR_REF_OVERRIDES: dict[str, str] = {
    "/api/system/health": "features.system.health:health_check",
    "/api/config/read": "features.users:get_config",
    "/api/config/client": "features.users:get_client_config",
    "/api/config/update": "features.users:update_config",
    "/api/users/current": "features.users.users_api:get_client_info",
    "/api/users/detect": "features.users.users_api:detect_client",
    "/api/users/set-username": "features.users.users_api:set_client_username",
    "/api/users/list": "features.users:list_users",
    "/api/devices/list": "features.devices:get_connected_devices",
    "/api/devices/management": "features.devices:devices_management",
    "/api/devices/user-locked": "features.devices.operations.api:list_user_locks",
    "/api/devices/bootloader-lock": "features.devices:lock_bootloader",
    "/api/devices/bootloader-unlock": "features.devices:unlock_bootloader",
    "/api/devices/bootloader-status": "features.devices:check_bootloader_status",
    "/api/devices/info": "features.devices:get_device_info",
    "/api/devices/reboot": "features.devices:reboot_devices",
    "/api/devices/factory-reset": "features.devices.operations.api:factory_reset_devices",
    "/api/devices/remount": "features.devices.operations.api:remount_devices",
    "/api/devices/wifi": "features.devices:connect_wifi",
    "/api/devices/shell": "features.devices.operations.api:open_device_shell",
    "/api/devices/scrcpy": "features.devices:show_device_screens",
    "/api/test/start": "features.test_execution.api:start_test",
    "/api/test/stop": "features.test_execution.api:stop_test",
    "/api/test/clean": "features.test_execution.api:clean_test_logs",
    "/api/test/suites": "features.test_execution.api:list_suites",
    "/api/test/suites/result": "features.test_execution.api:list_tradefed_results",
    "/api/test/status": "features.test_execution.api:get_status",
    "/api/test/logs/save": "features.test_execution.api:save_current_log",
    "/api/reports/list": "features.reports.api:list_reports",
    "/api/reports/analyze": "features.reports.api:analyze_reports",
    "/api/reports/download": "features.reports.api:download_report",
    "/api/reports/delete": "features.reports.api:delete_report",
    "/api/desktop/vnc/status": "features.system:get_desktop_vnc_status",
    "/api/desktop/vnc/start": "features.system:start_desktop_vnc",
    "/api/desktop/vnc/stop": "features.system:stop_desktop_vnc",
    "/api/desktop/validate": "features.system:validate_desktop_host",
    "/api/ssh/sshd": "features.system:check_ssh_sshd",
    "/api/ssh/ping": "features.system:ping_route_test",
    "/api/ssh/route": "features.system:check_ssh_route",
    "/api/vpn/status": "features.system:get_vpn_status",
    "/api/vpn/connect": "features.system:connect_vpn",
    "/api/vpn/disconnect": "features.system:disconnect_vpn",
    "/api/adb-forward/start": "features.devices.integrations_api:start_adb_forward",
    "/api/adb-forward/stop": "features.devices.integrations_api:stop_adb_forward",
    "/api/adb-forward/status": "features.devices:adb_forward_status",
    "/api/usbip/status": "features.devices.integrations_api:get_usbip_status",
    "/api/usbip/connect": "features.devices.integrations_api:start_usbip",
    "/api/usbip/disconnect": "features.devices.integrations_api:stop_usbip",
    "/api/usbip/install": "features.devices.integrations_api:install_usbipd",
    "/api/files/list": "features.system:list_files",
    "/api/opengrok/search": "features.system:search_opengrok",
    "/api/burn/upload-progress": "features.firmware:get_firmware_upload_progress",
    "/api/burn/firmware": "features.firmware:burn_firmware",
    "/api/burn/gsi": "features.firmware.gsi_burn:burn_gsi",
    "/api/terminal/open": "features.system:get_ssh_terminal_info",
    "/api/terminal/push": "features.system:upload_file",
    "/api/system/skills": "features.system:download_skills_zip",
    "/api/agent/install.sh": "features.system:agent_install_sh",
    "/api/agent/ca.crt": "features.system:agent_ca_cert_endpoint",
    "/api/system/docs": "features.system:get_api_docs",
    "/api/system/help": "features.system:get_api_help",
    # --- 补充：报告 ---
    "/api/reports/analyze-url": "features.reports.api:analyze_report_from_url",
    "/api/reports/extract-redmine-attachment": "features.reports.api:extract_redmine_attachment",
    # --- 补充：知识库 ---
    "/api/knowledgebase/search": "features.reports:knowledgebase_search",
    "/api/knowledgebase/stats": "features.reports:knowledgebase_stats",
    # --- 补充：测试日志/套件 ---
    "/api/test/logs/list": "features.test_execution.api:list_test_logs",
    "/api/test/logs/get": "features.test_execution.api:get_test_logs",
    "/api/test/logs/batch": "features.test_execution.api:download_test_logs",
    "/api/test/suites/archives": "features.test_execution.api:list_test_suite_archives",
    "/api/test/suites/diagnose-target": "features.test_execution.api:diagnose_suite_target",
    # --- 补充：通知 ---
    "/api/notifications": "features.system.notifications:get_notifications",
    "/api/notifications/mark-read": "features.system.notifications:mark_notifications_read",
    "/api/notifications/clear": "features.system.notifications:clear_notifications",
    # --- 补充：安全审计 ---
    "/api/security-audit/logs": "features.system:list_security_audit_logs",
    "/api/security-audit/export": "features.system:export_security_audit_logs",
    # --- 补充：网址/工具 ---
    "/api/websites/load": "features.system:load_user_tools",
    "/api/tools/list": "features.system:list_utility_tools",
    # --- 补充：配置 ---
    "/api/config/ai": "features.kkagent.config_api:get_ai_config",
    "/api/config/opengrok": "features.users:get_opengrok_config",
    "/api/config/redmine": "features.reports.api:get_redmine_config",
    "/api/tailscale/status": "features.users:get_tailscale_status",
    "/api/cluster/workers/deploy-adb-proxy-source": (
        "features.cluster:deploy_adb_proxy_source"
    ),
    # --- 补充：APK（路径参数 task_id 作为函数参数） ---
    "/api/apk/status/{task_id}": "features.apk.api:get_apk_status",
    "/api/apk/manifest/{task_id}": "features.apk.api:get_apk_manifest",
    "/api/apk/permissions/{task_id}": "features.apk.api:get_apk_permissions",
    "/api/apk/source/{task_id}": "features.apk.api:get_apk_source",
    "/api/apk/search/{task_id}": "features.apk.api:search_apk_source_files",
    "/api/apk/definition/{task_id}": "features.apk.api:find_apk_symbol_definition",
    "/api/apk/analyze/{task_id}": "features.apk.api:analyze_apk",
    "/api/apk/tasks": "features.apk.api:list_apk_tasks",
    # --- 补充：测试套件 ---
    "/api/test/suites/files": "features.test_execution.api:list_suite_files",
    "/api/test/suites/download": "features.test_execution.api:download_suite_file",
    "/api/test/suites/extract": "features.test_execution.api:extract_test_suite_archive",
    "/api/test/suites/download-url": "features.test_execution.api:download_test_suite_from_url",
    "/api/test/suites/extract-start": "features.test_execution.api:start_test_suite_extract",
    "/api/test/suites/add-local": "features.test_execution.api:add_local_test_suite",
    "/api/test/suites/download-status/{task_id}": "features.test_execution.api:get_test_suite_download_status",
    "/api/test/suites/extract-status/{task_id}": "features.test_execution.api:get_test_suite_extract_status",
    # --- 补充：安全审计详情 ---
    "/api/security-audit/detail/{event_id}": "features.system:get_security_audit_detail",
    # --- 补充：VPN 连接 ---
    "/api/vpn/connections": "features.system:get_vpn_connections",
}

_AGENT_UNSUPPORTED_DIRECT_PATHS = {
    "/api/reports/diagnose",  # ActionExecutor uses the report service directly.
    "/",
    "/api/test/logs/stream",
    "/api/system/websocket/{client_id}",
    "/api/terminal/push",
    "/api/apk/upload",
    "/api/favicon/fetch",
    "/api/favicon/proxy",
    "/api/tools/download/{tool_id:path}",
}

# The Agent must name the durable job it stops. ``POST /api/test/stop`` still
# selects the owner's single running job when ``job_id`` is omitted (legacy
# HTTP contract), but an Agent turn carries no verifiable target: an implicit
# choice could stop a job the user never meant. Declaring ``job_id`` here makes
# every Agent path (intent, explicit action, confirmed plan, generic executor)
# ask for the target through the existing required-parameter flow.
_AGENT_REQUIRED_PARAMS: dict[str, list[dict[str, Any]]] = {
    "/api/test/stop": [
        {"name": "job_id", "type": "string", "required": True,
         "desc": "要停止的测试 Job ID（ATS 流水线任务也可用 ATS Run ID 取消，先查询测试状态确认目标）"},
    ],
}

# ==================== Tool Registry ====================

class ToolRegistry:
    """Agent 工具注册表。"""

    def __init__(self) -> None:
        self._tools: dict[str, AgentTool] = {}
        self._keyword_index: dict[str, list[str]] = {}  # keyword -> [tool_name, ...]
        self._category_index: dict[str, list[str]] = {}  # category -> [tool_name, ...]

    # ---------- Registration ----------

    def register(self, tool: AgentTool) -> None:
        self._tools[tool.name] = tool
        self._category_index.setdefault(tool.category, []).append(tool.name)
        for kw in tool.keywords:
            kw_lower = kw.lower()
            self._keyword_index.setdefault(kw_lower, []).append(tool.name)

    def register_from_api_docs(self, api_docs: list[dict[str, Any]]) -> None:
        """从 API_DOCS_LIST 批量注册工具。"""
        for entry in api_docs:
            path = entry.get("path", "")
            if not path.startswith("/api/") and path != "/":
                continue

            method = entry.get("method", "GET")
            category = entry.get("category", "other")
            description = entry.get("description", "")
            params = _AGENT_REQUIRED_PARAMS.get(path) or entry.get("params", [])

            # 生成工具名: /api/devices/list -> devices_list
            name = self._path_to_name(path)
            if not name:
                continue

            # 收集关键词：仅从 description 和精确路径匹配，避免跨工具关键词污染
            keywords = []
            # 从 description 提取中文词（最精准）
            keywords.extend(self._extract_desc_keywords(description))
            # 精确路径关键词（只匹配完整路径前缀）
            for path_prefix, extra_kws in _PATH_KEYWORDS.items():
                if path == path_prefix or path.startswith(path_prefix + "/"):
                    keywords.extend(extra_kws)
            # 补充分类关键词（仅取最短的通用词）
            cat_kws = _CATEGORY_KEYWORDS.get(category, [])
            # 对大类（test, device 等）只加分类名本身，不加所有子工具关键词
            if len(cat_kws) > 5:
                keywords.extend(cat_kws[:2])  # 只加前2个（通常是中英文分类名）
            else:
                keywords.extend(cat_kws)
            keywords = list(dict.fromkeys(keywords))

            is_readonly = _READONLY_PATHS.get(method, method == "GET")
            is_dangerous = path in _DANGEROUS_PATHS
            requires_confirm = path in _CONFIRM_PATHS
            response_type = _RESPONSE_TYPE_MAP.get(path, "detail")

            executor_ref = _EXECUTOR_REF_OVERRIDES.get(path, "")
            if (
                not executor_ref
                and path not in _AGENT_UNSUPPORTED_DIRECT_PATHS
                and category == "report"
            ):
                # executor_ref 只允许指向 features.* 公共模块
                # （tests/architecture/test_assistant_dynamic_imports.py 强制）。
                executor_ref = f"features.reports.api:{name}"

            tool = AgentTool(
                name=name,
                category=category,
                description=description,
                api_path=path,
                method=method,
                params=params,
                keywords=keywords,
                is_readonly=is_readonly,
                is_dangerous=is_dangerous,
                requires_confirm=requires_confirm,
                executor_ref=executor_ref,
                response_type=response_type,
            )
            self.register(tool)

    # ---------- Lookup ----------

    def get(self, name: str) -> AgentTool | None:
        return self._tools.get(name)

    def get_by_category(self, category: str) -> list[AgentTool]:
        names = self._category_index.get(category, [])
        return [self._tools[n] for n in names if n in self._tools]

    def get_all_categories(self) -> dict[str, list[AgentTool]]:
        return {cat: self.get_by_category(cat) for cat in sorted(self._category_index)}

    def get_all_tools(self) -> list[AgentTool]:
        return list(self._tools.values())

    def find(self, text: str, top_k: int = 5, min_score: float = 0.1) -> list[ScoredTool]:
        """关键词匹配评分，返回按分数排序的工具列表。"""
        lowered = text.lower().strip()
        scores: dict[str, float] = {}

        # 对每个关键词做匹配
        for keyword, tool_names in self._keyword_index.items():
            if keyword in lowered:
                # 长关键词权重更高
                weight = 1.0 + len(keyword) * 0.3
                # 精确短语匹配额外加分
                if keyword == lowered:
                    weight *= 2.0
                for tn in tool_names:
                    scores[tn] = scores.get(tn, 0.0) + weight

        # 排序
        ranked = sorted(scores.items(), key=lambda x: x[1], reverse=True)
        results: list[ScoredTool] = []
        for tn, score in ranked[:top_k]:
            tool = self._tools.get(tn)
            if tool and score >= min_score:
                results.append(ScoredTool(
                    tool=tool,
                    score=round(score, 2),
                ))
        return results

    # ---------- Helpers ----------

    @staticmethod
    def _path_to_name(path: str) -> str:
        """'/api/devices/list' -> 'devices_list', '/' -> 'home'"""
        if path == "/":
            return "home"
        # 去掉 /api/ 前缀，将 / 替换为 _
        stripped = path
        for prefix in ("/api/", "/"):
            if stripped.startswith(prefix):
                stripped = stripped[len(prefix):]
        name = stripped.replace("/", "_").replace("-", "_")
        # 清理
        name = re.sub(r"_+", "_", name).strip("_")
        return name if name else ""

    @staticmethod
    def _extract_desc_keywords(description: str) -> list[str]:
        """从 description 提取中文关键词（简单分词：按标点和括号分割）。"""
        # 去除括号内容
        clean = re.sub(r"[（(].*?[）)]", "", description)
        # 按常见分隔符分割
        parts = re.split(r"[，,。.、：:；;！!？?\s]+", clean)
        # 保留 2-8 字的中文片段和英文单词
        keywords = []
        for part in parts:
            part = part.strip()
            if 2 <= len(part) <= 8 and (re.search(r"[一-鿿]", part) or part.isascii()):
                keywords.append(part)
        return keywords

    def __len__(self) -> int:
        return len(self._tools)

    def __repr__(self) -> str:
        return f"ToolRegistry({len(self._tools)} tools, {len(self._category_index)} categories)"


# Knowledge 类 Agent 工具归属 assistant 侧（工具注册是 assistant 的职责）；
# ADR 0014 的 ``android_internals_search`` 只读工具在这里登记，描述明确标注
# 它是 Android 系统机制**背景知识**（非内部案例、非根因证据）。

def knowledge_agent_tools() -> list[AgentTool]:
    """knowledge 类工具定义（注册顺序即返回顺序）。"""
    def _kw(category: str, *extra: str) -> list[str]:
        kws = list(_CATEGORY_KEYWORDS.get(category, []))
        kws.extend(extra)
        return list(dict.fromkeys(kws))

    return [
        AgentTool(
            name="knowledge_search",
            category="knowledge",
            label="搜索知识空间",
            description="搜索当前登录用户私有文档及全员公共知识库，返回正文命中片段、文档ID及修订引用。技术术语、内部产品机制和简称优先查询此工具；与公开规范分开引用。",
            api_path="/api/knowledge/search",
            method="GET",
            params=[
                {"name": "q", "type": "string", "required": True, "desc": "关键词；read:<reference> 读取原文；outline:<reference> 读取目录；翻页直接使用返回的查询"},
                {"name": "space_id", "type": "string", "required": False, "desc": "知识空间 ID"},
                {"name": "limit", "type": "integer", "required": False, "desc": "返回数量"},
            ],
            keywords=_kw("knowledge", "搜索知识库", "Wiki搜索", "查文档"),
            is_readonly=True,
            is_dangerous=False,
            requires_confirm=False,
            executor_ref="features.knowledge.api:search_docs",
            response_type="list",
        ),
        AgentTool(
            name="knowledge_ask",
            category="knowledge",
            description="知识空间问答入口；模型规划中统一转换为知识证据检索，避免嵌套模型。受限 Partner 导入不进入此路径。",
            api_path="/api/knowledge/ask",
            method="POST",
            params=[
                {"name": "question", "type": "string", "required": True, "desc": "问题"},
                {"name": "space_id", "type": "string", "required": False, "desc": "知识空间 ID"},
                {"name": "include_external", "type": "boolean", "required": False, "desc": "同时检索公开及已授权外部知识"},
            ],
            keywords=_kw("knowledge", "知识库问答", "问Wiki", "基于文档回答"),
            is_readonly=True,
            is_dangerous=False,
            requires_confirm=False,
            executor_ref="features.knowledge.api:ask_knowledge",
            response_type="detail",
        ),
        AgentTool(
            name="knowledge_create",
            category="knowledge",
            description="创建知识空间 Wiki 文档",
            api_path="/api/knowledge/docs",
            method="POST",
            params=[
                {"name": "title", "type": "string", "required": False, "desc": "文档标题"},
                {"name": "content", "type": "string", "required": True, "desc": "文档内容"},
                {"name": "space_id", "type": "string", "required": False, "desc": "知识空间 ID"},
                {"name": "tags", "type": "array", "required": False, "desc": "标签"},
            ],
            keywords=_kw("knowledge", "创建知识文档", "写Wiki", "新增文档"),
            is_readonly=False,
            is_dangerous=False,
            requires_confirm=True,
            executor_ref="features.knowledge.api:create_doc",
            response_type="detail",
        ),
        AgentTool(
            name="android_internals_search",
            category="knowledge",
            label="搜索外部知识源",
            description=(
                "搜索外部知识源：Android CDD、AOSP 公开技术文档及 android-internals-wiki 系统机制。"
                "规范问题引用具体条款、适用版本和原文；机制问题引用 chapter/适用版本/last_verified。"
                "区分规范要求与背景解释，检查 sources_status 和适用条件；"
                "背景知识不得作为已证实根因。"
                "复杂 Android 规范或系统属性问题优先使用 query=analyze:完整自然语言问题，由本地 LLM 规划、补证及复核。"
                "若命中 POL- 引用但仅返回片段，使用该完整引用作为 query 单独读取原条款；"
                "条件引导句使用 context:POL-引用|0 展开同条件的下属记录；"
                "section:POL-引用|0 分页读取同章节，按 next_query 继续。"
                "保留目标 Android 版本，不能将其他版本或过期修订用于当前结论。"
            ),
            api_path="/api/knowledge/external/search",
            method="POST",
            params=[
                {"name": "query", "type": "string", "required": True, "desc": "规范或机制关键词；完整 POL- 引用可读取对应条款原文；context:POL-引用|0 展开条件；section:POL-引用|0 分页读取章节；compare:章节|条款编号比较版本"},
                {"name": "sources", "type": "array", "required": False, "desc": "限定外部知识源：web_documents（公开网页规范）、android_internals（机制 Wiki）；默认全部"},
                {"name": "limit", "type": "integer", "required": False, "desc": "返回数量（1-10）"},
                {"name": "android_api_level", "type": "integer", "required": False,
                 "desc": "目标 Android API level（A13/14/15/16/17 → 33/34/35/36/37），用于版本匹配重排"},
                {"name": "cdd_only", "type": "boolean", "required": False,
                 "desc": "仅检索当前公开 CDD 原文，支持按 POL- 引用精确读取"},
            ],
            keywords=_kw(
                "knowledge", "系统机制", "原理", "Android机制", "LMKD", "Binder",
                "ANR", "内存", "SurfaceFlinger", "Perfetto", "背景知识", "CDD", "RAM", "兼容性", "规范",
            ),
            is_readonly=True,
            is_dangerous=False,
            requires_confirm=False,
            executor_ref="features.knowledge.external_api:search_external",
            response_type="list",
        ),
    ]


def register_knowledge_agent_tools(registry: Any) -> None:
    """注册 knowledge 类 Agent 工具；同名工具不重复注册。"""
    for tool in knowledge_agent_tools():
        if not registry.get(tool.name):
            registry.register(tool)


# ==================== Global Instance ====================

def _build_registry() -> ToolRegistry:
    """构建并返回全局工具注册表。"""
    from features.assistant.project_tools import definitions
    from features.system import API_DOCS_LIST

    registry = ToolRegistry()
    registry.register_from_api_docs(API_DOCS_LIST)
    _register_extra_tools(registry)
    register_android_ui_tools(registry)
    for definition in definitions():
        registry.register(AgentTool(**definition))
    return registry


def _register_extra_tools(registry: ToolRegistry) -> None:
    """注册 API_DOCS_LIST 未覆盖但 Agent 需要的工具。"""
    # Helper: merge tool-specific keywords with category keywords
    def _kw(category: str, *extra: str) -> list[str]:
        kws = list(_CATEGORY_KEYWORDS.get(category, []))
        kws.extend(extra)
        return list(dict.fromkeys(kws))

    extras = [
        AgentTool(
            name="redmine_workload_stats",
            category="redmine",
            description="统计指定人员的 Redmine 工作量",
            api_path="/api/redmine-agent/statistics/workload/by-users",
            method="GET",
            params=[
                {"name": "names", "type": "array", "required": False, "desc": "人员姓名列表"},
                {"name": "stale_days", "type": "integer", "required": False, "desc": "未回复天数阈值"},
            ],
            keywords=["Redmine统计", "redmine统计", "Redmine信息", "redmine信息", "Redmine问题",
                      "Redmine工单", "问题单统计", "工单统计", "待回复问题", "缺失测试报告",
                      "Redmine", "redmine", "工单", "问题单"],
            is_readonly=True,
            is_dangerous=False,
            requires_confirm=False,
            executor_ref="",
            response_type="list",
        ),
        AgentTool(
            name="redmine_department_stats",
            category="redmine",
            description="统计 Redmine 部门看板超阈值未回复问题",
            api_path="/api/redmine-agent/statistics/department-overdue",
            method="GET",
            params=[
                {"name": "profile_id", "type": "string", "required": False, "desc": "部门看板 profile id"},
                {"name": "stale_days", "type": "integer", "required": False, "desc": "未回复天数阈值"},
            ],
            keywords=["部门Redmine", "部门看板", "Redmine部门统计", "系统一部", "系统二部", "超阈值未回复"],
            is_readonly=True,
            is_dangerous=False,
            requires_confirm=False,
            executor_ref="",
            response_type="list",
        ),
        AgentTool(
            name="redmine_stats_config",
            category="redmine",
            description="查看 Redmine 统计设置和看板配置",
            api_path="/api/redmine-agent/config/stats",
            method="GET",
            params=[],
            keywords=["Redmine设置", "统计设置", "stale_days", "未回复阈值", "Redmine配置"],
            is_readonly=True,
            is_dangerous=False,
            requires_confirm=False,
            executor_ref="",
            response_type="status",
        ),
        AgentTool(
            name="gerrit_dashboard_config",
            category="gerrit",
            description="查看 Gerrit 看板配置",
            api_path="/api/gerrit-dashboard/config",
            method="GET",
            params=[],
            keywords=["Gerrit配置", "Gerrit看板", "gerrit dashboard", "gerrit设置"],
            is_readonly=True,
            is_dangerous=False,
            requires_confirm=False,
            executor_ref="",
            response_type="status",
        ),
        AgentTool(
            name="gerrit_dashboard_changes",
            category="gerrit",
            description="查询 Gerrit 看板变更",
            api_path="/api/gerrit-dashboard/changes",
            method="GET",
            params=[
                {"name": "profile_id", "type": "string", "required": False, "desc": "Gerrit profile id"},
                {"name": "query", "type": "string", "required": False, "desc": "Gerrit query"},
            ],
            keywords=["Gerrit变更", "Gerrit查询", "代码评审", "open changes", "merged changes", "gerrit query"],
            is_readonly=True,
            is_dangerous=False,
            requires_confirm=False,
            executor_ref="",
            response_type="list",
        ),
        AgentTool(
            name="reports_diagnose",
            category="report",
            description="诊断报告中的失败用例",
            api_path="/api/reports/diagnose",
            method="POST",
            params=[
                {"name": "test_name", "type": "string", "required": True, "desc": "测试名"},
                {"name": "error_message", "type": "string", "required": False, "desc": "错误信息"},
                {"name": "stack_trace", "type": "string", "required": False, "desc": "堆栈"},
                {"name": "report_name", "type": "string", "required": False, "desc": "报告名"},
            ],
            keywords=["诊断", "diagnose", "失败诊断", "报错诊断", "root cause", "根因分析",
                       "错误分析", "失败原因", "failure diagnosis"],
            is_readonly=True,
            is_dangerous=False,
            requires_confirm=False,
            executor_ref="",
            response_type="detail",
        ),
        AgentTool(
            name="apk_upload",
            category="apk",
            description="上传 APK/JAR 文件进行反编译分析",
            api_path="/api/apk/upload",
            method="POST",
            params=[{"name": "file", "type": "file", "required": True, "desc": "APK 文件"}],
            keywords=_kw("apk", "上传APK", "APK上传", "analyze apk", "upload apk"),
            is_readonly=False,
            is_dangerous=False,
            requires_confirm=False,
            executor_ref="features.apk.api:upload_apk",
            response_type="detail",
        ),
        AgentTool(
            name="apk_tasks",
            category="apk",
            description="列出所有 APK 反编译任务",
            api_path="/api/apk/tasks",
            method="GET",
            params=[],
            keywords=_kw("apk", "APK任务", "APK列表", "apk tasks", "任务列表"),
            is_readonly=True,
            is_dangerous=False,
            requires_confirm=False,
            executor_ref="features.apk.api:list_apk_tasks",
            response_type="list",
        ),
        AgentTool(
            name="apk_status",
            category="apk",
            description="查询 APK 反编译任务状态",
            api_path="/api/apk/status",
            method="GET",
            params=[{"name": "task_id", "type": "string", "required": True, "desc": "任务 ID"}],
            keywords=_kw("apk", "APK状态", "apk status", "任务状态"),
            is_readonly=True,
            is_dangerous=False,
            requires_confirm=False,
            executor_ref="features.apk.api:get_apk_status",
            response_type="status",
        ),
        AgentTool(
            name="agent_capabilities",
            category="agent",
            description="查看 Agent 能力列表",
            api_path="/api/agent/capabilities",
            method="GET",
            params=[],
            keywords=["你能做什么", "能干什么", "功能", "帮助", "怎么用", "使用方法",
                       "capabilities", "全功能", "agent功能", "帮助"],
            is_readonly=True,
            is_dangerous=False,
            requires_confirm=False,
            executor_ref="",
            response_type="detail",
        ),
        AgentTool(
            name="suites_download",
            category="test",
            description="下载测试套件文件",
            api_path="/api/test/suites/download",
            method="GET",
            params=[{"name": "path", "type": "string", "required": True, "desc": "套件文件路径"}],
            keywords=["下载套件", "下载测试套件", "download suite", "套件下载"],
            is_readonly=False,
            is_dangerous=False,
            requires_confirm=True,
            executor_ref="features.test_execution.api:download_suite_file",
            response_type="file",
        ),
        AgentTool(
            name="suites_extract",
            category="test",
            description="解压测试套件",
            api_path="/api/test/suites/extract",
            method="POST",
            params=[{"name": "path", "type": "string", "required": True, "desc": "套件归档路径"}],
            keywords=["解压套件", "extract suite", "解压", "解包"],
            is_readonly=False,
            is_dangerous=False,
            requires_confirm=False,
            executor_ref="features.test_execution.api:extract_test_suite_archive",
            response_type="status",
        ),
        AgentTool(
            name="suites_apk_analyze",
            category="test",
            description="反编译套件中的 APK/JAR 文件",
            api_path="/api/test/suites/apk/analyze",
            method="POST",
            params=[],
            keywords=["套件反编译", "套件APK分析", "suite apk analyze", "源码分析"],
            is_readonly=False,
            is_dangerous=False,
            requires_confirm=False,
            executor_ref="features.test_execution.api:create_suite_apk_analysis_task",
            response_type="detail",
        ),
        AgentTool(
            name="suite_modules",
            category="test",
            description="查询最新 CTS/VTS/GTS/STS 套件 testcases 中匹配关键词的测试模块",
            api_path="/api/test/suites/modules",
            method="GET",
            params=[
                {"name": "query", "type": "string", "required": True, "desc": "模块关键词，例如 Camera"},
                {"name": "suite_types", "type": "string", "required": False, "desc": "逗号分隔套件类型，默认 cts,vts,gts,sts"},
            ],
            keywords=[
                "测试项有哪些模块", "相关测试项", "测试模块有哪些", "有哪些模块",
                "testcases", "test modules", "suite modules", "Camera测试项", "Camera模块",
                "模块列表", "查询测试模块",
            ],
            is_readonly=True,
            is_dangerous=False,
            requires_confirm=False,
            executor_ref="features.test_execution.api:search_suite_modules",
            response_type="list",
        ),
        AgentTool(
            name="test_parse_args",
            category="test",
            description="解析测试命令参数",
            api_path="/api/test/parse-args",
            method="POST",
            params=[{"name": "params", "type": "array", "required": True, "desc": "参数列表"}],
            keywords=["解析参数", "parse args", "参数解析"],
            is_readonly=True,
            is_dangerous=False,
            requires_confirm=False,
            # 解析逻辑与 HTTP 路由共用 features.test_execution.parse_service，
            # 由 ActionExecutor._parse_test_args 直接产出 ToolResult。
            executor_ref="",
            response_type="detail",
        ),
        AgentTool(
            name="architecture",
            category="system",
            description="查看系统架构图",
            api_path="/templates/architecture.html",
            method="GET",
            params=[],
            keywords=["架构", "architecture", "系统架构", "架构图"],
            is_readonly=True,
            is_dangerous=False,
            requires_confirm=False,
            executor_ref="",
            response_type="detail",
        ),
        AgentTool(
            name="tools_list",
            category="assets",
            description="管理常用网址工具",
            api_path="/api/assets/tools",
            method="GET",
            params=[],
            keywords=["常用网址", "工具", "网址", "tools", "网站", "收藏"],
            is_readonly=True,
            is_dangerous=False,
            requires_confirm=False,
            executor_ref="",
            response_type="list",
        ),
        AgentTool(
            name="automation_dashboard",
            category="automation",
            description="查看 GMS ATS 流水线总览",
            api_path="/api/automation/dashboard",
            method="GET",
            params=[],
            keywords=_kw("automation", "ATS状态", "ATS总览", "流水线状态"),
            is_readonly=True,
            is_dangerous=False,
            requires_confirm=False,
            executor_ref="features.automation:automation_dashboard",
            response_type="status",
        ),
        AgentTool(
            name="automation_runs",
            category="automation",
            description="查询 GMS ATS 运行记录",
            api_path="/api/automation/runs",
            method="GET",
            params=[
                {"name": "status", "type": "string", "required": False, "desc": "运行状态"},
                {"name": "limit", "type": "integer", "required": False, "desc": "返回数量"},
            ],
            keywords=_kw("automation", "ATS任务", "ATS运行记录", "自动化记录"),
            is_readonly=True,
            is_dangerous=False,
            requires_confirm=False,
            executor_ref="features.automation:list_automation_runs",
            response_type="list",
        ),
        AgentTool(
            name="automation_run_cancel",
            category="automation",
            description="取消指定 GMS ATS 运行",
            api_path="/api/automation/runs/{run_id}/cancel",
            method="POST",
            params=[{"name": "run_id", "type": "string", "required": True, "desc": "ATS Run ID"}],
            keywords=_kw("automation", "取消ATS", "停止ATS", "取消自动化任务"),
            is_readonly=False,
            is_dangerous=False,
            requires_confirm=True,
            executor_ref="features.automation:cancel_automation_run",
            response_type="status",
        ),
        AgentTool(
            name="automation_run_retry",
            category="automation",
            description="重试指定的终态 GMS ATS 运行",
            api_path="/api/automation/runs/{run_id}/retry",
            method="POST",
            params=[{"name": "run_id", "type": "string", "required": True, "desc": "ATS Run ID"}],
            keywords=_kw("automation", "重试ATS", "ATS重跑", "重试自动化任务"),
            is_readonly=False,
            is_dangerous=False,
            requires_confirm=True,
            executor_ref="features.automation:retry_automation_run",
            response_type="status",
        ),
        AgentTool(
            name="cluster_status",
            category="cluster",
            description="查看主机集群运行模式和 Worker 数量",
            api_path="/api/cluster/status",
            method="GET",
            params=[],
            keywords=_kw("cluster", "集群状态", "cluster status", "Worker状态"),
            is_readonly=True,
            is_dangerous=False,
            requires_confirm=False,
            executor_ref="features.cluster.api:cluster_status",
            response_type="status",
        ),
        AgentTool(
            name="cluster_workers",
            category="cluster",
            description="查询集群 Worker 主机",
            api_path="/api/cluster/workers",
            method="GET",
            params=[],
            keywords=_kw("cluster", "Worker列表", "集群主机", "主机列表"),
            is_readonly=True,
            is_dangerous=False,
            requires_confirm=False,
            executor_ref="features.cluster.api:list_workers",
            response_type="list",
        ),
        AgentTool(
            name="cluster_devices",
            category="cluster",
            description="查询集群设备池",
            api_path="/api/cluster/devices",
            method="GET",
            params=[{"name": "worker_id", "type": "string", "required": False, "desc": "Worker ID"}],
            keywords=_kw("cluster", "集群设备", "设备池", "Worker设备"),
            is_readonly=True,
            is_dangerous=False,
            requires_confirm=False,
            executor_ref="features.cluster:list_devices",
            response_type="list",
        ),
        AgentTool(
            name="cluster_jobs",
            category="cluster",
            description="查询持久化 Cluster Job",
            api_path="/api/cluster/jobs",
            method="GET",
            params=[{"name": "limit", "type": "integer", "required": False, "desc": "返回数量"}],
            keywords=_kw("cluster", "集群任务", "Cluster Job", "持久化任务"),
            is_readonly=True,
            is_dangerous=False,
            requires_confirm=False,
            executor_ref="features.cluster.jobs.api:list_jobs",
            response_type="list",
        ),
        AgentTool(
            name="cluster_job_cancel",
            category="cluster",
            description="停止指定 Cluster Job",
            api_path="/api/cluster/jobs/{job_id}/cancel",
            method="POST",
            params=[{"name": "job_id", "type": "string", "required": True, "desc": "Cluster Job ID"}],
            keywords=_kw("cluster", "停止集群任务", "取消Cluster Job", "停止Worker任务"),
            is_readonly=False,
            is_dangerous=False,
            requires_confirm=True,
            executor_ref="features.cluster.jobs.api:cancel_job",
            response_type="status",
        ),
        AgentTool(
            name="build_jobs",
            category="build",
            description="查询固件构建任务",
            api_path="/api/build/jobs",
            method="GET",
            params=[
                {"name": "status", "type": "string", "required": False, "desc": "构建状态"},
                {"name": "limit", "type": "integer", "required": False, "desc": "返回数量"},
            ],
            keywords=_kw("build", "构建任务", "编译状态", "build jobs"),
            is_readonly=True,
            is_dangerous=False,
            requires_confirm=False,
            executor_ref="features.build:list_build_jobs",
            response_type="list",
        ),
        # ---- SDK 源码源管理（Redmine 分析只读源码取证的数据源，用户
        # 管理页「SDK 配置」页签同款后端 /api/sdk/manage/*）。守卫在
        # 路由内：读需登录人类，写需管理员提权；提权不足时按 403
        # elevation_required 走既有暂停-提权流程。SSH 口令不在参数里
        # 出现——只允许复用已保存凭据或免密公钥。----
        AgentTool(
            name="sdk_sources_list",
            category="sdk",
            description="列出已注册的 SDK 源码源（Redmine 分析源码检索数据源，含实时路径校验）",
            api_path="/api/sdk/manage/sources",
            method="GET",
            params=[],
            keywords=_kw("sdk", "SDK源码源", "源码源列表", "有哪些SDK", "SDK列表",
                         "SDK源", "源码检索源", "SDK可用"),
            is_readonly=True,
            is_dangerous=False,
            requires_confirm=False,
            executor_ref="features.sdk.source_manage_api:list_user_sdk_sources",
            response_type="list",
        ),
        AgentTool(
            name="sdk_manage_servers",
            category="sdk",
            description="列出可用的编译服务器（SSH 连接目标清单）",
            api_path="/api/sdk/manage/servers",
            method="GET",
            params=[],
            keywords=_kw("sdk", "编译服务器列表", "构建服务器", "SSH服务器", "编译服务器"),
            is_readonly=True,
            is_dangerous=False,
            requires_confirm=False,
            executor_ref="features.sdk.source_manage_api:list_manage_servers",
            response_type="list",
        ),
        AgentTool(
            name="sdk_sources_discover",
            category="sdk",
            description="枚举编译服务器上的 SDK 根目录候选（添加 SDK 前先发现）",
            api_path="/api/sdk/manage/discover",
            method="POST",
            params=[
                {"name": "target", "type": "string", "required": True,
                 "desc": "SSH 目标，格式 user@host[:port]"},
            ],
            keywords=_kw("sdk", "发现SDK目录", "SDK目录", "枚举SDK", "远端SDK", "编译服务器目录"),
            is_readonly=True,
            is_dangerous=False,
            requires_confirm=False,
            executor_ref="features.sdk.source_manage_api:discover_sdk_roots",
            response_type="list",
        ),
        AgentTool(
            name="sdk_sources_discover_local",
            category="sdk",
            description="枚举本机（Controller 宿主机）上的 SDK 根目录候选",
            api_path="/api/sdk/manage/discover-local",
            method="POST",
            params=[],
            keywords=_kw("sdk", "本机SDK目录", "本机源码", "发现本机目录", "本机SDK"),
            is_readonly=True,
            is_dangerous=False,
            requires_confirm=False,
            executor_ref="features.sdk.source_manage_api:discover_local_sdk_roots",
            response_type="list",
        ),
        AgentTool(
            name="sdk_sources_add",
            category="sdk",
            description="注册 SDK 源码源（绑定编译服务器路径或本机 git 仓库，需管理员提权）",
            api_path="/api/sdk/manage/sources",
            method="POST",
            params=[
                {"name": "provider", "type": "string", "required": True,
                 "desc": "源类型：local_git（本机）或 ssh_git（编译服务器）"},
                {"name": "repo_root", "type": "string", "required": True,
                 "desc": "SDK 根目录绝对路径"},
                {"name": "target", "type": "string", "required": False,
                 "desc": "ssh_git 时的 SSH 目标 user@host[:port]"},
                {"name": "server_id", "type": "string", "required": False,
                 "desc": "或使用已保存的编译服务器 ID"},
                {"name": "label", "type": "string", "required": False, "desc": "显示名称"},
                {"name": "android_version", "type": "string", "required": False,
                 "desc": "Android 版本标签，如 16"},
                {"name": "default_revision", "type": "string", "required": False,
                 "desc": "默认检索 revision，默认 HEAD/main"},
            ],
            keywords=_kw("sdk", "添加SDK", "注册SDK", "绑定SDK", "新增源码源", "添加源码源"),
            is_readonly=False,
            is_dangerous=False,
            requires_confirm=True,
            executor_ref="features.sdk.source_manage_api:register_sdk_source",
            response_type="detail",
        ),
        AgentTool(
            name="sdk_sources_delete",
            category="sdk",
            description="删除已注册的 SDK 源码源（需管理员提权）",
            api_path="/api/sdk/manage/sources/{source_id}",
            method="DELETE",
            params=[
                {"name": "source_id", "type": "string", "required": True, "desc": "源 ID"},
            ],
            keywords=_kw("sdk", "删除SDK", "删除源码源", "移除源码源", "注销SDK源"),
            is_readonly=False,
            is_dangerous=False,
            requires_confirm=True,
            executor_ref="features.sdk.source_manage_api:delete_sdk_source",
            response_type="status",
        ),
    ]
    for tool in extras:
        if not registry.get(tool.name):
            registry.register(tool)
    register_knowledge_agent_tools(registry)


def register_android_ui_tools(registry: ToolRegistry) -> None:
    definitions = (
        (
            "devices_ui_layout",
            "读取指定Android设备当前页面的结构化UI元素和坐标",
            "/api/devices/ui/layout",
            [{"name": "serial", "type": "string", "required": True, "desc": "设备序列号"}],
            ["UI布局", "页面元素", "控件", "android layout", "界面识别"],
            True,
            False,
            "features.devices.ui_control_api:ui_layout",
        ),
        (
            "devices_ui_tap",
            "在指定Android设备上点按UI坐标",
            "/api/devices/ui/tap",
            [
                {"name": "serial", "type": "string", "required": True, "desc": "设备序列号"},
                {"name": "x", "type": "integer", "required": True, "desc": "横坐标"},
                {"name": "y", "type": "integer", "required": True, "desc": "纵坐标"},
            ],
            ["点击控件", "点按", "tap", "点击坐标", "UI操作"],
            False,
            True,
            "features.devices.ui_control_api:ui_tap",
        ),
    )
    for name, description, path, params, keywords, readonly, confirm, executor_ref in definitions:
        registry.register(AgentTool(
            name=name,
            category="device",
            description=description,
            api_path=path,
            method="POST",
            params=params,
            keywords=keywords,
            is_readonly=readonly,
            is_dangerous=False,
            requires_confirm=confirm,
            executor_ref=executor_ref,
            response_type="detail",
        ))


registry = _build_registry()
