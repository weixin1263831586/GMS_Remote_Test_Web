# 跨 Agent 统一架构整改台账

目标分支 `audit/main-unification-followup-20261211`，整改基线 `a2a0bd133b734b2c33d0a60137b3b923dea9419e`。任务依据为根目录 `GMS_Remote_Test_Agent.md` 的五阶段方案。清单中的历史命令数以基线运行时重测为准。

所有项目须同时具备生产代码、业务接入、实际测试及核验证据。协议回归、真实客户端、真实业务和实机环境在证据中分别注明。最终验收 HEAD 待记录。

| 项 | 整改目标 | 依赖项 | 执行者 / KKAgent 任务 | 状态 | 修改文件 / 提交与测试 | 缺口 |
| --- | --- | --- | --- | --- | --- | --- |
| 01 | 全量 146 个 CLI 命令与实际业务能力映射审核。 | — | Codex | 基线已核实 | 运行时及源码清单均为 157，`audit_contract.py` 无清单差异 | 逐项业务和 HTTP 路由核验 |
| 02 | 全部 MCP 工具与 CLI、SDK、HTTP 入口映射审核。 | 01 | Codex | 部分验证 | `command-registry.json` 登记 63 条 CLI 映射，另有 2 个 MCP 原生入口。服务令牌可见 62 个 | SDK 和 HTTP 执行映射仅核实快速路径及已改证据入口 |
| 03 | 唯一命令元数据注册表收敛。 | 01–02 | Codex | 部分验证 | CLI 注册表派生 MCP 对应关系和安全注解 | 参数/结果元数据还存在独立声明 |
| 04 | 公共参数及结果 Schema 统一。 | 03 | Codex | 部分验证 | `mcp-tool-schemas.json` 已完成全部 65 工具 211 参数的 JSON Schema 类型与 `description` 强制校验（`cli_inventory.py` + `test_capability_registry.py`） | 全链路响应包装仍存在局部业务适配器 |
| 05 | 统一能力分类及关键词检索。 | 03 | Codex / KKAgent `7a43c298-9113-4629-9cf0-412b32f2c89e` | 部分验证 | CLI 和 MCP 复用目录匹配与命令拼写规则，`audit_contract.py` 验证四组跨入口过滤 | 能力注册表完整统一及验收版本的真实客户端回归 |
| 06 | 统一风险、权限及审批契约。 | 02–04 | Codex | 部分验证 | 通用运行器显式要求只读且安全，元数据刷新失败拒绝执行 | 全部权限与审批场景端到端验收 |
| 07 | CLI 帮助、补全及 MCP 描述派生统一。 | 03–05 | Codex / KKAgent `7a43c298-9113-4629-9cf0-412b32f2c89e` | 部分验证 | CLI 帮助、Bash 和 Zsh 补全读取命令注册表。已实测 Zsh 交互补全及 Bash 候选集 | MCP 全部类型化描述与公共参数契约收敛 |
| 08 | 历史重复命令元数据及包装代码清理。 | 03–07 | Codex | 部分实施 | 删除 MCP 的工具名到 CLI 的推断路径及重复危险工具集合 | 各业务独立包装仍待逐项核对 |
| 09 | 保留强类型 MCP 及原生延迟加载能力。 | 02,06 | Codex | 部分验证 | 全部强类型入口继续注册，轻量模式可选 | KKAgent 原生披露实测 |
| 10 | 完善轻量 MCP 命令发现及描述入口。 | 05–06,09 | Codex / KKAgent 5ae6768f-4dc2-40c7-bfe8-8881bbc46d3d | 部分验证 | `gms_rt_context minimal`、轻量四工具与 typed describe 测试覆盖 | 实际客户端验收 |
| 11 | 公共执行路径与安全审批保持一致。 | 04,06,09–10 | Codex | 待实施 | — | — |
| 12 | CLI + Skill 无 MCP 调用模式。 | 05,07 | Codex / KKAgent 5ae6768f-4dc2-40c7-bfe8-8881bbc46d3d | 部分验证 | KKAgent 实现 CLI 自检范围，CLI 入口测试 48 通过（隔离工作树） | 真实接入客户端的无 MCP 运行 |
| 13 | Skill 及业务 references 渐进式加载。 | 10,12 | Codex / KKAgent 5ae6768f-4dc2-40c7-bfe8-8881bbc46d3d | 部分实施 | Skill 和接入参考已链接最小检查及按需工具清单 | 业务参考渐进加载和真实 Token 实测 |
| 14 | KKAgent 渐进式披露及 Prompt Cache 实测。 | 09–10 | Codex | 部分验证 | KKAgent 实际调用已安装 0.22.102 的 MCP。该轮 44,419 输入 Token（含 2,816 缓存读取）、752 输出 Token，32.93 秒 | 本轮没有调用 SelectTools。待用同一任务对照全量与按需披露，并在验收版本复测 |
| 15 | Codex、Kimi、agy、Grok 兼容性验收。 | 09–13 | Codex | 部分验证 | Codex 在 `workspace-write` 沙箱执行目标分支的本地 CLI 目录查询成功。三种已安装客户端的 doctor 通过，工作树 CLI 0.22.107 在 KKAgent profile 下通过 Controller 最小自检 | Codex、Kimi 的 Controller 最小自检返回认证失败。Kimi 和 agy 的模型调用受限流或配额限制，Grok 未完成调用 |
| 16 | 诊断证据有损截断清理。 | 04 | Codex | 部分验证 | MCP CLI/SDK 结果的共用适配保留大型多字节证据与覆盖字段 | 固件轮询及业务侧其它截断路径待核 |
| 17 | 完整原始证据持久化及引用。 | 16 | Codex / KKAgent adae562e-a139-4efd-b2d4-7ee15577abca | 部分验证 | SDK 临时字节流及 Redmine 原文件 Range 支持 | 跨业务统一的持久引用及恢复 |
| 18 | 统一完整性、版本及来源契约。 | 16–17 | Codex | 部分验证 | `foundation/files.py` 提供统一字节窗口，SDK 绑定 commit + SHA-256 | 全部业务来源、引用及原件版本统一 |
| 19 | 公共检索、范围读取、完整读取及流式交付。 | 18 | Codex / KKAgent adae562e-a139-4efd-b2d4-7ee15577abca | 部分验证 | SDK CLI/MCP/SDK/HTTP 字节入口，Redmine 原件支持 Range | 其它证据域及全部精确检索入口接入 |
| 20 | 证据分页、游标及覆盖状态统一。 | 18–19 | Codex / KKAgent adae562e-a139-4efd-b2d4-7ee15577abca | 部分验证 | 字节级半开窗口和下一偏移，Redmine Range/If-Range | 全部业务游标、覆盖及冲突语义 |
| 21 | 内容哈希缓存及重复证据去重。 | 17–18 | Codex / KKAgent `ab2a4195-e8ef-4814-a662-93e7179829c5` | 部分验证 | SDK 对可缓存的 Git 原始字节复用已验证 SHA-256，连续页只需一次传输 | 跨业务的原始证据和解析索引复用 |
| 22 | 跨会话证据复用及权限隔离。 | 06,18,21 | Codex | 部分验证 | Redmine Range 仍强制 owner 和 scope，缓存复用需上游当前身份重验 | 跨会话 SDK/报告/知识缓存安全验证 |
| 23 | Redmine 增量快照及完整附件索引。 | 18–22 | Codex / KKAgent `c7bac72c-c8ed-4a5b-98f6-80186610ca54` | 部分验证 | 附件增量刷新使用当前身份的条件 GET，精确匹配的强 ETag 和 304 允许复用已校验原件。缺失或哈希冲突触发全量重取，截断响应不入库。隔离证据套件 204 项、集成回归 33 项通过。KKAgent profile 的 Redmine 只读权限及凭据状态检查成功 | 真实上游的工单、完整评论及附件规模，解析与索引复用 |
| 24 | SDK 真实版本及源码完整性校验。 | 18–22 | Codex / KKAgent `ab2a4195-e8ef-4814-a662-93e7179829c5` | 部分验证 | SSH 行视图与字节视图对同一 Git Blob 报告原始字节 SHA-256，超限文件可分段重组。隔离工作树 199 项 SDK 测试通过，归并后 13 项定向测试通过 | 真实远程 SDK、OpenGrok、Manifest 和编译设备环境 |
| 25 | APK、报告及知识库公共证据机制接入。 | 18–22 | Codex / KKAgent `64e0bb2c-572a-4f78-a72e-08a213eaf40d` | 部分验证 | APK 源码与知识 Markdown 已有字节入口。Controller 本地报告成员新增含内容摘要的 HTTP Range 读取，报告隔离回归 190 项通过 | Worker-only 报告原文按需读取、报告无整文件复制分页及真实跨入口回归 |
| 26 | Redmine 确定性证据准备及批量检索。 | 23 | Codex / KKAgent `c7bac72c-c8ed-4a5b-98f6-80186610ca54` | 部分验证 | 批量检索按授权快照一次读取附件路径索引，保留覆盖、顺序与引用，集成回归 20 项通过 | 派生 ZIP 索引复用待集成，真实工单的批量检索与分析待验收 |
| 27 | 历史问题、Gerrit 及知识证据关联。 | 23–24,26 | Codex | 待实施 | — | — |
| 28 | Android SDK 工作区及 Manifest 版本绑定。 | 24 | Codex | 待实施 | — | — |
| 29 | SDK 源码本地读取与远端检索职责分离。 | 24,28 | Codex | 待实施 | — | — |
| 30 | 编译事件、增量日志及产物校验。 | 17–20,28–29 | Codex / KKAgent `b03de625-8268-456f-b68b-e08b18edc32e` | 部分验证 | 构建日志新增按执行代次约束的原始字节分页，经 `.done` 确认原文完整。摘要和返回页基于同一次读取，隔离构建测试 89 项通过 | 构建事件、产物校验、真实 SDK，以及 SFTP 相同大小与时间戳下的版本证明 |
| 31 | 设备部署及持续调试生命周期复用。 | 11,28,30 | Codex | 待实施 | — | — |
| 32 | 公共诊断四件套复用及重复模型分析清理。 | 23–31 | Codex | 待实施 | — | — |
| 33 | 公共证据缺失、冲突及异常恢复机制。 | 18–25,32 | Codex | 待实施 | — | — |
| 34 | 全仓库重复实现及失效代码清理。 | 08,25–33 | Codex | 待实施 | — | — |
| 35 | CLI、MCP、SDK 结果一致性验收。 | 03–13,25–34 | Codex | 部分验证 | 目标 SDK 端点契约、MCP 出参、CLI 认证回归 | 同一真实服务上的全命令等价验证 |
| 36 | 全部 Agent 身份、权限及审批回归。 | 06,11,22,31 | Codex | 待实施 | — | — |
| 37 | 大型日志及完整源码无损读取验收。 | 16–25,30 | Codex / KKAgent adae562e-a139-4efd-b2d4-7ee15577abca | 部分验证 | 覆盖超过 8 MiB 的真实 Git Blob、多字节及非法 UTF-8、Redmine 原件 HTTP Range | 真实日志、APK、报告、知识文档的跨入口验收 |
| 38 | Redmine 及 SDK 相同任务 A/B 准确性验证。 | 26–33,35–37 | Codex | 待实施 | — | — |
| 39 | Token、缓存、调用次数及耗时实测。 | 14–15,38 | Codex | 待实施 | — | — |
| 40 | 生产服务、实机 Runner 及全量 CI 验收。 | 34–39 | Codex | 部分验证 | 推送基线 `fa1797b7a` 已检查 GitHub CI。Agent 0.22.107 的本地 `agent-check` 及 `agent-sync-check` 已通过，问题分支在独立工作树修复 | 同一最终 HEAD 的完整 CI、真实 Android SDK 和设备、生产部署及 Runner 验收 |

