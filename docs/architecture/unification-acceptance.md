# 全系统统一架构验收

实施分支为 `audit/unified-websocket-ssh-20261203`。下表跟踪 36 项整改与验收。已有公共实现、局部回归和完整验收分别以代码、测试和同一提交的运行证据为准。

状态分三档：**待实机** 表示代码与隔离回归已完成，剩余项只能在外部环境完成；**部分完成** 表示仍有代码工作；**未完成** 表示尚未建立公共实现。36 项中没有一项已完成全部验收。

本轮新增的公共能力（`foundation/`）：

| 模块 | 职责 | 门禁 |
| --- | --- | --- |
| `task_registry.py` | 持久化任务登记：幂等键、契约校验、进度事件、重启对账 | `foundation/tests/test_task_registry.py` |
| `tasks.TaskLeaseScope` | 租约丢失联动执行停止 | `foundation/tests/test_task_lease.py` |
| `transport_policy.py` | 出站执行策略预设 + `TransportError` 分类 | `tests/architecture/test_http_client_boundary.py` |
| `processes.run_checked_command` | 保留异常契约的受控命令执行 | `tests/architecture/test_shell_execution_boundary.py` |
| `document_parser.DocumentParseError` | 文档解析失败分类（用户侧 4xx / Controller 侧 5xx） | `features/knowledge/tests/test_document_parsers.py` |
| `browser_assets` + `asset_revisions.py` | 内容派生的静态资源版本 | `tests/architecture/test_asset_revisions.py` |
| `runtime_env.py` | 运行时设置与密钥的唯一读取点 | `tests/architecture/test_runtime_env_access.py` |

## Controller 超时

生产 watchdog 多次捕获 Web 主线程阻塞在 Redmine 部门逾期统计刷新工单快照的 SQLite 提交。拥塞期间，5001 连本机的 TLS 握手也发生超时。这个调用路径会阻塞无关 API 以及 WebSocket 握手和消息处理。

工单快照现在分批在线程中合并，工单数据与 FTS 索引在同一写事务提交。工作量计算、认证审计落盘、WebSocket 握手鉴权和周期资源清理由后台线程执行。静态文件与公开存活探针使用无数据库认证的路径。测试页首次状态和套件读取随页面取消，短暂断连时保留已保存的任务引用，由常规轮询恢复。工作区首次读取对暂时性故障有一次有界重试。相关调用路径见 `features/redmine/users.py`、`features/redmine/repository/queries.py`、`bootstrap/application.py` 和 `web/static/js/shell/status-polling.js`。

同一台主机的隔离 Controller 中暂停 Redmine 的 SQLite 写事务。等待期间，Chromium 使用测试账号访问测试状态、AOA Profile、更新扫描状态、集群主机及工作区上下文，五个接口均返回 HTTP 200，终端 WebSocket 收到 pong。释放事务后，Redmine 返回 HTTP 200，并读取已提交工单。Redmine 上游使用固定测试数据，Controller、SQLite、浏览器、HTTP 及 WebSocket 均实际运行。

生产 5001 恢复可达后，在 1920 × 1080、1366 × 768、1280 × 720 三个尺寸下以匿名 Chromium 会话验证登录页和存活探针返回 HTTP 200，五个受保护接口返回 HTTP 401。Agent 重新配对后，Playwright 使用 Controller CA 验证 TLS，测试状态、更新扫描状态、集群主机和工作区上下文均返回 HTTP 200。AOA Profile 返回 HTTP 403，生产终端和 AOA 操作仍需浏览器人类登录会话。

生产设备清单确认两个 Worker 下有 12 台可用设备。Controller 本机的一台 Android 设备完成 9 项快照中的 8 项。串口检查分别确认远端 Worker 当前未提供 Controller 串口转发，本机检查设备尚未绑定端口。烧写、USB/IP 脱挂、真实任务提交及恢复需指定验收设备。

隔离 Chromium 的终端、账号、设备刷新、集群和测试状态回归通过。导航、弹框、控件与字体矩阵通过 126 个用例和 194 个子用例。冷缓存记录了全部 22 页首帧，本次测量中位数约 1.61 秒，最大值 3.92 秒，仍需优化至 500 ms 目标。单独通过 100 次确认弹框开关，账号与终端用例覆盖 20 轮账号切换及 50 轮 WebSocket 重连。

## 公共基础架构

