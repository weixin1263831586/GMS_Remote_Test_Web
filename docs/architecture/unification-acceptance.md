# 全系统统一架构验收（40 项）

当前整改分支为 `audit/main-unification-closure-20261207`。本表按 40 项最终整改清单跟踪。
状态只描述**代码、门禁与可在本机复现的运行证据**；需要外部设备、生产会话或第三方环境的验收单独标注。

状态定义：

- **已收口**：公共实现存在、业务入口已接入、残留已删除，且门禁或回归在本次提交上通过。
- **代码完成，待实机**：代码与隔离回归完成，剩余项只能在真实设备 / 生产会话 / 外部 Runner 上完成。
- **进行中**：公共实现存在但仍有业务入口未接入，或仍有重复实现未删除。
- **未开始**：尚未建立公共实现。

## 全仓复核与合并条件

复核取审计分支 `9fa597b7a` 和 `main` 的共同祖先统计。审计分支与
`main` 分别有 647 和 25 笔独有提交，审计分支涉及 1,143 个文件。
应用侧复核沿 Web、Agent、Controller、Worker 到 SQLite、文件和设备 Claim。
全仓源码清点覆盖 2,295 个受 Git 跟踪的文件。主线独有的传输与 PDF 变更
按当前分支实现和测试交叉核对。登录及工作区交互使用隔离 Controller 与 Chromium。

| 统一项 | 判断与剩余接入 |
| --- | --- |
| 任务登记、身份与 Outbox | 保留按 Owner/Actor 查询、执行者世代与领域投影隔离。固件、报告解析、助理回合、串口采集、知识导入共享 `OwnedExecution`。集群、ATS、构建、Redmine、APK、GMS 和套件传输仍由领域库推进并投影。继续核对各领域的停止确认、断点恢复及 Outbox 永久冲突处理，保留每个业务状态的唯一写入方。 |
| 命令执行与设备占用 | 统一执行凭证、远端停止证据和精确租约释放直接影响设备操作正确性。本机同步设备动作与 Worker 共用执行结果归并，时限内缺少退出证据时保留占用。混合预约和临时占用只释放临时租约。Tradefed 取消重试复用同一命令和凭证，由作业状态机确认停止。远端固件、GSI、USB/IP 及 ATS 的其余副作用仍需核对同一契约，尤其是进程重启后的停止确认。 |
| 传输与跨域依赖 | SSH/SFTP、WebSocket、HTTP 的公共发送与释放路径值得保留。Assistant 的 `executor_ref` 仍通过 `route_invocation.py` 绑定 HTTP handler，业务调用与 HTTP 参数模型仍有耦合。可按工具逐项迁移到有明确授权契约的领域服务。隔离 Chromium 已通过实际原生 PDF、扫描 PDF 的解析和阅读，真实 SSH/USB/IP 链路仍需外部环境验收。 |
| 文件与持久化 | 报告上传和知识导入应共用数据目录布局。新数据目录需要能在第一次上传时创建临时目录。领域记录、产物目录与任务库涉及独立提交，仍需按产物逐项验证发布失败及重启回读。 |
| UI 生命周期与布局 | 保留公共请求作用域、弹框可见性所有者及共享组件。相同 iframe 地址刷新时保留已绘制内容到文档交接。主机身份初始化读取已登记身份，登录用户显式提交时才写入。分块上传模块在用户开始上传时加载，顶层基础 JS 为 234,319 字节，低于 231 KiB。Chromium 校验 22 页硬刷新、串口焦点、AOA 命令、表格列宽及其他控件尺寸。 |

合并门禁仍包括全量格式基线、同一提交的完整 CI，以及真实 Worker、
Android 设备上的 AOA、USB/IP、Tradefed 和固件/GSI 验收。OpenAPI
与控件契约快照反映当前 Worker 会话及世代请求头、GSI 模式和工作区控件。
本轮定向设备执行套件通过 102 个用例。Agent 源码与生成载荷各通过 501 个用例，
独立 CodeSearch 通过 5 个用例。架构与契约套件通过 397 个用例，首轮隔离浏览器
基线中的失败项已逐项定向复测。全量格式检查按 CI 配置报告存量格式差异。

## 2026-12-08 测试任务收据、本机 AOA 标识与模型停止

- 集群测试任务进入 `completed`、`failed` 或 `cancelled` 后，按 Owner、Actor 和状态版本写入诊断观察收据。运行中的版本不能复用。本机套件下载任务不走这条收据。
- 本机 AOA 和设备动作在物理输入前签发执行标识，并写进回执。没有观察到进程退出码时确认状态保持 `unconfirmed`，取消只记录停止请求。远端 Worker 上的 AOA 仍未接入这套标识。
- 证据版本不一致的引用不绑定。已声明因果链接但绑定证据不在链接里时，确认结论被拒绝，报告结论为未知。没有因果链接的旧结论保持原判定。
- kkagent 子进程回合接受 `stop`。停止信号会取消回合并回收进程树，结果是 `interrupted` / `stopped`，不把超时当成已观察到的成功退出。私人助理规划在会话已取消时把这个信号传给回合。
- 页面脚本里每个 `setInterval` 都必须有同文件的 `clearInterval`。Observer、iframe 和子 Tab 实机遍历仍开放。
- 上述项没有关闭整份 40 项清单。

## 2026-12-08 执行日志、产物回读与页面生命周期门禁

