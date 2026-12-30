# 架构总览

GMS Remote Test Web 是面向 Android GMS 认证测试场景的远程测试与设备调度平台。它把分散在不同主机上的 Android 设备、GMS 测试套件、固件、构建服务器和测试结果统一到 Web 平台管理，覆盖 CTS / GTS / VTS / STS 测试工作流，以及设备共享、测试调度、固件烧录、报告分析、构建任务、自动化与外部系统集成。

## 总体拓扑

```mermaid
flowchart TB
    Browser["Web Browser"]
    Agent["Codex / Kimi / kkagent"]
    Controller["FastAPI Controller (Butler / 收敛 / 传输)"]
    DB[("Controller SQLite / State")]
    WorkerA["Linux Worker A"]
    WorkerB["Linux Worker B"]
    Source["Windows / Linux USB Source"]
    Devices["Android Devices"]
    Suite["CTS / GTS / VTS / STS"]
    Build["Build Server"]
    External["Redmine / Gerrit / AI / OpenGrok / Knowledge"]

    Browser -->|"HTTPS / WebSocket"| Controller
    Agent -->|"HTTPS + Service Token"| Controller
    Controller --> DB
    WorkerA -->|"Heartbeat / Poll / ACK"| Controller
    WorkerB -->|"Heartbeat / Poll / ACK"| Controller
    Controller -.->|"Command in poll response"| WorkerA
    Controller -.->|"Command in poll response"| WorkerB
    Source -->|"USB/IP"| WorkerA
    WorkerA -->|"ADB / Fastboot"| Devices
    WorkerB -->|"ADB / Fastboot"| Devices
    WorkerA --> Suite
    WorkerB --> Suite
    Controller -->|"SSH (ssh_pool)"| Build
    Controller --> External
```

本图的规范源为 [`platform-topology.mmd`](platform-topology.mmd)，README 与 Web 架构页由契约测试约束为同一组角色和消息方向。

## 业务流程与双平面说明

Web「系统架构」按端到端流程提供 14 个视图（含平台总览与 7 个有规范 `.mmd` 源的核心专项拓扑，以及集群调度与租约、大文件与 CAS、雷达与 APK、自动工坊、报告与缺陷、统一 AI 网关 6 个扩展子系统视图）。设备连接、烧写及 AOA 回放分别展示各自的执行所有权；以下为测试和诊断闭环：

- [测试执行闭环](test-flow-topology.mmd)：Web / Agent 意图 → Controller 鉴权、设备 Claim 与套件预检 → ATS / Cluster Job → Worker Poll、Tradefed / ADB → 原生日志 / 登记报告 → 可选 AI 诊断。**原生套件目录与已登记报告不是同一个存储**。
- [Agent 工单诊断](agent-analysis-topology.mmd)：Agent 工具规划 → Controller 校验入队 → 分析 Worker 取证预检（工单证据、版本匹配、Mainline / Critical Fix / 安全补丁正文及规范召回）→ 模型分析、Evidence Gate 与 Claim Review → 状态和报告落库。Agent 按 run_id 查询并回送原会话；后台任务与 Agent 跟踪生命周期分开。此分析 Worker 是 Redmine 后台服务，不是设备执行 Worker。

基础机制专题：

- [统一身份与资源归属](identity-topology.mmd)：`features/auth/access.py` 的 IdentityContext 区分 user_id、actor_id、owner_id、host_id；`features/users/clients.py` 提供公共解析接口。Host 仅按需解析用于主机路由，机器主体使用显式账号归属。Shell、工作区和设备审批页共享浏览器会话层，旧页面的同源请求按文档 Actor 校验。报告、设备、用户管理和 VPN 状态刷新使用共享轮询，按页面、弹框或账号会话释放。公共知识使用独立属主，后台任务保留原始归属和授权。
- [知识空间与私人助理](knowledge-assistant-topology.mmd)：Knowledge 负责文档、版本及权限；Retrieval 负责结构化索引、混合检索和证据召回；Assistant 经知识路由核验原文引用并输出回答。公共知识库管理员可维护、登录用户可读，私有知识按 Owner 隔离；授权规范仍受来源、版本及模型授权约束。此图描述当前机制，不代表全仓库隔离和实机验收已经完成。