| 编号 | 状态 | 当前实现与剩余验收 |
| --- | --- | --- |
| A01 HTTP | 部分完成 | 工厂集中在 `foundation/outbound.py` 和 `foundation/outbound_aiohttp.py`；执行策略由 `foundation/transport_policy.py` 的预设（device_lan、artifact_transfer、public_web、service_rest、evidence_attachment、long_lived_relay、local_agent、webhook_oneshot）统一声明超时、重试、重定向与连接池，`TransportError` 把失败分类为超时/不可达/上游并直接映射 504/503/502。Redmine、Gerrit、报告源、自动化、GMS 抓取和 Worker 传输已改用预设。剩余：脚本、`bootstrap/` 与 Agent 包中的直接构造未纳入门禁。 |
| A02 API 响应 | 部分完成 | 公共 ApiError 用于主要路径；持久化失败（配置、凭据、设备分组、部门成员、晨报配置、工具数据、证据 JSON）统一为 503，缺失知识源为 404、本地模型失败为 503、SDK 配置冲突为 409，Redmine 工作台不再把未预期异常伪装成 502。`register_api_error_handler` 把裸 `HTTPException(5xx)` 的字符串 detail 补上 `code`；同一状态码的反向表由 `foundation.error_model.error_code_for_status` 唯一推导。剩余：SDK/cluster/VPN 等仍以 `HTTPException(5xx)` 表达的基础设施失败尚未改用语义构造器。 |
| A03 身份与提权 | 待实机 | WebSocket 在线程中重新验证原 Cookie、角色和提权；本进程撤权后主动关闭连接，跨进程撤权在下一次校验时生效。还需跨进程撤权时延和完整提权生命周期实测。 |
| A04 WebSocket | 待实机 | 七个端点（系统事件、noVNC 三个代理、串口控制台、AOA 录制流）全部经公共握手校验，隔离回归通过。还需真实 noVNC、串口、投屏及长时运行。 |
| A05 SSH | 部分完成 | 共享连接、池、SFTP 和在途线程所有权。套件 APK 复制完成前保留 SSH 租约。远端执行 ID、远端进程归属和释放前的设备状态确认尚无协议。 |
| A06 进程 | 部分完成 | 新增 `foundation.processes.run_checked_command`：保留 `subprocess.run` 的超时/缺失可执行文件/`check` 异常契约，同时应用进程组、输出上限与取消；`text=False` 保持字节精确（Git blob、截图 PNG）。`features/` 与 `worker/` 的 51 处超时受限调用已全部迁移。剩余 8 处登记为长驻例外（执行器自身、Partner Android 串口桥、隔离 PDF 解码子进程、无界 git grep 流、Tradefed 控制台流、adb-proxy/hub 守护进程、直写文件的 exec-out 流、分离作业包装），由 `test_shell_execution_boundary.py` 精确固定。 |
| A07 业务任务生命周期 | 部分完成 | 十种任务契约保持不变；新增 `foundation.task_registry.TaskRegistry` 作为唯一持久化登记（幂等键去重、按契约校验状态迁移、单调进度、有界事件日志、跨进程与 Owner 作用域读取、重启对账不复活终态）。知识导入已写入该登记并支持跨进程查询与启动对账。剩余：固件烧写、报告解析、私人助理运行监控、GMS 扫描与 Redmine 快照刷新仍以各自后台入口运行，尚未逐项接入登记。 |
| A08 租约及幂等 | 部分完成 | 集群、ATS、设备操作、Redmine 晨报和诊断持有租约或心跳。租约丢失现在联动执行停止：`foundation.tasks.TaskLeaseScope` 提供单一所有权信号，诊断在提交结论前校验租约，失去所有权时终态记录为 failed 而非 completed。任务登记以契约幂等键去重。剩余：构建、APK 分析、知识导入和固件烧写仍未持有租约，其余业务的重复提交与断点恢复各自处理。 |
| A09 调度 | 待实机 | ATS、Redmine、雷达、知识同步和诊断收据对账复用周期执行机制，固定时刻任务使用公共墙钟触发器。还需验收全部计划的并发上限、恢复和告警。 |
| A10 资源锁 | 部分完成 | 已受理的固件操作保留设备及 SSH 所有权，释放步骤由资源作用域统一执行。远端超时后的设备物理状态没有确认协议，其余手工释放路径未逐条审查。 |
| A11 配置与凭据 | 部分完成 | 复用 canonical 路径和私有配置存储。85 个文件仍直接读取环境变量，主要是 Worker 配置、ATS 执行器、Redmine 工具探测与集群部署；每个入口的覆盖优先级和凭据撤销行为未审查。 |
| A12 文件与产物 | 待实机 | 套件 APK 在完整复制后登记，失败清理请求目录。APK 配额替换在一笔事务提交新记录、移除旧记录，失败时保留旧产物。知识导入的暂存文件在启动和周期清理时按冷却期对账。还需跨 Owner、散列和满盘实机回归。 |
| A13 缓存 | 待实机 | 多个查询入口复用有界 TTL 和同键并发合并。套件列表按有效 SSH 凭据版本与信任策略失效，Tradefed 结果缓存同样由公共 TTLCache 持有。剩余的模块级字典是实例登记表、签名缓存和密钥缓存，不承担 TTL 语义。还需生产失效、并发和命中率验证。 |
| A14 日志与 Trace ID | 部分完成 | Web 响应和审计事件共享请求关联字段；集群命令持久化 trace ID 并随 Poll 下发，Worker 用它关联命令日志。固件烧写和测试执行路径尚未携带，SSH 执行器和模型调用没有沿用请求关联字段。 |