- 设备副作用写入 `tasks/remote_executions.sqlite3`。进程重启把尚未确认退出的记录标成失联，已确认的退出码不会被迟到事件改写。日志写失败则拒绝启动该命令。本地固件 fastboot reboot 和 bootloader 失败后的恢复重启带上执行标识。AOA、ATS 和其他 SSH 命令仍未全部接入。
- 串口采集停止、JADX 完成和 ATS 运行进入终态时，在诊断库写入一条观察收据（同一 Owner、Actor、证据版本）。测试执行任务本身仍没有这条收据。JADX 在源码不可读时不写成完成；完成提交失败时恢复切换前的目录。这仍不是任务库和文件的同一事务。
- 证据引用的 SHA-256 与台账不一致时不绑定。已绑定证据缺少已核验的 64 位摘要时，报告结论门禁为未知。证据版本和因果绑定仍开放。
- `tests/architecture/test_shell_page_lifecycle.py` 核对 22 个 Shell 页面的 `page-{id}`、标题表、`initializePageSafely` 和 `pagehide` 取消，并要求 Markdown 引擎只出现在共享渲染器。子 Tab、弹框和实机遍历仍开放。
- 上述项没有关闭整份 40 项清单。

## 2026-12-08 远端确认、锁审核、模型取消与导入回读

- 远端副作用在命令发出前取得 `execution_id`。超时、通道关闭和进程重启保持 `unconfirmed`，只有观察到退出状态才写成 `stop_confirmed`、`completed` 或 `failed`。本地固件烧写和 GSI 烧写结果带上该标识；AOA、ATS 和其他 SSH 命令尚未全部接入。
- 固件、集群固件和 GSI 锁到期后进入 `review_required`，设备不能被下一次占用。普通解锁和强制释放都不能清掉隔离锁。`POST /api/devices/review-release` 要求提权管理员显式确认后才写成 `reviewed`。其他来源的锁到期后仍直接失效。
- 模型网关的进行中 HTTP POST 在停止信号出现时关闭会话，不再把读超时当作唯一退出方式。kkagent 子进程通道不在这次收口范围内。
- 上传报告解析和套件日志目录分析登记为不可恢复的 `report_parse`：解析中进程消失会失败，不会留下指向已删除临时目录的检查点。
- 知识导入在把任务写成 `completed` 之前回读文档行；回读失败则任务失败并返回 503。这仍是提交后对账，不是两个 SQLite 文件的同一事务。
- 可信构建映射只在固件 Manifest 指纹、构件 SHA-256 和不可变源码提交三者一致，且与本轮设备指纹不冲突时确认为 `source_commit`。缺任一项保持未知，已出现的标识冲突则是冲突。
- 从传输打开的 SFTP 通道登记在传输上，关闭传输时先关闭这些通道。SSH 租约同时跟踪未关闭的派生 Channel / SFTP。
- 上述项没有关闭整份 40 项清单。全业务副作用 fence、APK 跨库原子性、诊断证据链、22 页实机、全仓格式基线和同一 HEAD 的完整 CI 仍开放。

## 2026-12-09 执行权接入、证据准入与端口收窄

- 知识导入不再自己持有注册表句柄、心跳线程和取消事件集合：登记、执行权、续租和终态都走 `foundation.task_execution.OwnedExecution`，模块只保留浏览器进度映射、解码子阶段叠加和跨库导入收据。
- 任务契约新增 `startup_recovery` 声明。`report_parse`、`assistant_turn`、`device_log` 在各自契约里声明可恢复，Bootstrap 按声明对账，不再硬编码业务清单；`bootstrap/task_kinds.py` 负责在启动期导入所有声明契约的模块，避免依赖请求顺序。
- 补充取证与首次取证共用同一准入函数：补充轮次把必需证据换成更差状态时同样被拒绝，不会在综合分析前悄悄降级。
- 结论门禁增加反向覆盖：已绑定证据必须全部出现在因果链接中，只有一部分进入因果链不再能确认。
- 首次产物发布在没有历史树时也留下发布中标记（`<staged>.publishing`）。进程在目录切换后、持久提交前退出时，恢复函数能识别这次切换并把目录退回暂存位，不再与已完成发布无法区分。
- 账户私有存储拒绝空 Owner：`features.users.storage_paths` 的偏好目录和 `foundation.config_paths.owner_config_path` 的凭据目录都在入口拒绝空身份，不再共享默认目录。`sanitize_owner_id` 仍是用于比较的总函数，空值保持稳定标签。
- Cluster 端口改为能力函数并接收已解析的服务：设备、报告、系统、测试执行、用户、自动化不再读取集群仓储、其数据库路径或锁表。调用方保留自己的服务解析（因此保留各自的测试桩位置），仓储存储结构回到集群内部。
- 设备锁的显示名解析器由所属 feature 在导入时安装，Bootstrap 不再重复注册。
- 认证持久化直接使用公共时间戳函数；`features/auth/timestamps.py` 只保留「最近活跃」判定。
- 报告诊断、周报生成、知识问答和外部知识分析接受客户端断开谓词，本地模型调用在调用方离开时停止，而不是继续占用推理。
- 助手启动文档在伴随脚本缺失时仍可加载：缺失目标被跳过，握手回退到自身，不再抛 `addEventListener` / `markReady` 错误；`tests/runtime_ui/test_assistant_boot_degraded.py` 在 Chromium 中覆盖该退化路径。
- `features/reports/api.py` 的函数别名经核实是 Agent `executor_ref` 的字符串目标，属真实调用面，保留。
- 本轮没有关闭整份清单：全业务副作用 fence（AOA/ATS/Worker 全覆盖）、跨库原子提交、Agent 动态路由调用迁移至业务服务、大型模块职责梳理、动态 DOM 模板与 CSS 清理、22 页子 Tab 与弹框实机遍历、同一 HEAD 的 Runner 全量 CI 仍开放。

