# Web 私人助理与 kkagent 融合协作架构

## 1. 定位分工（互补而非替代）

| 能力面 | Web 私人助理（平台统一调度前台） | 本地 `kkagent`（配 `gms-remote-test` MCP/CLI） |
| :--- | :--- | :--- |
| **安全与审计边界** | 强状态机（ATS）、RBAC/提权闸门、全流程审计、零宿主 Shell 越权 | 开发者本机终端，具备宿主 Shell、跨机 SSH 与源码修改能力 |
| **核心优势** | 全员可用、并发只读预检（`test_preflight_check`）、受控工作流编排与重启自续接监控、失败自动诊断与一键重测 | 宿主机环境/服务自愈、深度 Mobly/Tradefed 子日志排查、未登记构建机源码修复、单分区替换烧写（如 `vendor_boot-debug.img`） |

## 2. 三层融合机制

1. **Web 侧双引擎自动容灾（`native_ai` 主引擎 ↔ `kkagent` 沙箱备援）**
   - `features/assistant/planning_recovery.py` 默认将 `native_ai`（`foundation.ai.ModelGateway` + 协议级 `tools` + SQLite 多轮记忆）作为主力规划引擎，消除每轮 CLI 子进程启动开销。
   - 在 `GMS_ASSISTANT_BACKEND` 为空或 `auto` 时，若主引擎出现超时、上游错误或格式无效，自动切换至另一可用引擎完成当轮规划，并在 `session["agent_backend"]` 标明 `state="fallback"` 与 `fallback_from`。
2. **结构化脱敏交接包（Web 私人助理 → 本地 `kkagent`）**
   - 当任务触达 Web 沙箱外边界（如 `unrooted_device`、`wifi_concurrency_firmware`、Worker `PATH`/服务修复或单分区刷机），Web 助理通过工具 `assistant_kkagent_handoff`、失败终态快捷按钮或 `GET /api/agent/sessions/{session_id}/handoff` 导出脱敏交接包。
   - 交接包包含会话目标、ATS Run / Cluster Job ID、Worker/设备上下文、自动诊断结论、脱敏错误日志节选及可直接粘贴给 `kkagent` 的提示词与 `gms-rt-*` 首步核对命令，不含任何密码、令牌或私钥。
3. **统一平台回流闭环（本地 `kkagent` → Web 私人助理）**
   - `kkagent` 完成环境修复或源码变更后，通过 `gms-remote-test` MCP/CLI 发起 ATS Run / Cluster Job 或产出标准套件结果目录。
   - Web 私人助理即可直接通过 `automation_run_detail`、`cluster_job_logs_slice`（`GET /api/cluster/jobs/{job_id}/logs/slice`）、`test_logs_slice` 与 `reports_list` 承接后续监控、报告分析与团队审计。