## 执行记录

- 已读取方案全文和仓库指导并固定基线。初始工作区存在用户修改和未跟踪内容，整改提交采用明确文件清单。
- KKAgent 拒绝直接委托到临时工作区，原因是该路径未列入可信工作区。任务 `5ae6768f-4dc2-40c7-bfe8-8881bbc46d3d` 从可信仓库派发，明确限定在基线相同的隔离工作树执行。

- 已根据实际差异确认后从隔离工作树纳入两项交付。最小自检 `5ae6768f-4dc2-40c7-bfe8-8881bbc46d3d` 与 Redmine Range `adae562e-a139-4efd-b2d4-7ee15577abca`。KKAgent 工具默认汇报可信主工作区快照，实际合入依据各隔离工作树的限定路径 Git Diff。
- 第一轮集成回归覆盖 Agent CLI/MCP 245 项及 20 个子测试，覆盖 SDK、Redmine API、SSH 与 API 契约 242 项及 13 个子测试。记录为开发中验证，仍需在最终 HEAD 复跑。
- Android 编译预检在当前环境无 `ANDROID_BUILD_TOP`、`ANDROID_PRODUCT_OUT` 或已声明 SDK 工作区，`repo`、`ninja` 未出现在 PATH。尚无获授权的真实编译目标及变更验证设备。模型 Token 与 A/B 栏保留未实测。