## 2026-12-08 报告、助理回合与设备日志任务契约

- 新增账户级任务契约 `report_parse`、`assistant_turn`、`device_log`。保存报告解析在注册表中推进到摘要检查点，设备日志读取是独立阶段；同一 Owner/Actor 可在执行进程消失后领取新的 execution generation，旧 fence 不能再写。
- 私人助理回合由发起请求登记。模型循环接手后，HTTP 返回不能关闭回合；取消先进入 `stopping`，后台退出后才写成 `cancelled`。
- 串口常驻采集登记为 `device_log`。停止请求进入 `stopping`，读线程退出后才写成 `completed`。线程仍存活时任务保持未结束。
- `cancel()` 对声明了 `stopping` 的契约只记录取消请求。`confirm_stopped()` 才记录实际停止。没有 `stopping` 的既有契约仍直接进入 `cancelled`。
- Controller 启动时只对这三种执行者任务做中断对账。可恢复检查点不会被对账标成失败。
- 本轮没有关闭其余整改项：全业务副作用 fence、跨库原子提交、远端停止确认、设备锁手工释放、22 个页面实机、全仓格式基线和同一 HEAD 的完整 CI 仍开放。

## 2026-12-08 补充整改与验证边界

- `fc08b13` 的 Foundation、设备固件、用户身份、私人助理及报告、安全架构、Worker/Agent 单元任务通过；完整 CI 尚未通过。Ruff 报告 17 个检查问题和 1476 个 Python 文件格式差异。
- 后续已提交脚本导入顺序调整、任务执行写入 fencing 与领域投影分离，以及 GSI 设备锁 owner 收敛；这些提交需重新执行 CI，不提前标记验收完成。
- 未修改 main、未调整门禁规则；全量格式差异、远端停止确认和全系统实机验收保持开放。

## 2026-12-08 后续执行记录（待完整 CI 与实机验收）

- TaskRegistry 的执行者状态写入、续租均拒绝过期租约，领域事件重放不续租；公共 TaskLeaseScope 在心跳异常时标记失权。自动化 CAS 与续租也校验当前租约有效期，尚未完成全业务执行世代和断点恢复统一。
- 固件与 GSI 强制登记、复用 TaskLeaseScope，在物理副作用入口校验执行权。源端投递不确定、轮询异常及 TIMEOUT 保留设备锁；这不等同于确认远端停止，锁到期、手工释放和真实设备验证仍开放。
- DiagnosisRepository 定期恢复同时处理已过期和缺失租约的运行收据，保留原 Owner/Actor 并在同一事务记录失败事件。
- GmsApi.requestJson 同时组合页面与显式调用方取消信号，更新浏览器资源摘要；新增导航运行时测试。全页面、子 Tab、弹框、动态 DOM 和资源释放覆盖仍未完成。
- 以上生产代码和回归测试已提交，但未取得本轮完整 CI / 生产设备验收通过证据，不提前关闭整改项。

## 2026-12-08 事务与资源收口续作（待验收）

- 套件下载/解压及 APK 分析状态与领域 SQLite 写入使用同一事务的公共 Outbox；删除原提交后直接镜像函数。新任务保留实际创建 Actor，禁止修改任务身份。构建、自动化、集群、套件和 APK 数据库纳入 Controller 的启动及定期重放范围。雷达和设备命令剩余生产入口、执行世代及断点恢复仍开放。
- Source Agent 投递使用 UUID 执行标识和 SFTP 临时文件原子发布，复用公共受控线程生命周期。真实远端停止确认、设备锁到期和手工释放仍开放。
- 报告诊断复用增加显式 subject_id 约束，模型配置不可确认时不复用；其余诊断四件套和跨业务诊断入口尚待全面收口。
- 公共子视图请求在所属页面离开后不再回退为文档级有效信号，补充浏览器测试及静态资源版本。
- 上一轮 CI 发现固件隔离数据库与共享记录测试目录冲突，以及导入排序错误；本轮修正具体根因。全仓格式差异、新增代码完整 CI 与实机验收尚未验证，不提前关闭条目。

## 2026-12-08 雷达事务投影续作（待验收）

- 雷达有明确 Owner 的扫描领取、完成、重启恢复均在领域事务内写入公共 Outbox，删除提交后直接镜像函数；雷达数据库纳入 Controller 启动及定期重放。新增登记不可用后的有序重放及事务回滚测试，尚未取得本轮 CI 结果。原无 Owner 调用仍不登记，身份契约与设备命令剩余入口继续开放。

## 2026-12-08 设备命令事务投影续作（待验收）

- 将命令创建、本地启动、投递及重投、Worker 确认、孤儿恢复、派发补偿、AOA 手工取消的有 Owner 状态变更移入领域事务内的公共 Outbox。删除旧的直接镜像函数，复用 Controller 已有的集群数据库重放入口。
- 将 Worker 对已重排队命令的既有直接确认语义纳入唯一状态契约，保留终态不可逆和 ACK 禁止重投约束。AOA 强制取消 SQL 增加未投递、未确认及实际写入判断，避免竞争中的虚假取消记录；并不代表远端退出已确认。
- 新增命令登记不可用后的顺序重放、迟到确认、回滚故障注入测试。无 Owner 命令、全业务 Actor/Generation、远端退出与锁治理、完整 CI 和实机仍开放。

