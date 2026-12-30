# GMS Remote Test Web 项目说明书

> 面向 Android GMS 认证测试的分布式设备调度、固件烧写、自动化回归与 AI 协同诊断平台工程规格说明，覆盖四角色系统拓扑、22 个后端业务域、单壳层 Web 工作区、零信任安全边界及生产运维契约。
>
> **文档基线**：2026-12-26 · **默认端口**：5001 (HTTPS) · **生产基线**：Ubuntu 22.04 / Python 3.10 · **核心框架**：FastAPI 0.141.1 / SQLite WAL

**GMS Remote Test Web** 是一套面向 Android GMS（Google Mobile Services）认证测试场景的分布式远程测试与设备调度平台，将分散在不同物理主机上的 Android 设备、CTS / GTS / VTS / STS 测试套件、Rockchip 固件与 GSI 镜像、远程构建服务器以及 Redmine / Gerrit 研发协同系统收敛至统一的 Web 控制面与受控 Agent 接口（见 [README.md](../../README.md)、[architecture/overview.md](../architecture/overview.md)）。平台以 FastAPI Controller 为唯一状态与授权中枢，通过带 Token 的拉取式命令队列驱动分布在不同 Linux 测试节点上的 Worker Agent 执行实际 ADB / Fastboot / Tradefed / AOA 操作，同时为 Codex、Kimi、kkagent 等 AI Agent 提供独立的 CLI、MCP 与一次性审批通道。

工程实现上，仓库遵循严格的分层与无环依赖治理：`bootstrap/`（14 个组装模块）作为组合根完成路由注册、依赖注入与生产安全自检；`features/` 划分为 22 个相互隔离的业务域，跨领域能力通过 `foundation/`（含统一本地大模型内核 `foundation/ai/`、统一本地缓存 `foundation/cache/` 与跨领域端口 `*_port.py`）下沉解耦；`worker/` 保持与后端业务域独立运行，仅通过类型化契约和认证 HTTP(S) 通信（见 [AGENTS.md](../../AGENTS.md)）。前端采用无构建链的单壳层静态架构，整合 22 个核心工作区页面与 38 个共享模态弹框，统一受控于 `GmsPageLifecycle` 与 `GmsResources` 生命周期管理器，以防止跨页切换时的轮询与监听器泄漏。

| 关键指标 | 数值 | 说明 |
| --- | --- | --- |
| 核心部署角色 | **4** | Controller / Worker Agent / Device Source / Agent Runtime |
| 后端业务域 / 前端工作区 | **22 / 22** | `features/*` 解耦业务域与 `web/shell/pages/*.html` 单壳层页面 |
| 共享壳层模态弹框 | **38** | `web/shell/dialogs/*.html` 统一单一可见性归属 |
| Playwright 浏览器与运行时 UI 用例 | **858** | `pytest --collect-only tests/e2e tests/runtime_ui` 实测收集数 |

---

## 目录