## 公共业务能力

| 编号 | 状态 | 当前实现与剩余验收 |
| --- | --- | --- |
| B01 Version Resolver | 部分完成 | 版本解析分为未知、冲突、套件标签和源码提交四种状态，只有不可变源码提交相等才满足确认门禁。报告版本上下文仍只能给出候选或未解析，缺可信固件 Manifest、构件摘要与源码映射。 |
| B02 Diagnosis Repository | 部分完成 | 报告及临时输入按诊断主体持久化 Owner/Actor 收据，旧报告收据保留绑定，过期对账独立于读取。新增 `find_reusable`：同一 Owner（自由输入再按 Actor）与同一输入指纹的已完成诊断直接复用，失败/中断收据不返回，调用方可设置复用时效；指纹由包名、套件/Android 版本与脱敏后的错误和调用栈组成。剩余：Redmine 晨报仍使用独立的模型执行账本，设备日志、APK 分析和测试执行没有收据；证据清单版本与故障指纹分组尚未建立。 |
| B03 Evidence Gate | 部分完成 | 公共引用绑定优先解析显式证据 ID，其余只按引用字段做边界匹配。Redmine 门禁按目标工单归属每次取证调用：没有目标工单时不过门，只有存档了诊断门禁的结果才按深度诊断处理。报告与 Redmine 保留各自的结论分级（ADR 0008、ADR 0036）。还需逐项补齐证据版本、完整性和因果绑定。 |
| B04 Diagnosis Pipeline | 部分完成 | 报告和 Redmine 共用并行取证与综合分析，必需证据的可接受状态由适配器显式声明，不满足时在调用模型前终止。诊断计划、补充取证循环、持久计划和结果复用尚未实现。 |
| B05 多故障诊断 | 部分完成 | 私人助理按相同输入分组，最多五组，APK 源码增强在共享轮询预算内按组运行，并报告未解析与已诊断的失败数量。批次断点恢复未实现，还需真实多故障报告验收。 |
| B06 证据关联 | 部分完成 | 报告按 Owner 和当前 Attempt 关联校验过的设备工件与保留工单快照。还需工单、附件、APK、设备与精确源码的完整证据链。 |
| B07 知识生命周期 | 部分完成 | 导入在请求内完成解析、保存和索引，受公共任务契约、容量限制与协作取消约束；进程中断遗留的暂存文件由启动和周期清理回收。语义索引按缺失分块清单增量构建，向量按文档、版本和段落位置持久化，重启后可以续建。还需真实文档、CDD 和 GMS 条款的检索验收。 |
| B08 模型调用 | 部分完成 | 主要入口接入模型网关（ADR 0034）。外部适配器的预算、停止和结果状态未逐项审计。 |
| B09 设备治理 | 待实机 | 共用设备 Claim 和 Worker 定位。还需实测烧写、超时、断连后的设备确认和锁释放。 |
| B10 ATS 与测试 | 待实机 | 原生状态机和 Worker 领取保持可追踪。还需同一提交的真实构建、测试、取消、重启及恢复。 |

## 浏览器和工程质量