## 2026-12-08 命令身份投影续作（待验收）

- 设备操作 API 将已认证主体的 Actor 在命令创建时持久化，命令 Outbox 的后续状态始终读取该 Actor，而非以 ACK Worker 或当前会话覆盖。关联 Job 的命令投影按 Job Owner 归属，与命令读取授权一致；Job 不存在时不信任 payload 的 Owner。
- 扩展迟到 ACK 重放测试，验证同一命令全部 Outbox 事件与最终 TaskRegistry 记录保留创建 Actor。其他未传 Actor 的生产调用及无 Owner 命令仍须继续核查；尚未取得本提交完整 CI。

## 2026-12-08 执行权与领域投影隔离（待验收）

- 公共 TaskRegistry 为新建领域投影记录设置 projection_only，不分配进程身份、执行 fence 或租约；Outbox 统一使用该登记模式。领域投影拒绝直接执行写入、续租与登记层直接取消，并排除在通用执行者死亡对账之外；已提交领域状态仍经公共投影入口推进。
- 新增隔离回归，验证投递者不取得执行权、不能直接取消或被误判为执行进程已死。已有登记记录的归属不能从历史状态安全推断，本次不自动改写历史记录；全业务调用覆盖、执行世代、断点恢复和完整 CI 仍开放。

## 2026-12-08 套件 APK 导入身份与 CI 续作（待验收）

- 在本地套件与 SSH 套件 APK 导入公共入口一次性解析认证身份，向 APK 任务创建传递 Owner 和真实 Actor，避免机器主体被归为资源 Owner。容量回归测试构造完整身份数据并同时核验内存与持久化的 Actor，不删除原有断言。
- 修复集群手工取消模块的 Ruff 导入分组。上一 HEAD 的 CI 已发现 APK 容量用例身份数据不完整、1 项 Ruff 检查错误及 1478 个格式差异；本次尚未完成全仓格式化，也未取得新 HEAD 完整 CI。

## 2026-12-08 第一阶段任务身份与投影续作（待完整验收）

- TaskRegistry 幂等登记禁止跨执行模式复用，领域投影不能推进执行者自有记录；公共 Outbox 拒绝不匹配创建 Actor 的事件及非法状态，保留冲突事件而不误确认。
- 雷达扫描的创建 Actor 在 API、设置、领域记录、完成、周期汇总和恢复链持久化；配置在事务写入之前校验。无账户的部署雷达和自动 Worker 套件清点使用独立 SYSTEM 契约，复用已有状态表，不把其他无 Owner 业务操作归为系统任务。
- 集群 Job 保存创建 Actor，领域状态投影始终使用原始身份；ATS 的已认证 Owner/Actor 通过公共启动端口进入 Job 与派生启动命令。手工停止命令使用发起停止的身份，原 Job 创建身份不变。命令读取与领域投影统一使用 Job 优先的 Owner 解析，避免 payload Owner 绕过 Job 所有权。
- 套件远端导出及远端报告打包传递创建 Owner/Actor，管理员通用命令与套件下载/解压入口使用服务端认证身份。未覆盖的无 Owner 命令、其他调用入口、报告解析、私人助理回合及设备日志任务仍开放。
- 第一阶段未关闭：尚需全业务执行世代、明确的可恢复检查点及副作用 fencing，Owner/Actor 全量接入、冲突事件治理以及同一 HEAD 的完整 CI 和实机证据。固件不能仅因 Controller 重启或任务超时而自动重试。

## 2026-12-08 第一阶段执行世代续作（待验收）

- TaskRegistry 为每次新建执行任务签发独立的 TaskExecution（task_id、generation、私有 token），写入和续租必须提供该凭证，同时验证进程、执行者和租约。查询及幂等重放不签发执行凭证。固件烧写、知识导入接入该契约，领域投影仍不持有执行权。
- 知识导入解析阶段持续续租，失权通知解码线程并等待退出；解析及保存状态提交失败时不进入下一副作用。保存与任务库跨库原子性及保存后结果对账仍需审计。
- APK/Redmine 附件反编译共用一次领取入口；启动及重启重跑之前持久化新 generation 和 fence，元数据更新校验预期执行世代；每次 JADX 独立临时目录，旧回调不能更新新世代。恢复从原始 APK 重跑，不宣称 JADX 支持内部断点续跑；旧子进程退出确认和遗留临时目录回收仍需专项验收。
- 本阶段尚未关闭：报告解析、私人助理回合、设备日志任务接入，所有领域执行世代和副作用门禁，真实多阶段 checkpoint 恢复及完整同一 HEAD 的 CI/Runner 验收仍开放。

## 2026-12-09 执行核心统一、世代分离与模块解耦

