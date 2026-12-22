"""Additional project tool descriptions, shared by model discovery and execution."""

from features.assistant.butler_tools import butler_definitions


def definitions():
    return [
        {
            "name": "reports_list", "category": "report",
            "description": "查询测试报告（latest 查询同时比较登记报告和当前 Worker 的原生套件结果）",
            "api_path": "/api/reports/list", "method": "GET",
            "params": [
                {"name": "test_type", "type": "string", "required": False, "desc": "测试类型，如 GTS/CTS/VTS/STS"},
                {"name": "latest", "type": "boolean", "required": False, "desc": "查询最新报告时为 true；检查所有匹配套件，按测试开始时间比较"},
                {"name": "worker_id", "type": "string", "required": False, "desc": "沿用工作区 Worker；空字符串表示可访问的 Worker"},
                {"name": "limit", "type": "integer", "required": False, "desc": "返回数量 1-100；最新一份用 1"},
                {"name": "user_only", "type": "boolean", "required": False, "desc": "仅查询当前账号登记的报告，不扫描无账号归属的原生目录"},
                {"name": "report_timestamp", "type": "string", "required": False, "desc": "已登记报告的精确时间戳"},
                {"name": "cluster_job_id", "type": "string", "required": False, "desc": "仅限指定 Cluster Job 的登记报告"},
                {"name": "attempt_id", "type": "string", "required": False, "desc": "仅限指定 attempt 的登记报告"},
                {"name": "automation_run_id", "type": "string", "required": False, "desc": "仅限指定 ATS run 的登记报告"},
                {"name": "status", "type": "string", "required": False, "desc": "登记报告状态"},
                {"name": "cursor", "type": "string", "required": False, "desc": "普通列表查询的 next_cursor"},
            ],
            "keywords": ["最新报告", "GTS报告", "CTS报告", "测试报告", "原生结果", "report"],
            "is_readonly": True, "is_dangerous": False, "requires_confirm": False,
            "executor_ref": "features.reports.api:list_reports", "response_type": "list",
        },
        {
            "name": "cluster_suites", "category": "cluster",
            "description": "查询可访问 Worker 的完整测试套件清单",
            "api_path": "/api/cluster/suites", "method": "GET",
            "params": [{"name": "worker_id", "type": "string", "required": False, "desc": "Worker ID"}],
            "keywords": ["Worker套件", "原生结果", "测试套件"],
            "is_readonly": True, "is_dangerous": False, "requires_confirm": False,
            "executor_ref": "features.cluster.api:list_suites", "response_type": "list",
        },
        {
            "name": "cluster_suite_results", "category": "cluster",
            "description": "通过已认证 Worker 查询套件原生结果；metadata_only 直接读取 XML 摘要",
            "api_path": "/api/cluster/suites/results", "method": "POST",
            "params": [
                {"name": "worker_id", "type": "string", "required": True, "desc": "Worker ID"},
                {"name": "suite_path", "type": "string", "required": True, "desc": "该 Worker 清单中的套件 tools_path"},
                {"name": "metadata_only", "type": "boolean", "required": False, "desc": "true 时读取原生结果 XML 头及 Summary，不启动 Tradefed"},
                {"name": "test_type", "type": "string", "required": False, "desc": "XML 中的测试类型"},
                {"name": "limit", "type": "integer", "required": False, "desc": "摘要返回数量 1-100，在完整扫描后截取"},
            ],
            "keywords": ["Worker报告", "原生测试结果", "GTS报告"],
            "is_readonly": True, "is_dangerous": False, "requires_confirm": False,
            "executor_ref": "features.cluster.api:cluster_suite_results", "response_type": "list",
        },
        {
            "name": "redmine_issue_analyze", "category": "redmine",
            "description": "提交 Redmine 单工单分析（正文、评论、附件和普通日志；异步跟踪结果）",
            "api_path": "/api/redmine-agent/daily-brief/analyze-issue", "method": "POST",
            "params": [
                {"name": "issue_ref", "type": "string", "required": True, "desc": "用户提供的完整工单 URL 或数字单号，工具会转换为 issue_id"},
                {"name": "analysis_mode", "type": "string", "required": False, "desc": "incremental（默认）；明确要求重新全量分析时用 full"},
                {"name": "analysis_hint", "type": "string", "required": False, "desc": "用户指定的分析重点，最多4000字"},
            ],
            "keywords": ["Redmine", "工单分析", "分析工单", "工单附件", "Redmine日志"],
            "is_readonly": False, "is_dangerous": False, "requires_confirm": False,
            "executor_ref": "", "response_type": "status",
        },
        {
            "name": "redmine_issue_analysis_status", "category": "redmine",
            "description": "按 run_id 查询 Redmine 工单分析的进度和结果（只读）",
            "api_path": "/api/redmine-agent/daily-brief/runs/{run_id}", "method": "GET",
            "params": [{"name": "run_id", "type": "string", "required": True, "desc": "提交分析时返回的原始 run_id"}],
            "keywords": ["Redmine", "工单分析进度", "工单分析结果"],
            "is_readonly": True, "is_dangerous": False, "requires_confirm": False,
            "executor_ref": "", "response_type": "detail",
        },
        {
            "name": "firmware_shares", "category": "burn", "description": "列出当前有效的固件分享（需管理员提权）",
            "api_path": "/api/firmware-shares", "method": "GET", "params": [],
            "keywords": ["可用固件", "分享固件", "firmware"], "is_readonly": True,
            "is_dangerous": False, "requires_confirm": False,
            "executor_ref": "features.firmware:list_firmware_shares", "response_type": "list",
        },
        {
            "name": "aoa_profiles", "category": "device", "description": "列出当前账号的可用 AOA 配置",
            "api_path": "/api/devices/aoa/profiles", "method": "GET", "params": [],
            "keywords": ["AOA配置", "AOA profiles"], "is_readonly": True,
            "is_dangerous": False, "requires_confirm": False,
            "executor_ref": "features.devices:list_aoa_profiles", "response_type": "list",
        },
        {
            "name": "sdk_sources", "category": "sdk",
            "description": "列出平台已登记的 Android SDK 源码源，供回答有哪些可用",
            "api_path": "/api/sdk/sources", "method": "GET", "params": [],
            "keywords": [
                "SDK", "sdk", "有哪些SDK", "SDK可用", "哪些SDK", "可用SDK",
                "源码源", "Android源码", "源码检索",
            ],
            "is_readonly": True, "is_dangerous": False, "requires_confirm": False,
            "executor_ref": "", "response_type": "list",
        },
        *butler_definitions(),
    ]