| 编号 | 状态 | 当前实现与剩余验收 |
| --- | --- | --- |
| C01 页面生命周期 | 部分完成 | 多个 Shell 和内嵌页面已接入生命周期。还需全部页面及子 Tab 入口核验。 |
| C02 读取取消 | 部分完成 | `GmsApi.requestJson` 接受 `{page}` 并解析该页生命周期 signal；需要跨页面存活的调用（身份、提权）保留文档作用域。设备配置、工作区上下文、报告列表、固件分享、雷达设置与 Redmine 回复已页面化。`tests/architecture/test_frontend_request_scope.py` 禁止 `requestRaw(...).then(json)` 与 `browser-session.js` 之外的原始传输。剩余：其余页面读取仍需逐页声明作用域。 |
| C03 资源登记 | 部分完成 | 文档级 Fetch、XHR、WebSocket 及公共轮询有统一取消。还需 Timer、Observer、事件订阅、iframe 的全量盘点及压力测试。 |
| C04 弹框 | 部分完成 | Shell 由 ModalManager 管理，内嵌和原生弹框各有单一所有者。APK 分析、套件浏览器等脚本仍直接写入元素的 display，其中指向弹框的部分尚未逐处判定归属。还需全部弹框恢复、缩小与 100 轮回归。 |
| C05 控件几何 | 部分完成 | 已有同角色控件和内距实测门禁。分页标签使用公共垂直对齐规则。还需逐选择器清理并完成三个分辨率的全量矩阵。 |
| C06 字体 | 部分完成 | 自定义选择器继续复用公共字体角色。资源版本改为内容摘要：`foundation.browser_assets.StaticAssetVersioner` 计算样式表的 `@import` 闭包摘要，`tools/scripts/maintenance/asset_revisions.py` 重写全部 340 处引用，字体入口与五个 chunk 共享同一世代，`test_typography_contract.py` 的单一世代契约恢复通过。剩余：全部工作区逐选择器核对。 |
| C07 表格与工作区 | 部分完成 | 多个业务页复用表格或分页组件。还需剩余筛选、排序及工作区对齐验收。 |
| C08 Markdown | 部分完成 | 已有公共 Markdown 入口。还需所有显示和导出入口的渲染、清理与安全验收。 |
| D01 残留清理 | 部分完成 | 已删除重复的工单快照逐条写入、套件 APK 复制路径、Redmine 门禁的两处历史兼容分支和无引用的 SSH 异步连接助手。本轮删除：手写 `?v=` 日期标签（340 处改为内容摘要）、非 PDF 解析的空正文兜底、内联密钥读取与 assistant URL 的重复解析。剩余：CSS 旧选择器、旧 Mock 与兼容分支的全仓排查未完成。 |
| D02 架构门禁 | 部分完成 | 公共 transport、SQL、SSH、生命周期、文件行数等已有检查；本轮新增资源版本（`test_asset_revisions.py`）、原始子进程登记（`test_shell_execution_boundary.py`）、前端请求作用域（`test_frontend_request_scope.py`）与运行时配置访问（`test_runtime_env_access.py`）四项门禁。剩余：各门禁既有例外清单未逐条复核有效性。 |
| D03 文档一致性 | 部分完成 | 超时链路、统一诊断指南、本记录及架构总览中的失效路径已与当前实现同步。还需对照全仓接口、架构图和操作指导图。 |
| D04 同提交验收 | 待实机 | 已在 Runner 主机执行隔离 Chromium、真实 HTTP/WebSocket 及定向回归。还需最终提交的完整 CI、生产认证会话、真实设备和 24 小时稳定性报告。 |

## 验收要求

- 全部 22 页记录首帧时间，目标为 500 ms。覆盖常规、紧凑和低分辨率布局。表格普通行高 36 px，页面外围 8 px，同角色控件文字起点偏差不超过 1 px。
- 以 100 轮页面切换、100 轮弹框开关、20 轮账号切换和 50 轮 WebSocket 重连验证资源回收。账号切换后，旧身份的请求和连接应失效。
- 任务实测覆盖成功、失败、取消、超时和重启恢复。未确认设备操作结束前保留设备锁。存储实测覆盖并发写、磁盘满、锁冲突和事务回滚。
- 验收记录绑定同一提交，保留 Runner、Playwright、CI、真实硬件和 24 小时资源观测证据。