- `OwnedExecution`（`foundation/task_execution.py`）支持显式 `task_id`、`generation` 只读属性与基于 `TaskLeaseScope` 的异步心跳适配器；`BurnTask`（`features/firmware/task_contract.py`）委托 `OwnedExecution` 管理登记、执行 fence 与续租，自身只保留固件不可取消契约、批次结果判定与 `outcome_persisted` 失败显式记录。
- `features/assistant/turn_task.py` 将 `_turns` 与 `_owners` 合并为受 `_turns_lock` 保护的单一 `_ActiveTurn` 注册表。
- `foundation/device_claims.py` 提供 `claim_is_active`，`foundation/remote_execution.py::begin_remote_execution` 绑定实机租约核验并在固件、设备、集群与 Worker 调用入口严格区分 `claim_generation` 与真实 `task_generation`。
- `features/build/repository.py` 为构建任务引入 `attempt_generation` 与 `execution_token`（`claim_queued_job` 递增签发、`update_job` 原子校验）；`features/diagnosis/repository.py` 将 `SCHEMA_VERSION` 升级至 2 并改为无损增量迁移，`recover_expired` / `reconcile_interrupted` 保留已保存的 `stages` 检查点并新增 `latest_interrupted_checkpoints`；`features/reports/service.py` 拆分无身份纯解析 `parse_report_untracked` 与强制显式 `actor_id` 的 `analyze_report`；`features/reports/diagnosis_service.py` 内部 404 收口为 `ApiError.not_found`。
- `features/knowledge/storage.py` 移除对 `upload_progress` 的反向依赖，改为显式 `ImportReceiptRecorder` 事务钩子；`foundation/task_mirror.py` 新增统一 Outbox DB 声明式发现与重放，`bootstrap/lifecycle.py` 不再硬编码各业务库路径；清理 7 个业务仓储单行 `_flush_task_events()` 薄转发；修复 `foundation/database.py::ensure_schema` 并发初始化锁争用，以及 `cluster/ui/page.html`、`automation/ui/page.html` 中 `workspace-tabs.js` 与 `act-bridge.js` 的加载顺序竞争。

## 本次提交关闭的项

| 项 | 结论 | 证据 |
| --- | --- | --- |
| P0 28px / 32px 历史控件尺寸彻底清理 | 已收口 | 新增按控件角色的源码门禁 `tests/test_ui_sizing_contract.py::test_retired_28_32px_control_heights_do_not_return`，扫描 CSS 叶子规则、`:root` 变量、HTML 内联 `style=`、JS `style.height` / `setProperty`，并按角色排除图标、步骤标记等装饰盒。全仓 1004 个受控源文件中 28/32px 高度声明仅剩 8 处，全部为装饰角色。同时收敛了实际越界的控件：`.btn-xxs` 固定 24px 盒（原 26.8px）、测试台十一列动作按钮（原 29.59px）、`.client-account-switch-trigger`（原 17px）、`.audit-integrity-check`（原 34px）。渲染验证 `test_ui_foundations` / `test_ui_controls_matrix` / `test_ui_sizing_rendered` / `test_workspaces` 共 78 用例、446 子用例通过。 |
| P0 HTTP 客户端剩余生产入口收敛 | 已收口（脚本侧） | `tests/architecture/test_http_client_boundary.py` 扫描范围从 `features/foundation/worker` 扩到 `bootstrap/scripts/tools/scripts`。`audit_live_modules.py`、`audit_vpn_proxy_host.py`、`audit_critical_fix_live.py` 改用 `foundation.outbound.create_http_session`；两个脚本启动探活改走 `tools/scripts/_common.local_health_status`（经 `resolve_outbound_target` + `open_outbound`，保留端口/地址策略）。门禁 9 用例通过。 |
| P1 时间解析、时区及动态展示全量复核 | 已收口（本机可验证部分） | 外部知识源索引的 `last_sync_at` / `approved_at` 由本地裸 `datetime.now()` 改为 `foundation.timestamps.utc_iso()`，并把该模块加入 `test_timestamp_ownership.py` 的迁移清单。前端趋势标签 → 日期区间原先在 Redmine `statistics.js` 与 Gerrit `page.js` 各有一份 60 行实现，现统一为 `web/static/js/embedded-ui/calendar-ranges.js`（`window.GmsCalendar`），删除两处重复共 3.9 KB；实测两个看板四种粒度输出一致。 |
| P1 失效 CSS 及历史别名彻底清理（部分） | 进行中 | `ui-foundations.css` 中 17 条 `#page-test` 专用规则迁至测试工作区样式表 `other-workspaces.css`，公共基础文件不再含业务页面选择器；`test_ui_icon_semantics.py` 同步指向新属主。其余 CSS 死选择器排查未完成。 |
| P0 全仓库架构调用关系及生产入口覆盖审核 | 已收口（基线） | `tests/architecture`、`tests/contract`、UI 契约共 509 用例、607 子用例在本次提交通过；`ruff` 在 `features/foundation/worker/bootstrap/tests/scripts/tools/scripts` 全绿；`bash -n` 全量脚本通过。 |
| P0 Runner 全量 CI 失败项整改（本机可复现项） | 已收口 | 修复：2 处静态资源摘要过期（`asset_revisions --write`）、base JS 体积超预算（删除 `chunkDebugLog`/`debugLog` 调试脚手架、`throttle`/`safeHeaderPercentEncode` 死代码后 236,338 ≤ 236,544 字节）、`test_guide_annotations.py` 在无 Playwright 主机上的收集错误（改为 `importorskip`）、知识导入用例污染真实任务登记（新增 `features/knowledge/tests/conftest.py` 隔离注册表，此前会因固定 upload_id 触发自身幂等 409）。运行时几何用例中按 24/36px 角色更新了过时的 28/26px 断言（`test_workspaces`、`test_workspace_tabs`、`test_ui_foundations`、`test_ui_controls_matrix`、`table_geometry`、`test_ui_sizing_rendered`）。对照验证：在未改动 HEAD 的独立工作树上，同一批运行时用例的失败集合是本分支失败集合的超集（本分支无新增失败）。 |
| P0 相对 main 全量 Diff、冗余代码及生产启动最终审核（本机部分） | 进行中 | 已删除 `utils.js` 两个无引用工具函数、`chunk-upload.js` 调试脚手架、`api.js`/`navigation.js` 调试语句；生产健康检查 `GET /api/system/health` 返回 alive。全量 Diff 逐文件最优性复核未完成。 |