- 架构与 Agent 全量回归第一轮发现两类问题。台账措辞触发生产文档规则，已修正文案。MCP 参数传输测试的旧夹具将现行注册表中的带副作用报告分析模拟为可无人值守执行，已改为读取实际注册表，并使用已登记的只读 APK 源码读取命令验证相同参数与传输围栏。42 项参数测试通过。
- 构建增量日志任务 `005068a8-bce2-4c97-9c8a-1a625effe90e` 已委托到独立工作树，接入现有构建日志、所有权校验和 SSH/SFTP 文件读取。下一轮验收仍需在目标提交上重跑。

- 续接整改：公共 MCP SDK 快速路径只接受已映射的只读参数形状，Controller 请求失败不再静默切换 CLI 重试，显式执行约束继续走 CLI；源码、生成插件和包声明升级至 0.22.108。SDK 字节缓存按实际访问顺序淘汰并拒绝超出总预算的单条记录。报告目录预览标注覆盖，原接口增加按目录元数据摘要续读的分页，未接入 Worker-only 成员。构建日志续读可绑定封存原文 SHA-256，SFTP 完成标记探测失败不再认定为完成。已补对应回归用例和 OpenAPI 契约，未进行本轮实机验收，40 项完整关闭状态保持不变。涉及 04、06、11、18–22、25、30、33、35、37、40。