1. [系统定位与四角色部署拓扑](#一系统定位与四角色部署拓扑)
2. [代码分层架构与依赖治理规则](#二代码分层架构与依赖治理规则)
3. [后端 22 个核心业务域能力矩阵](#三后端-22-个核心业务域能力矩阵)
4. [自动工坊（ATS）、设备接入与烧写边界](#四自动工坊ats设备接入与烧写边界)
5. [Agent Runtime、AI 诊断与知识联邦](#五agent-runtimeai-诊断与知识联邦)
6. [前端单壳层架构与 UI 基础设施规范](#六前端单壳层架构与-ui-基础设施规范)
7. [安全模型、三轨认证与执行边界](#七安全模型三轨认证与执行边界)
8. [技术栈、部署模式与测试质量门禁](#八技术栈部署模式与测试质量门禁)

---

## 一、系统定位与四角色部署拓扑

GMS 认证测试长期面临三类核心痛点：测试设备物理分散在 Windows 桌面、实验室 Linux 主机与远程机房中，难以跨团队安全共享；单次完整套件回归往往需要串联 Gerrit 补丁拉取、远程构建服务器编译、Rockchip 整包或 GSI 烧写、user build 无 ADB 状态下的 AOA 开机向导跳过，以及分片 Tradefed 执行与失败重试；测试报告与 Redmine 工单、Android 官方规范及 SDK 源码割裂，定位成本高。GMS Remote Test Web 通过将控制面与执行面彻底分离，围绕四个职责清晰的角色构建了端到端基础设施（规范图源见 [architecture/platform-topology.mmd](../architecture/platform-topology.mmd)）。

```mermaid
flowchart TB
    Browser["Web Browser"]
    Agent["Agent Runtime (Codex / Kimi / kkagent)"]
    Controller["FastAPI Controller (Auth / Scheduler / Butler)"]
    DB[("SQLite WAL State")]
    WorkerA["Linux Worker A"]
    WorkerB["Linux Worker B"]
    Source["USB/IP Device Source (Windows / Linux)"]
    Devices["Android Devices"]
    Suite["Test Suites (CTS / GTS / VTS / STS)"]
    Build["Build Server"]
    External["External Systems (Redmine / Gerrit / AI / OpenGrok)"]

    Browser -->|"HTTPS / WebSocket"| Controller
    Agent -->|"HTTPS + Service Token"| Controller
    Controller --> DB
    WorkerA -->|"Heartbeat / Poll / ACK"| Controller
    WorkerB -->|"Heartbeat / Poll / ACK"| Controller
    Controller -.->|"Command in poll response"| WorkerA
    Controller -.->|"Command in poll response"| WorkerB
    Source -->|"USB/IP (vhci_hcd)"| WorkerA
    WorkerA -->|"ADB / Fastboot / AOA"| Devices
    WorkerB -->|"ADB / Fastboot / AOA"| Devices
    WorkerA --> Suite
    WorkerB --> Suite
    Controller -->|"SSH (ssh_pool)"| Build
    Controller --> External
```

四个运行角色之间不存在隐式直连或越权调用：

- **Controller**（入口 `app.py`）：运行在中心控制主机，负责 Web UI 渲染、三轨认证、RBAC 权限判定、设备租约（Device Claim / Lease）仲裁、任务状态机、报告索引、集群编排与外部系统集成，底层状态持久化于启用 WAL 模式的 SQLite 数据库（见 [architecture/overview.md](../architecture/overview.md)、[security.md](../security.md)）。
- **Worker Agent**（`worker/`）：部署在直接执行 GMS 测试的 Linux 主机上，以出站 HTTPS 携带 per-worker Bearer Token 向 Controller 注册、发送心跳、轮询类型化命令并回传 ACK；设备所在测试机无需开放任何入站执行端口（ADR-0001）。
- **Device Source**：物理连接 Android 设备的宿主机，既可以是 Worker 本机，也可以是通过 USB/IP 共享设备的 Windows 主机（配合 `usbipd-win` 与 Source Agent）或 Ubuntu 主机；在 USB/IP 数据面中，设备物理上始终留在 Source 主机，Worker 通过 Linux 内核 `vhci_hcd` 虚拟总线导入后按本地 USB 语义访问。
- **Agent Runtime**（`agent/gms-remote-test/`）：独立安装于构建服务器或开发者终端，为 Codex、Kimi、kkagent 提供 `gms-rt-*` CLI、`gms_rt_*` MCP 工具与 Python SDK，全程使用 `0600` 权限的 Service Token 访问 Controller，绝不持有平台人类账号密码，也不绕过服务端权限与一次性审批门禁（见 [agent/overview.md](../agent/overview.md)）。

| 部署角色 | 源码入口 | 通信协议与认证凭据 | 核心职责边界 | 严禁越界事项 |
| --- | --- | --- | --- | --- |
| **Controller** | `app.py`、`bootstrap/`、`features/` | HTTPS + Session Cookie（CSRF）/ Bearer Token / WebSocket | 统一鉴权、设备租约、任务调度、报告索引、外部协同与 Web 壳层服务 | 不直接越过 Worker 边界操控远端物理设备，不在轮询路径回传整包大镜像 |
| **Worker Agent** | `worker/`（28 个核心模块） | 出站 HTTPS + 独立 Worker Token（session/generation fencing） | ADB / Fastboot / Tradefed / AOA HID / USB/IP Client / 流式 SHA-256 校验与日志上报 | 不依赖 `features/` 业务代码，不接受无 token 入站指令 |
| **Device Source** | Windows `usbipd-win` + Source Agent / Ubuntu | USB/IP 协议 + 受审计 SSH（bind 阶段） | 提供物理 USB 设备共享；Windows 来源侧直接执行 RKDevTool 整包烧写并重建共享 | Linux USB/IP 来源禁止跨网络勉强执行整包固件烧写（服务端显式拒绝） |
| **Agent Runtime** | `agent/gms-remote-test/`（同步生成至 `plugins/`） | HTTPS + 0600 Service Token + 一次性 Approval Token | 面向 Codex / Kimi / kkagent 的 CLI、MCP、SDK 与 Skill 分发包 | 不可提权（`is_elevated` 恒为 False），不直接运行 Tradefed，不手改 `plugins/` |

---

## 二、代码分层架构与依赖治理规则

为避免多业务域演进导致的循环导入与“上帝模块”膨胀，项目在代码结构上执行由架构门禁测试强制守护的四层单向依赖模型（见 [AGENTS.md](../../AGENTS.md)、[architecture/adr/0002-feature-foundation-boundary.md](../architecture/adr/0002-feature-foundation-boundary.md)）：

```mermaid
flowchart TB
    Web["Web Shell & 静态前端 (web/)<br/>22 工作区页面 · 38 弹框 · GmsPageLifecycle"]
    AgentPkg["Agent Runtime (agent/gms-remote-test/)<br/>gms-rt CLI · MCP Server · SDK · Skill"]
    Bootstrap["组合根与运行时装配 (app.py + bootstrap/ · 14 模块)<br/>routes · dependencies · lifecycle · production_security · task_kinds"]
    Features["业务域层 (features/ · 22 个领域)<br/>严禁跨 Feature 导入内部子模块，仅通过 __init__.py 公开导出"]
    Worker["独立执行节点 (worker/ · 28 核心模块)<br/>零 Feature 依赖 · 仅经认证 Poll/ACK 通信"]
    Foundation["公共基础设施与跨领域端口 (foundation/)<br/>foundation/ai · foundation/cache · SSHExecutor · SQLite WAL · TaskRegistry"]

    Web --> Bootstrap
    AgentPkg --> Bootstrap
    Bootstrap --> Features
    Features -.->|"Typed Poll / ACK"| Worker
    Features --> Foundation
    Worker --> Foundation
```

仓库级治理依赖四项刚性约束：

1. **严格无环与公开导出边界**：`features/` 下各域可导入 `foundation/`，但 `foundation/` 绝不可反向导入 `features/`；跨业务域调用只能通过 `features/<domain>/__init__.py` 公开符号，反向回调统一抽象为 `foundation/ports/*.py`（`cluster`、`devices`、`automation`、`ops`、`system_event`、`local_worker`）并在启动期注入，其中 `foundation/retrieval/` 完全独立于业务域和 `bootstrap/`。底层 AI 推理与本地缓存进一步由 `tests/architecture/test_ai_boundary.py` 与 `tests/architecture/test_cache_boundary.py` 强制收口（详见 [统一 AI 内核与本地缓存架构](../architecture/foundation-ai-and-cache.md)）。
2. **统一任务状态机与双写镜像**：持久化任务身份、幂等键与执行代次（generation）统一由 `foundation/task_runtime/registry.py` 与 `foundation/task_runtime/execution.py`（`OwnedExecution`）管理；若业务域自有存储负责状态机主写，则在同一数据库事务中通过 `foundation/task_runtime/mirror.py` Outbox 记录投影并在提交后重放。
3. **跨主机时间契约**：所有新事件与跨主机任务时间戳采用带偏移量的 ISO 8601 UTC（`foundation/observability/timestamps.py`），前端展示通过 `formatLocalTimestamp` 按浏览器时区渲染，GMS 雷达与 ATS 定时计划采用 `next_wall_occurrence` 显式处理夏令时（DST）缺失与重复小时。
4. **统一错误模型**：新增 API 路由统一抛出 `foundation.web.error_model.ApiError`，返回机器可读 `code` 与可执行 `next_actions`，上游 Worker/SSH 故障映射为 `502`，依赖不可用为 `503`，超时为 `504`，`500` 仅保留给未预期的程序错误。

---

## 三、后端 22 个核心业务域能力矩阵

Controller 的全部业务逻辑按垂直领域切分为 `features/` 下的 22 个子包，每个业务域内聚自身的路由层、领域服务、SQLite 仓储、专属测试套件以及部分内嵌专题 UI。

| 功能集群 | 业务域（`features/*`） | 核心能力与关键子模块 |
| --- | --- | --- |
| **设备、集群与执行面** | `devices` | 设备全生命周期管理，含 10 个子包：`adb`、`aoa`、`configuration`、`debug`、`deployment`、`inventory`、`operations`、`serial`、`transport`、`usbip`；支持设备别名映射、串口控制台与多源接入 |
| | `cluster` | 分布式 Worker 管理与调度，含 `deployment`、`device_operations`、`jobs`、`repository`、`transfers`；负责 Worker 注册、心跳、命令队列、租约回收与大文件传输 |
| | `test_execution` | CTS / GTS / GTS-INTERACTIVE / VTS / STS 交互式测试执行、套件扫描、命令编排与实时日志流 |
| | `firmware` | Rockchip 整包固件与 GSI 镜像上传、校验、共享主机浏览、密码静态加密及多路径烧写调度 |
| | `automation` | 自动工坊（ATS）：多阶段流水线编排（`service.py` / `orchestrator.py` / `executors.py` / `recovery_executor.py`）、定时计划（`planning.py`）、失败自动重试与自主收敛循环 |
| **构建、报告与研发协同** | `build` | 远程构建服务器编排，拆分 `service.py`、`discovery.py`、`projection.py`、`executor.py`、`gerrit_preflight.py`、`gerrit_workspace.py` 与 `evidence_reconcile.py`（构建机侧大产物 SHA-256 对账） |
| | `reports` | Tradefed 报告归档、安全压缩包双阶段解压校验（`archive.py`）、结构化入库（`TestReportDB`）与跨套件复制 |
| | `gerrit` | Gerrit 变更看板、签名 Webhook 接入、Patchset 可信解析与多补丁排序构建联动 |
| | `redmine` | Redmine 工单同步与 AI 辅助分析，含 `analysis/kkagent`、`cases`、`daily_brief`（每日晨报）、`evidence`（OCR/截图取证）、`knowledge`、`reply`、`repository` |
| **GMS 生态、分析与知识库** | `gms` | GMS 更新雷达（`radar`）、Mainline CVE / Critical Fix 追踪、官方规范解析器（`parsers`）与更新摘要邮件 |
| | `apk` | APK 包静态解析、权限/签名/版本提取与工单证据匹配工作台 |
| | `sdk` | 已登记 `ssh_git` SDK 源码仓库管理、Lunch Target 自动发现与版本锚定 |
| | `knowledge` | 公共/私有知识空间、文档版本与权限控制、外部网页修订追踪（每源保留近 8 个修订，`external/`） |
| | `retrieval` | 独立于其他业务域的结构化切片索引、向量复用与 RRF 混合检索证据召回引擎 |
| **AI 助理与诊断质量层** | `kkagent` | 基于 `foundation/ai/` 统一模型内核的网关管理 API、模型目录维护与健康探针入口（见 [ADR-0040](../architecture/adr/0040-foundation-ai-unified-kernel.md)） |
| | `assistant` | 私人助理对话编排、项目工具注册表规划、计划预检确认与跨进程 `flock` 会话崩溃恢复（ADR-0019） |
| | `diagnosis` | 共享诊断编排、统一七节 `DiagnosisReadModel`（serve-time 投影）、Evidence Gate、逐段 Claim Review 与观察收据账本 |
| **身份、系统、通知与运维** | `auth` | 人类 Cookie 会话、临时管理员提权、Agent Service Token、一次性配对码与一次性 Approval Token 签发/消费 |
| | `users` | 用户目录、角色管理、客户端账号解析（`clients.py`）与个人配置隔离 |
| | `email` | 统一邮件网关：顶层 `smtp` 配置、5 类通道（`manual` / `automation` / `ops` / `redmine_reminder` / `update_radar`）、`/api/email/smtp/test` 探针、瞬态重试与 outbox 审计台账（见 [features/email.md](../features/email.md)） |
| | `ops` | 运维可观测性、指标暴露（`GMS_METRICS_TOKEN`）、磁盘审计、安全审计日志与 VPN 代理管理 |
| | `system` | 宿主远程终端/桌面（`host/terminal`）、noVNC、Tailscale 状态探测、Agent 分发包构建（`agent_package`）与 8 视图系统架构拓扑渲染器 |

---

## 四、自动工坊（ATS）、设备接入与烧写边界

自动工坊（`features/automation/`）参考 OmniLab ATS 的运行列表、结果统计与重跑追溯理念，但不替换原有 GMS 执行体系，而是复用平台既有的构建、固件、设备租约与 Tradefed 能力，串联起无人值守的端到端测试闭环（见 [features/automation.md](../features/automation.md)）。新建任务按**固件、设备、测试、执行**四步向导组织，并支持组合最多 20 步的多步骤定时计划（支持手动、5–10080 分钟固定间隔以及带 IANA 时区与 DST 规则的每日/每周调度）。

```mermaid
flowchart LR
    S1["1. 预检与补丁校验<br/>1–10 有序 Gerrit 补丁<br/>临时 checkout 校验冲突"]
    S2["2. 隔离构建与封存<br/>独立 SDK 副本编译<br/>构建机侧 SHA-256 对账"]
    S3["3. 固件暂存后锁机<br/>artifact_ready → fetching<br/>→ waiting_device"]
    S4["4. 烧写与 AOA 恢复<br/>Device Claim + Generation<br/>AOAv2 HID → 确认 ADB/Wi-Fi"]
    S5["5. 分片测试与续租<br/>20s 租约心跳 · 1–32 分片<br/>600s 模块陈旧上报监测"]
    S6["6. 归档、重试与释放<br/>0–5 次有界失败重试<br/>核验安全终态后释放 Claim"]

    S1 --> S2 --> S3 --> S4 --> S5 --> S6
    S6 -.->|"失败用例自动 Retry（跳过编译/烧写）"| S5
```

### 关键工程保障机制

- **先暂存、后锁机与防孤儿占用**：SSH 编译产物进入烧写前，先经由 `artifact_ready → artifact_fetching → waiting_device` 在 Controller 侧完成断点续传暂存与单趟流式 SHA-256 校验，确认固件就绪后才申请物理设备锁。执行期间编排器每 20 秒续租并监控心跳，模块进度超过 600 秒未刷新即触发陈旧告警；流水线收敛或异常退出时仅在确认命令与任务均处于安全终态后释放自身匹配的 `generation` 租约，无法证明安全结束的不可逆动作保留为 `review_required` 状态，防止误释放。全程有界诊断事件流（最多 500 条，经 `foundation.security.redaction` 脱敏凭据、本机路径与序列号）可通过 `GET /api/automation/runs/{run_id}/system-events` 查询。
- **隔离 Gerrit 补丁构建**：绑定已登记 `ssh_git` SDK 来源后，管理员可附加 1–10 个有序 Gerrit 补丁；系统先在独立临时 checkout 中执行轻量兼容性检查（校验 SHA、分支祖先、父提交依赖与 cherry-pick 冲突），正式编译在 `workspace_root/.gms_ats_builds/<job_id>/sdk` 副本中进行，绝不污染原始源码树。
- **三类重跑语义**：严格区分全量**重跑流水线**（按当前主体重新鉴权并执行全部阶段）、**指定历史报告 Retry**（按「主机 + 套件 + 相对目录」固化，仅重跑失败用例）以及**失败用例自动重试**（0–5 次上限、10–3600 秒间隔，跳过编译烧写并在同一 Worker 原目录重跑）。

### 设备接入方式与固件烧写能力边界

| 设备接入方式 | 数据通道机制 | ADB / Tradefed 测试 | 整包固件烧写能力 | AOA HID 恢复能力 |
| --- | --- | --- | --- | --- |
| **本地 USB** | Worker 直连物理 USB 总线 | 完整支持（含 1–32 分片） | 支持，在同一 Worker 逐台执行 Rockchip 烧写与 GSI 刷机 | 完整支持（AOAv2 Accessory / HID） |
| **Windows USB/IP** | `usbipd-win` → Worker `vhci_hcd` | 完整支持 | 支持，所有权归属 Source 端：由 Source Agent + RKDevTool 在来源机执行，完成后重建 USB/IP | 依赖物理 USB 端口与重枚举确认 |
| **Linux USB/IP** | Linux `usbip` → Worker `vhci_hcd` | 支持共享、分配与重连 | **不支持**（执行时显式拒绝，避免跨 USB/IP 勉强刷机） | 视通道穿透与设备重枚举状态 |
| **ADB Proxy** | TCP / ADB 协议代理转发 | 支持 ADB 命令与套件执行 | **不支持**（无 Fastboot / RockUSB 通道） | **不支持**（无 AOA HID 通道） |

---

## 五、Agent Runtime、AI 诊断与知识联邦

### Agent Package 生成链与多 Controller 路由

`agent/gms-remote-test/` 是全仓库唯一手工维护的 Agent 源码根，`package.yaml` 是唯一版本权威源；`plugins/gms-remote-test/` 由 `python tools/scripts/agent/sync_package.py .` 自动同步生成（严禁手改），再由 `build_package.py` 经进程级文件锁原子构建出带 SHA-256 与 Ed25519 签名的分发包，默认保留最新 3 个版本（见 [agent/overview.md](../agent/overview.md)）。包内统一封装 `gms-rt-*` Shell CLI、`gms_rt_*` MCP Server/Launcher、`gms-agent` 安装升级工具、`gms_agent/` Python SDK 及多客户端（Codex / Kimi / kkagent）Skill 与 manifest。编译服务器等共享主机支持通过 `~/.config/gms-agent/profiles/<profile>.toml` 同时接入多个 Controller，MCP 解析采用严格的 **fail-closed** 策略，遇到多 profile 歧义时绝不按文件排序猜测，必须显式指定 `--profile` 或 `GMS_RT_PROFILE`。

### 证据门禁驱动的 AI 诊断与联邦知识检索

- **背景召回与已验证根因分离**：`features/knowledge/` 与底座独立引擎 `foundation/retrieval/` 提供公共联邦检索（聚合 Android Internals Wiki、CDD 与外部网页规范，每源保留最近 8 个修订，经 RRF 混合排序返回），所有外部命中均显式标记为 `background`，仅用于引导匹配版本的 APK / SDK / CodeSearch 取证，不得直接充当根因结论（ADR-0014）。私有知识按 `owner_id` 严格隔离并复用切片向量，文档编辑引发偏移变动后，旧引用自动失效。
- **统一诊断与逐段复核**：Redmine 工单分析与每日晨报（`daily_brief`）共用统一后台分析流水线（ADR-0013）：分析 Worker 先完成工单附件/截图 OCR 取证、Android 版本与 Mainline/Critical Fix 匹配，再经由 `foundation/ai/` 统一模型内核完成推理生成报告，发布前必须经过 **Evidence Gate** 与逐段 **Claim Review** 复核（ADR-0036）；缺失证据必须显式声明，诊断建议不自动执行设备操作、提交 Gerrit 或回写工单。Web、CLI、MCP 与私人助理统一消费 serve-time 投影的七节 `DiagnosisReadModel`，私人助理会话锚点（`assistant/agent_sessions.json`）采用 `0600` 原子替换与跨进程 `flock` 持久化（ADR-0019）。

---

## 六、前端单壳层架构与 UI 基础设施规范

前端采用无构建链的原生 HTML / CSS / ES Module 单壳层（Single Shell）多工作区架构。壳层骨架位于 `web/shell/shell.html`，统一挂载侧边栏、页头动作区、通知中心、**22 个业务工作区页面**（`web/shell/pages/*.html`）与 **38 个共享模态弹框**（`web/shell/dialogs/*.html`），静态资源版本修订号通过 `python tools/scripts/maintenance/asset_revisions.py --check` 强制校验。

| 工作区分组 | 壳层页面（`web/shell/pages/*.html` · 共 22 页） | 核心交互特征与共享底座 |
| --- | --- | --- |
| **测试与设备作业** | `test`、`test-suites`、`devices`、`devices-console`、`automation`、`cluster` | 单/多设备套件执行、固件/GSI 烧写、AOA 录制与回放、串口/ADB 控制台、ATS 流水线与集群监控 |
| **报告、质量与研发协同** | `reports`、`report-analysis`、`apk-analysis`、`redmine-agent`、`gerrit-dashboard` | 报告登记检索、失败用例诊断工作台、APK 静态剖析、Redmine 工单与晨报、Gerrit 变更看板 |
| **AI 助理与知识体系** | `gms-assistant`、`notes`、`architecture`、`api-docs` | 私人助理（独立路径 `/gms-assistant/...`）、个人/公共知识空间、8 视图系统拓扑图与在线 API 工作台 |
| **主机运维与系统治理** | `desktop`、`terminal`、`users`、`agent`、`security-audit`、`tools`、`websites` | noVNC 远程桌面、xterm 宿主终端、用户与 Agent 配对授权、安全审计日志、VPN 代理及内部工具导航 |

三项核心前端契约基础设施：

1. **视觉与尺寸契约**（`ui-foundations.css`、`ui-sizing.css`、`typography.css`）：规定数据表默认左对齐基线、数字列等宽右对齐（`.ui-col-num`）、操作列紧凑不换行（`.ui-col-actions`）以及统一的 8px 页面外边距与控件高度，由 `tests/test_ui_sizing_contract.py` 与渲染级 Playwright 测试守护（详见 [UI 几何规范](../ui/sizing.md) 与 [全局字体契约](../ui/typography.md)）。
2. **单可见性归属的弹窗体系**（`modal.js` / `modal-lifecycle.js` / `dialog-frame.js`）：每个弹框严格由 `ModalManager`、内嵌控制器或原生 `<dialog>` 之一独占显示状态，禁止混写 `style.display`，支持并发确认栈、Escape 退栈与最小化停靠坞（详见 [弹框规范](../ui/modal-style.md)）。
3. **请求与资源作用域托管**：所有 JSON 请求经 `GmsApi.requestJson`、原始流与 WebSocket 经 `browser-session.js`，所有定时器、Observer 与轮询器统一登记至 `GmsPageLifecycle` 与 `GmsResources`，页面切换时自动中止在途请求并释放视图资源，同时保留后台独立任务的运行态（见 [architecture/page-load-lifecycle.md](../architecture/page-load-lifecycle.md)）。

---

## 七、安全模型、三轨认证与执行边界

平台安全架构遵循最小权限与纵深防御原则（完整规格见 [security.md](../security.md)）：

| 安全防线 | 实现载体 | 核心不变量与约束规则 |
| --- | --- | --- |
| **三轨独立认证** | `features/auth/access.py`<br>`features/cluster/worker_auth.py` | 人类 Cookie 会话（带 CSRF）、Agent Service Token（SHA-256 存库、默认 90 天、仅凭 scopes 与 worker/device ACL 授权，拒绝失败绝不回退 cookie）、Worker 独立 Bearer Token 三轨严格隔离 |
| **角色、提权与审批** | `features/auth/constants.py`<br>`features/auth/approval_tokens.py` | 人类角色分 `user` / `device_operator` / `admin`；普通用户可临时提权但不改角色；Agent **永不可提权**，且无法调用人类专属接口；任意 shell 命令与固件烧写强制要求人类会话签发的一次性 Approval Token（30–600s TTL，精确绑定设备、固件 SHA-256 与参数） |
| **路由授权静态门禁** | `tests/architecture/test_route_authorization.py` | 所有 state-changing `/api` 路由（POST/PUT/PATCH/DELETE）必须声明 `Depends(require_*)` 或调用权限 helper；`MIGRATION_ALLOWLIST` 上限 7 条且只减不增 |
| **SSH 与 Shell 执行边界** | `foundation/ssh_executor.py`<br>`foundation/processes.py`<br>`features/build/executor.py` | 业务层禁止直接调用 `ssh.exec_command()`，统一经并发双流 drain 的 `SSHExecutor` + 严格 `known_hosts` 校验；`shell=True` 仅允许出现在 `processes.py` 与 `build/executor.py`（模板参数强制 `fullmatch` / `choices` + shell quote），由 AST 架构测试静态守护 |
| **上传与压缩包防护** | `foundation/uploads.py`<br>`features/reports/archive.py`<br>`foundation/archives.py` | 统一 `os.path.commonpath` 防目录穿越与 token 净化；压缩包解压前后双校验，拒绝符号链接与 FIFO，硬限制 `MAX_ARCHIVE_FILES = 10,000`、`MAX_ARCHIVE_EXPANDED_BYTES = 2 GiB` |
| **秘密管理与启动自检** | `foundation/secrets.py`<br>`bootstrap/production_security.py` | `*_KEY_FILE` 强制 `0600` 权限文件路径（Fernet 主密钥 + Ed25519 签名密钥）；`GMS_ENV=production` 启动前 fail-closed 校验 HTTPS origins、≥32 字符控制面令牌与全部 worker token，任一不满足即拒绝接收流量 |

---

## 八、技术栈、部署模式与测试质量门禁

### 运行基线与核心依赖

平台当前生产基线锁定在 **Ubuntu 22.04 x86_64** 与 **Python 3.10**（内置 `tools/tesseract` 依赖 `libtiff.so.5`，故明确不承诺 Ubuntu 24.04 支持），同时在 CI 中维护 Python 3.11 零豁免依赖审计参考腿（见 [platform-support-matrix.md](../platform-support-matrix.md)）。核心后端依赖版本钉死在 [requirements.txt](../../requirements.txt)：

- **Web 与异步层**：`fastapi==0.141.1`、`starlette==1.3.1`、`uvicorn[standard]==0.40.0`、`pydantic==2.12.5`、`aiohttp==3.14.4`、`jinja2==3.1.6`
- **远程控制与硬件接入**：`paramiko==5.0.0`、`scp==0.15.0`、`pyusb==1.3.1`（AOAv2 libusb）、`uiautomator2==3.7.0`、`pyudev==0.24.4`、`pyserial==3.5`
- **安全与文档取证**：`cryptography==50.0.0`、`pypdf==7.1.1`、`pytesseract==0.3.13`、`docling[rapidocr]==2.154.0`（Python 3.11+）、`python-redmine==2.5.0`

### 三种标准部署与交付形态

1. **源码开发模式**：创建虚拟环境安装 `requirements.txt`，以 `GMS_ENV=development python app.py` 启动（默认端口 `5001`）；配置、密钥、SQLite 数据库与日志默认落盘于 `configs/local/`、`configs/secrets/` 与数据根目录，绝不提交至 Git。
2. **宿主机生产部署**：通过 `./install.sh` 完成系统服务、HTTPS 证书、Worker Token 与控制面密钥初始化，日常启停使用 `./restart_services.sh`（见 [deployment/production.md](../deployment/production.md)）。
3. **编译版独立部署（实验能力）**：面向 Ubuntu 22.04 x86_64 的 `scripts/release/install_from_github.sh` 一键安装链路，不执行 `git clone` 且不交付明文后端 Python 源码，首次安装强制校验 40 位 GPG 发布者指纹、SHA-256 与内层清单（正式发布前需完成 Nuitka 原生编译与生产 Smoke 验收，见 [deployment/compiled-independent-install.md](../deployment/compiled-independent-install.md)）。

### 多层次测试矩阵与常用验证命令

仓库围绕 [pyproject.toml](../../pyproject.toml)（Ruff 启用 `E/W/F/I/N/UP/B/SIM/RUF/ASYNC` 与 `S102/S301/S307/S506/S602/S701` 安全规则，Pytest 启用 `asyncio_mode = "auto"` 与 `asyncio_default_fixture_loop_scope = "function"`）与 [Makefile](../../Makefile) 建立了分层验证入口，并在 `.github/workflows/` 下维护了涵盖常规 CI、CodeQL、只读审计、排版与 UI 尺寸校验、弹窗与诊断回归、编译发行验证及真机/长稳压测的 13 条工作流：

```bash
# 1. 全量非浏览器单元与架构契约测试（排除 e2e / runtime_ui / soak）
make repository-test

# 2. Agent 源码、生成插件同步校验、版本契约与源码防泄密扫描
make agent-check
make agent-sync-check

# 3. 发布版本归属与静态资源修订号契约检查
make version-check

# 4. Playwright 浏览器端到端与运行时 UI 回归（858 条用例，缺 Playwright 自动软跳过）
python3 -m pytest tests/e2e tests/runtime_ui -q
```

### 后续演进关注点

按 [platform-support-matrix.md](../platform-support-matrix.md) 与 [README.md](../../README.md) 既定路线，后续运维与架构演进聚焦三项主线：完成生产宿主解释器从 Python 3.10 向 3.11 的迁移并清退 Pillow 12.3.0 豁免清单；完成 Nuitka 原生编译与生产初始化验收后正式发布签名编译版安装包；持续遵守架构无环门禁与单文件规模控制，保持 `features/`、`foundation/` 与 `worker/` 的清晰演进边界。