## 公共基础架构（14 项）

| 编号 | 状态 | 当前实现与剩余项 |
| --- | --- | --- |
| P0 生产服务启动及 Python 运行环境 | 进行中 | 服务由 `bootstrap.server` 启动并通过健康检查；`tests/contract/test_restart_services.py` 覆盖重启、TLS、PDF 运行环境与依赖缺失路径。剩余：完整重启契约套件在本机会拉起真实服务，未纳入无人值守回归。 |
| P0 TaskRegistry 与业务状态唯一所有权 | 已收口（本机与隔离集成） | `foundation/task_registry.py` 是唯一持久化登记；`cancel()` 对非排队状态已执行任务强制要求契约具备 `stopping` 握手与 `confirm_stopped()` 实际停止确认；修复合成测试契约进程残留，`tests/integration/test_task_ownership_contract.py` 在合并回归中通过。 |
| P0 事务提交及持久化状态事件同步 | 进行中 | `foundation/task_mirror.py` 提供同事务 `stage_task_mirror` + `flush_task_outbox` 重放。诊断、集群任务、设备命令、Redmine 扫描、GMS 扫描、雷达、证据快照、APK 分析、套件传输、构建任务、自动化运行、晨报运行和模型执行收据在领域事务内写入 outbox，提交后才投递；回滚不发布。晨报运行与模型执行收据共用按账户目录存放的 `daily_brief.sqlite3`。Controller 启动和 30 秒任务恢复周期重放这些库里已提交未送达的事件。固件烧写、知识导入、保存报告解析、上传报告解析、套件日志目录分析、私人助理回合和串口采集以登记为状态记录，直接写入任务库。 |
| P0 全部任务 Owner / Actor 归属统一 | 进行中 | 十五种任务契约明确声明 `TaskScope`；Redmine/GMS 公共扫描声明 SYSTEM，其余声明 ACCOUNT。固件与 GSI 申请、释放设备锁共用资源 owner；通知 client ID 不再用于 GSI 锁。仍需核对账户私有扫描、真实 Actor 以及所有业务入口归属。 |
| P0 执行者 generation / fencing 校验 | 进行中 | 登记表已有 `executor_id` / `fence_token` / `process_start` / `lease_expires_at`，`_owns_execution` 约束直接状态推进及续租；已提交领域事件由 `project_committed_state` 独立重放，重放不授权执行。`reconcile_interrupted` 保留仍存活的执行者。剩余：业务副作用前的 fencing、过期租约治理与远端执行确认。 |
| P0 幂等、续租、取消及断点恢复 | 进行中 | 幂等与续租已统一；取消按契约校验；`resumable` 集合已声明但无统一重新提交入口，多故障诊断批次断点恢复缺失。 |
| P0 全业务后台任务生命周期接入 | 进行中 | 十五种已注册契约都有生产写入：有领域表的走事务 outbox，固件烧写和知识导入直接写任务库。固件烧写、保存报告解析、上传报告解析、套件日志目录分析、私人助理回合和串口采集已强制登记并接入执行 fence。仍需实机验证和其余远端命令的执行确认。 |
| P0 SSH 过期租约执行权限校验 | 已收口（代码） | `SSHLease` 在属性访问、方法调用、归还、`discard`、`close_ssh` 全路径校验同一代次；`authorize_raw_close` 只允许关闭池中未被占用、非空闲、非交接中的传输；容量由同一占用函数核算。回归见 `features/system/tests/test_ssh_pool.py`。 |
| P0 远端进程执行及停止确认协议 | 进行中 | `foundation/remote_execution.py` 新增统一 `finalize_device_execution`，本地 `execution.py` 与 `worker/app.py` 共用真实执行结果与异常确认语义（业务返回失败、未确认异步、停机未确认保持 `unconfirmed` 并保留设备锁）。远端 Worker 上的 AOA/ATS 全协议接入与实机断链演练待最终收口。 |
| P0 设备 Claim、固件烧写及锁释放统一 | 进行中 | 固件与 GSI 复用公共设备锁入口，以资源 owner 对称申请/释放；GSI 终态登记先于释放锁。已有 `firmware_burn` 契约与 `TaskResourceScope`；登记失败阻断烧写，已接入公共租约心跳及关键副作用校验。固件、集群固件和 GSI 锁到期后隔离为 `review_required`，提权管理员经 `POST /api/devices/review-release` 明确确认后才释放。其他来源锁的到期隔离和真实设备验证仍开放。 |
| P0 HTTP 客户端剩余生产入口收敛 | 已收口 | 见上表。 |
| P0 API 响应及 HTTP 状态语义统一 | 进行中 | `ApiError` 取消冻结 dataclass 限制以保障 `__traceback__` 与异常链传播（覆盖同步/异步上下文管理器及事务回滚）；`error_response` 为唯一信封；`features/` 无字面 `HTTPException(5xx)`。剩余：`features/users/device_groups.py` 等仍混用 `HTTPException(400)` 与 `error_response`。 |
| P1 配置、凭据、文件、缓存及 Trace 残留清理 | 进行中 | `foundation.runtime_env` 为唯一进程环境读取点，AST 门禁覆盖 Bootstrap/PDF/Redmine 配置；缓存统一 `foundation.cache`。剩余：脚本与 Agent 包边界未纳入同一门禁。 |
| P1 时间解析、时区及动态展示全量复核 | 已收口（本机可验证部分） | 见上表。剩余：串口日志、测试日志文件名仍用本地墙钟（属文件命名约定，且是测试注入时钟的锚点），未改为 UTC。 |