USB/IP 数据面中设备**物理连接在 Source 主机**，Worker 使用 `vhci_hcd` 虚拟 USB 总线访问设备；[USB/IP 拓扑](usbip-topology.mmd) 不应画成设备重新物理连接 Worker。本地 USB 烧写与 Windows Source-side Flash 是两条不同的路径，见 [固件烧写拓扑](firmware-topology.mmd) 和 ADR 0005；Linux Source 的整包固件烧写尚未实现，拒绝而不是跨 USB/IP 勉强继续。

[AOA 回放拓扑](aoa-topology.mmd) 展示 Web 配置 Profile、Controller 存储与调度、Worker 通过 AOAv2 Accessory/HID 注入输入并回报事件和 ACK，以及开机向导完成后的 ADB 连通性校验。AOA 输入注入和 ADB 状态检测是不同环节。

USB/IP 的 Source 端 bind 经受审计 SSH（ADR 0004）；远端 Worker 的 attach 经认证命令队列（ADR 0001），命令随 Poll 响应返回。测试与烧写图同时展示下发和 ACK / 状态回报，原生测试结果仍保留来源边界。

Web「系统架构」的 14 个视图由 `web/static/js/pages/architecture-scene-data.js` 提供静态场景节点与连线，`web/static/js/pages/architecture-scenes.js` 负责绘制；`web/static/css/architecture-scenes.css` 统一视觉样式。页面仅解释逻辑关系，不提供实时服务健康或成功率数据。`docs/architecture/*.mmd` 仍是 8 个核心拓扑协议角色与消息方向的规范源；`features/system/topology_layouts.py` 与 `features/system/topology_view.py` 负责由规范 Mermaid 生成独立 SVG，供架构契约与文本路由验证。场景变更应同时校对对应的 Mermaid 节点、箭头方向和设备资源归属。桌面按可用宽度和高度等比缩放，宽屏可有限横向扩展；窄屏保留最小可读比例和图内滚动。 **独立规范 SVG 渲染器**仍使用统一 14px 节点字体、12px 箭头标签；这些尺寸是 `features/system/topology_view.py` 的渲染常量，不代表 Web 默认交互视图的 CSS 字号。

## 四个主要角色

Web「系统架构 → 平台总览」的「模块职责与依赖」按接入、Controller、Worker、设备通道、外部协同、Knowledge、Bootstrap / Runtime 与 Feature / Foundation 展示职责。外部集成和构建
主机单独列示，具体部署关系与消息方向以总体拓扑为准。Worker 原生结果位于
套件 `results` / `logs`，从测试套件浏览器访问；已登记报告由 Controller
索引，从报告管理访问。

私人助理 默认由 kkagent 根据项目工具注册表规划，Controller 继续负责
鉴权、资源预检和执行；需确认的计划在预检通过后由用户确认。对话引擎与
报告分析模型分别展示状态，失败可显式重试，见 [ADR 0031](adr/0031-conversation-project-agent.md)。
Redmine 分析按 `run_id` 跟踪原任务，私人助理通过当前页内分析阅读器查看执行过程与报告。
恢复监控是原业务步骤的临时连接状态，首次成功查询即恢复正常进度；查询完成不等于分析完成。
工单分析使用匹配版本的 APK / SDK 证据，发布前逐段复核候选结论；复核不
代表根因已经由设备复现，见 [ADR 0036](adr/0036-analysis-claim-review.md)。

1. **Controller**：FastAPI 应用（入口 `app.py`）。负责 Web UI、认证、权限、任务调度、配置、报告、集群状态和外部系统集成。
2. **Worker Agent**（`worker/`）：运行在实际执行 GMS 测试的 Linux 主机上，负责 ADB、Fastboot、Tradefed、USB/IP Client、本地资源探测与任务执行。
3. **Device Source**：Android 设备物理 USB 所在主机。直接 USB/IP 来源工作流当前主要支持 Windows + `usbipd-win`（Ubuntu 来源支持设备共享、分配与重连）。
4. **Agent Runtime**（`agent/gms-remote-test/`）：运行在 Codex / Kimi / kkagent 所在主机，通过 `gms-rt` CLI 和 MCP Adapter 调用 Controller；不直接持有平台用户密码，也不绕过 Controller 的权限、审批和审计边界。