- 续接整改：CLI 注册表新增明确的 MCP 工具分组和只读 SDK 路由绑定，适配层删除对应独立清单，保留两个 MCP 原生能力及原有权限围栏；包版本 0.22.109。公共证据门禁拒绝缺失声明摘要/版本、重复证据 ID 与部分未命中的显式多 ID 引用；可信版本解析检查同义字段冲突。公共诊断流程保留可持久化的可用证据，恢复时补采集缺失、部分或失败的证据；报告背景批次改为可序列化结构。新增回归并将 SDK 执行边界测试归入已有参数测试模块，保持源码行数门禁。涉及 03–07、11、18、22、32–35；完整关闭状态仍以生产入口和实际测试为准。

- 公共可信证据续接：APK 源码、报告成员、本地封存构建日志复用 foundation.files 的同描述符摘要/字节分页与版本校验，业务层只保留路径、权限及领域错误映射。远端 SFTP 保留弱版本条件下的单次哈希快照；本地构建增加路径与句柄身份核对。补充缓存复用、同大小改写和路径替换回归，涉及 18–22、25、30、33、37，未认定完整关闭。

- 包门禁（48920412653）发现 SDK 快速路径遗漏 `--json` / `--non-interactive` 的既有兼容语义（547 通过、1 失败、4 跳过）；保留公共呈现参数，仍拒绝未知参数，并补充混合位置参数回归。包版本 0.22.110；待同一最终提交复验。

- **2026-12-18 收口补充（`0.22.123`，分支 `audit/ats-workflow-ui-closure-20261214`）**：
  - `agent/gms-remote-test/skill/references/agent-workflows.md` 与 `api-catalog.md` 同步补充 ATS 预检凭据、GSI/Vendor Boot 烧写、Bootloader 围栏约束及运行级系统日志边界；`cli_inventory.py`（源码与生成插件同步）强制 65 个 MCP 工具全部 211 个输入参数声明 JSON Schema 类型与 `description`，并由 `command-registry.json` 单源派生 `tool_commands` 与 `tool_safety`（`safety_metadata()`）；版本同步至 `0.22.123`。
  - 服务端 `features/assistant/executor.py` 与 `tools.py` 已清除全部 17 项历史直连子模块动态引用（`FACADE_PENDING_MODULES = frozenset()`），全量收敛至领域包公开门面（`features.{users,devices,system,apk,gerrit,reports,automation,build,cluster,firmware}`）；同步修复 `route_invocation.py` 门面路由依赖解析及 `test_agent_coverage.py` 目标断言。
  - 高风险写入口边界测试 `features/assistant/tests/test_high_risk_write_boundaries.py`：ActionExecutor 在隔离 ASGI app 上对照真实路由与守卫依赖（human-only 路由对 Agent 令牌 403、提权路由对未提权账号 403、跨 owner 取消拒绝、取消幂等、`CancelledError` 传播、超时统一错误），全部高风险写工具 `api_path` 锚定装配 app 的真实路由表，`burn_firmware` / `burn_gsi` 保持「仅页面」边界。
  - `make agent-sync-check` 校验源码树与生成插件逐字节一致：`plugins/gms-remote-test/scripts/cli/resource-queries.sh` 由 `tools/scripts/agent/sync_package.py` 按 `.sh` 源统一落执行位（0755），与源码 `agent/gms-remote-test/runtime/cli/resource-queries.sh` 保持一致。
  - 本机已安装客户端 `gms-agent doctor --json` 健康（当前宿主已安装运行版本为 `0.22.102`，待重新发布部署 `0.22.123` 后实机客户端复测；真实 SDK/Android 设备链路因缺少物理硬件与远端仓授权维持 `BLOCKED`）。