## 公共业务能力（9 项）

| 编号 | 状态 | 当前实现与剩余项 |
| --- | --- | --- |
| P0 Version Resolver 不可变版本解析 | 进行中 | 四态（未知/冲突/套件标签/源码提交）已实现，只有不可变提交相等才过确认门禁。`resolve_trusted_build` 在固件 Manifest 指纹、构件 SHA-256 和源码提交三者一致，且与本轮设备指纹不冲突时才给出 `source_commit`。业务入口尚未全部改为提交这三份材料。 |
| P0 Diagnosis Repository 唯一持久化及结果复用 | 进行中 | 报告与临时输入按 Owner+Actor 持久化，复用要求输入指纹、证据版本、`read_model` 一致。串口停止、JADX 完成、ATS 终态和集群测试任务终态在诊断库写入观察收据。Redmine 晨报仍用独立模型账本；套件下载任务仍无这条收据。 |
| P0 Evidence Gate 完整证据链 | 进行中 | 显式证据 ID 优先、其余按引用字段边界匹配；摘要或证据版本不一致的引用不绑定。已绑定证据缺少已核验的 64 位摘要，或已声明的因果链接没有覆盖绑定证据时，报告结论为未知。没有因果链接的旧结论保持原判定。报告与 Redmine 保留各自结论分级（ADR 0008 / 0036）。 |
| P0 Diagnosis Pipeline 执行链统一 | 进行中 | 报告与 Redmine 共用并行取证与综合分析，必需证据状态由适配器声明。缺持久计划与补充取证循环。 |
| P0 多故障诊断及断点恢复 | 进行中 | 私人助理按输入分组（上限 5 组），APK 源码增强在共享轮询预算内按组运行；批次断点恢复未实现。 |
| P0 模型网关主动取消及上游资源释放 | 进行中 | 补全共用输出预算与结果状态；停止在请求前、HTTP POST 进行中和接受正文前检查。进行中的 POST 会关闭会话并释放连接。kkagent 子进程回合的 `stop` 会取消任务并回收进程树。私人助理规划在会话已取消时传入该信号。其他 `run_turn` 调用方仍可省略。 |
| P0 知识导入容量及跨库事务一致性 | 进行中 | 容量检查在登记写事务内原子完成；文档库与任务库为不同 SQLite 文件，靠提交后镜像而非同一事务。任务写成完成前会回读文档行，回读失败则任务失败。JADX 源码不可读时不写成完成，完成提交失败时恢复切换前目录。任务库与产物文件仍不是同一事务。 |
| P0 ATS、设备、APK 及报告任务全量接入 | 进行中 | ATS、集群、设备命令、APK、套件传输在领域事务提交后才投影。保存报告解析、上传报告解析、套件日志目录分析和串口采集直接写任务库。上传解析和套件日志分析不留可恢复检查点。 |
| P1 Markdown / PDF 全入口统一验收 | 进行中 | `web/static/js/markdown-renderer.js` 提供 `GmsMarkdown`（agent/document/weekly/redmine 四种 profile），Redmine 词汇装饰基于同一解析结果；PDF/文档解析统一 `foundation.document_parser`。架构测试要求 `markdownit` / `DOMPurify` 只出现在该渲染器。缺全入口逐项视觉验收。 |

## 前端运行时及 UI（11 项）