Worker 与 Controller 之间通过带 Token 的 HTTP(S) API 进行注册、Heartbeat、命令轮询和 ACK；Agent 使用独立的 Agent Service Token。生产环境要求 Worker 与 Agent 均通过受信任的 HTTPS Controller URL 访问平台。

## 数据与控制流

- **浏览器 → Controller**：HTTPS + Session Cookie（含 CSRF 防护），WebSocket 用于日志、进度与终端。
- **Agent → Controller**：`gms-rt` CLI / MCP，携带 Agent Service Token；破坏性操作需要一次性 Approval Token。
- **Controller ↔ Worker**：带 Worker Token 的 REST 注册 / Heartbeat / 命令轮询 / ACK，按 session 与 generation 管理重连。Controller 将类型化命令入队，Worker 拉取后执行并回报；需要 SSH 的主机操作仍受 ADR 0004 的统一执行器约束。
- **Worker ↔ Device**：USB/IP 导入后按本地 USB 设备语义访问（adb server / fastboot / upgrade_tool / Tradefed）。
- **Controller ↔ 构建服务器**：SSH Backend + 受控 Build Template（见 [ADR-0004](adr/0004-ssh-execution-boundary.md)）；大产物 SHA-256 由 `features/build/evidence_reconcile.py` 在构建机侧后台封存对账，避免轮询路径回传整包镜像。
- **诊断读模型**：Web / CLI / MCP / Assistant 消费统一的 DiagnosisReadModel（canonical 七节，serve-time 投影、不落库，见 [AI 治理](ai-governance.md)）。

## 知识与诊断边界

- `features.knowledge` 提供公共联邦检索：Android Internals Wiki、CDD 与 Web 文档经 Provider 索引、RRF 排序及来源状态返回；命中为 `background`，不构成已验证根因。Wiki 的源码锚点可引导匹配版本的 SDK / CodeSearch 验证。
- Redmine 从证据快照解析标识符和 Android 版本，召回官方引用及 Web 规范。账号授权导入的 PDF / HTML 仅在工单分析启动或继续模型调用前校验账号、文档版本和实际模型目录后使用。Partner 扫描使用共享来源身份，其认证政策不进入模型；有权使用的规范可通过账号文件导入。规范引用可以说明要求和适用条件，根因仍须结合工单证据。
- 外部网页索引每个来源保留最近八个修订（包括当前修订），版本对比使用当前修订，精确引用可查询仍在保留期内的条款。
- 私有文档按 Owner、模型和片段内容复用向量。编辑导致偏移变化时，查询按照当前文档重新定位证据，证据引用绑定当前版本。旧引用在文档版本更新后返回失效。
- 分析 Worker 使用只读证据工具、证据门禁与逐段结论复核；缺失证据须显式说明。设备验证是独立受控动作，报告或修复建议不意味着自动执行、提交 Gerrit 或回写工单。诊断状态与报告是权威结果，Web / Agent 通过读模型与 run_id 消费。

## 代码组织

```text
Feature
  ↓
Foundation / Port
  ↓
Infrastructure
```

- `features/`：业务 Feature（auth、cluster、devices、firmware、build、test_execution、gms、sdk 等），Feature 之间不互相 import 内部模块，共享逻辑下沉 `foundation/`（见 [ADR-0002](adr/0002-feature-foundation-boundary.md)）。其中 `features/build/` 拆分为编排服务（`service.py`）、工作区发现（`discovery.py`）与读模型投影（`projection.py`）；观察类诊断收据统一经 `foundation.diagnosis.record_diagnosis_observation` 落库。
- `foundation/`：公共基础设施与跨 Feature Port（配置、响应、安全、SSH 执行器、进程边界、`foundation/ai/` 统一本地大模型内核、`foundation/storage/` 统一本地缓存与 SQLite 底座、`foundation/storage/files.py::sha256_file` 单源摘要、`foundation/ports/system_event.py` 运行级系统事件端口、`foundation/net/outbound.py::open_pinned_outbound_url` 与 `foundation/media/` 懒加载运行时等）；`foundation/config/runtime_contracts.py` 定义运行时类型契约，详见 [统一 AI 与本地缓存底座](foundation-ai-and-cache.md)。
- `bootstrap/`：组合根、服务组装与运行时依赖注入；Port 是调用契约，不是另一个独立部署服务。
- `agent/gms-remote-test/`：Agent Package 唯一手工维护源码树；`plugins/gms-remote-test/` 是生成结果。
- `worker/`：Worker 侧执行与 Controller 通信（流式镜像下载单趟校验 SHA-256）。
- `web/`：浏览器 Shell 与静态前端；个人知识管理由 `shell-personal-knowledge.js` 协同 `shell-knowledge-external.js` 与 `shell-knowledge-upload.js` 承载，`features/*/ui/` 与 `web/static/js/{pages,shell}/` 定时器统一纳管于 `window.GmsResources`。

## 时间契约

- 新的跨主机事件和任务时间采用带偏移量的 ISO 8601 UTC；公共生成、
  解析和比较能力由 `foundation/observability/timestamps.py` 提供。存储精度及原有
  UTC 序列化形式保持兼容，禁止通过简单字符串截取转换时区。
- 普通页面使用 `web/static/js/utils.js` 中的 `formatLocalTimestamp`
  按浏览器时区展示；用户配置的调度时区只用于业务计划及其执行时刻。
- 原始日志、签名审计证据、报告标识、日期型统计区间和原始 UTC 导出
  保持来源语义。邮件台账界面显示本地时间，悬停和 CSV 保留原始 UTC。
- 已存时间值保持原样。外部源在写入前根据来源契约标准化（Redmine/Gerrit SDK 时间按 UTC 解释），
  纯日期和业务调度时间保留日历语义。
- 时长、有效期和跨主机先后关系按绝对时间或单调时钟计算；不得使用
  格式化后的展示字符串参与计算。
- GMS 雷达与 ATS 使用 `foundation.observability.timestamps.next_wall_occurrence` 计算日历调度，
  重复小时只选择第一次；DST 缺失时间由业务显式指定顺延（雷达）或跳过（ATS）。
  ATS 间隔计划按绝对时间累加。Redmine 扫描和晨报通过公共 local_clock 保留原有 Controller 本地时钟调度策略。
- 知识空间、晨报、证据库及 Redmine 工单列表使用公共 SQLite `instant_key`
  按绝对时刻比较，日期查询边界按当前 Controller 的业务日历解释。
  旧 data 数据不迁移；需要重新初始化时由维护者显式执行，不由程序自动删除。

## 相关决策记录

完整索引（ID / Title / Status / Supersedes / Superseded by）见
[docs/architecture/adr/README.md](adr/README.md)。

关键入口：

- [ADR-0001 Controller / Worker 边界](adr/0001-controller-worker-boundary.md)
- [ADR-0002 Feature / Foundation 边界](adr/0002-feature-foundation-boundary.md)
- [ADR-0003 Agent Profile Store](adr/0003-agent-profile-store.md)
- [ADR-0004 SSH 执行边界](adr/0004-ssh-execution-boundary.md)
- [ADR-0005 USB/IP 固件烧写所有权](adr/0005-usbip-firmware-ownership.md)
- [ADR-0013 Daily Brief 统一诊断流水线](adr/0013-daily-brief-batch-matches-single-issue-diagnosis.md)
- [ADR-0014 外部知识联邦（background only）](adr/0014-external-knowledge-federation.md)
- [ADR-0019 私人助理 会话持久化与崩溃恢复](adr/0019-agent-session-persistence-recovery.md)
  （配置的数据目录下 `assistant/agent_sessions.json` 恢复锚点及独立脱敏对话记录；
  0600 + 原子替换，锚点更新使用跨进程 flock；任务权威状态仍在对应的
  Cluster Job、ATS、Redmine 持久状态机与报告）
- [AI 执行治理与诊断质量层](ai-governance.md)（execution receipt 账本、
  golden corpus、failure identity、section 级知识检索与全部门禁图）
- [ADR-0040 统一本地大模型底层内核下沉至 foundation/ai/](adr/0040-foundation-ai-unified-kernel.md)（[底座说明](foundation-ai-and-cache.md)）
- [ADR-0041 统一邮件系统网关与全局 SMTP 配置收口](adr/0041-email-system-unified-gateway.md)（[邮件专题](../features/email.md)）