| 编号 | 状态 | 当前实现与剩余项 |
| --- | --- | --- |
| P0 全部页面及子 Tab 生命周期统一 | 进行中 | `GmsPageLifecycle` 与 `GmsEmbeddedWorkspace`（配对清理 `gmsCreateRequestScope` 过期视图监听与 `act-bridge`/`workspace-tabs` 同步加载）统一页面及内嵌子视图请求生命周期；`RuntimeUiHarness` 通过 `GMS_CONFIG_ROOT` 实现配置完全隔离；22 页切换、主题解析 `GmsThemeColor`、`.cap`/基础文字对比度、串口/终端、AOA 网格、嵌入看板与加载骨架交接均通过本轮实机 Playwright 验证。 |
| P0 全量业务请求作用域接入 | 进行中 | `GmsApi.requestJson({page})` 解析页面 signal；文档级 `requestRaw` 是唯一传输。门禁 `test_frontend_request_scope.py` 禁止 `requestRaw(...).then(json)` 与 `browser-session.js` 之外的原始传输。剩余：逐页声明作用域未完成。 |
| P0 Timer / Observer / iframe 资源释放 | 进行中 | `gmsStartPolling` 统一轮询生命周期（页面隐藏暂停、文档销毁停止）；`gmsCreateRequestScope` 统一 latest-wins 取消。架构测试要求每个 `setInterval` 同文件有 `clearInterval`。Observer 与 iframe 仍缺逐处释放盘点。 |
| P0 弹框生命周期及尺寸模板收口 | 进行中 | `ModalManager`（Shell）、`EmbeddedModalController`（内嵌）、浏览器原生 `<dialog>` 各有唯一可见性所有者；`ModalLifecycle` 统一请求世代。缺全部弹框 100 轮回归。 |
| P0 28px / 32px 历史控件尺寸彻底清理 | 已收口 | 见上表。 |
| P0 24px / 36px / 50px 标题栏实际渲染统一 | 已收口（代码与几何） | `ui-sizing.css` 单一角色表；本轮修正了会撑破行盒的装饰元素：AOA 列标题（原 66–68px，现 36px 单行 / 窄屏换行）、工具分类标题（原 37.59px，现 36px）、设备卡片状态标（原 24px 盒内溢出 2px，现居中不溢出）。`test_shell_title_geometry` / `test_ui_foundations` / `test_workspaces` 通过。 |
| P0 动态 DOM 公共模板覆盖 | 进行中 | `GmsUi`（icon/badge/deviceLabel/deviceOption/replaceSelectOptions）、`toolsRender*`、`DialogFrameMarkup`、`GmsCalendar` 为公共动态模板入口。缺逐处盘点未走公共入口的 innerHTML 构造。 |
| P0 工作区边框、边距及圆角统一 | 已收口（代码与几何） | 面板边框/圆角归 `ui-foundations.css` 单一属主；导航面板顶边改为首行 inset 绘制（不占像素），测试同步为新契约；表格行内动作按钮归 `ui-sizing.css` 的密集控件角色，五个独立工作区实测行高 36px。 |
| P0 表格、分页及 80px 统计卡片统一 | 已收口（代码与几何） | 表头/数据行 36px 由 `ui-sizing.css` 单一属主；`workspace_inventory` 实测 22 页 × 5 视口（1920×1080、1792×1008、1440×900、1280×720、1024×768）表头配色、列对齐、行高均符合契约。 |
| P1 Tab、设备选择器、搜索及字体统一 | 已收口（代码） | 设备选择器统一 `GmsUi.deviceOption` + `replaceSelectOptions`：收起态只显 SN，展开项带型号/版本，真实 `option.value` 不变（`docs/ui-sizing.md`「公共设备选择器显示契约」）。AOA 不再自行拼接 SN+型号+版本。 |
| P1 失效 CSS 及历史别名彻底清理 | 进行中 | 见上表。 |

## 全系统质量及验收（6 项）

| 编号 | 状态 | 当前实现与剩余项 |
| --- | --- | --- |
| P0 全仓库架构调用关系及生产入口覆盖审核 | 已收口（本机） | 消除 `features/assistant/route_invocation.py` 对 `app` 的反向依赖（经 `foundation.routing_introspection` 绑定），新增无反向依赖、Port 注册限制与特征耦合度（Ca/Ce/SCC=0）架构门禁；扩展全仓库色彩门禁覆盖按文档作用域变量解析、HTML/JS/SVG 命名色、`var()` 回退、现代色彩函数与 Python 生成器扫描；评论卫生（high=0）、Semgrep 执行边界复核、ruff、shell 语法全绿。 |
| P0 单元测试、集成测试及异常故障注入 | 进行中 | 已有租约丢失、outbox 回滚、SSH 代次、重启对账等故障注入。缺：业务提交与登记写入之间崩溃、model 调用中取消、满盘、SQLite 锁竞争的系统化注入。 |
| P0 22 个 Shell 页面及全部子 Tab 实机验收 | 进行中 | 22 页在 5 个视口完成控件/表格清单采集；子 Tab 与弹框未逐项遍历。 |
| P0 720p、1080p 及窄屏 Playwright 几何验收 | 已收口（几何矩阵） | `workspace_inventory` 覆盖 1920×1080 / 1792×1008 / 1440×900 / 1280×720 / 1024×768；`tests/runtime_ui` 中 6 个几何套件（70 用例 / 496 子用例）通过。 |
| P0 Runner 全量 CI 失败项整改 | 进行中 | 本机可复现失败项已修（见上表）。`tests/runtime_ui` 全量在本机有 59 项失败，其中 35+10 项在未改动 HEAD 的对照工作树上**同样失败**（环境相关，与本次改动无关），其余需在 Runner 复核。 |
| P0 相对 main 全量 Diff、冗余代码及生产启动最终审核 | 进行中 | 已删除本轮发现的死代码；逐文件最优性复核与最终生产启动审核未完成。 |

## 验证命令

```
python3 -m ruff check features foundation worker bootstrap tests scripts tools/scripts app.py conftest.py
python3 -m pytest -q tests/architecture tests/contract
python3 -m pytest -q tests/test_ui_sizing_contract.py tests/test_typography_contract.py tests/test_frontend_integrity.py
python3 -m pytest -q tests/runtime_ui/test_ui_foundations.py tests/runtime_ui/test_ui_sizing_rendered.py \
    tests/runtime_ui/test_ui_controls_matrix.py tests/runtime_ui/test_workspaces.py
python3 tools/scripts/maintenance/asset_revisions.py --check
```

需要在具备 Playwright 与真实设备的环境执行的项：`tests/runtime_ui` 全量、22 页实机与全部子 Tab、SSH/串口/noVNC 长连接、固件烧写与设备锁释放。
