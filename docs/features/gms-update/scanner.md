# GMS 更新统一扫描服务

## 执行入口

所有生产扫描统一由 features.gms.cli 执行。更新中心使用
POST /api/gms-update-center/scan?mode=full（可重复指定 source），
GET /api/gms-update-center/scan/status 查看状态，
GET /api/gms-update-center/scan/runs/{run_id} 查看源和文档覆盖证据。
更新雷达只负责调度和通知，使用同一执行器（详见 [GMS 更新雷达](radar.md)）。每个源使用独立跨进程锁，互不重叠的手动扫描可并发；雷达按已持久化的配置快照保留所选源锁，直到变更投影完成。Mainline包更新、Mainline包豁免项与Mainline包安全补丁共享一次扫描。测试套件仅扫描 CTS、VTS、GTS。状态接口返回 busy_sources、active_runs 和各源最近批次；刷新页面后按真实源状态恢复。

默认数据根中的 `gms_update.sqlite3` 是唯一业务扫描数据库，使用 SQLite WAL；业务写入按源事务提交，状态读取使用独立只读连接。数据库版本已符合当前模式时不重复执行迁移。雷达配置和通知历史使用独立的 `gms_update_radar_v2.sqlite3`。所有业务查询与扫描使用 /api/gms-update-center 前缀，旧 API 不再注册。
扫描、查询、网页、Gerrit 匹配、原始文档解析和证据召回均位于 features/gms。
雷达位于同一业务域 features/gms/radar，独立负责通知和调度，不持有独立扫描器。

## 命令

从项目根执行：

- python3 -m features.gms.cli --mode full
- python3 -m features.gms.cli --mode incremental
- python3 -m features.gms.cli --mode full --source mainline_preload
- python3 -m features.gms.cli --mode full --audit

全量 Mainline 默认覆盖所有发现的历史 PRELOAD 和 Release Notes。
可显式指定 --mainline-month-depth N 限制 PRELOAD 历史范围；默认 0 表示
不限历史月份，豁免/CVE 仍读取所有发现的发布说明。
只读核对在临时数据库中执行，不写入业务数据库；输出汇总状态。

## 发布与覆盖

每轮一次认证会话；同一 Mainline 文档只获取一次，在共享 DOM 上解析
PRELOAD、Known Issues、CVE。来源失败不清空表格；Mainline 子页不可用时
只发布已验证的记录，不删除原先记录，覆盖结果标为 partial。
HTTP 404、登录、重定向或解析错误均不能视作正常空结果。
source result 与 document evidence 保存真实覆盖、指纹和状态。
进程异常退出后，下次取得对应源锁的扫描仅恢复与这些源重叠的未终态批次，不影响其他活动批次。Web 在启动子进程前持久化批次 ID，子进程和状态查询均按该 ID 关联。

### GMS Requirements 标签面板

政策页的标签由 HTML 中的 `devsite-selector > section` 定义。扫描器读取所有面板，包括未选中及收在 More 中的 CHIPSET 版本。索引按章节、政策组、面板和条款保存关联，区分设备条款 `GMS-VSR-*` 和芯片条款 `VSR-*`。同号条款在不同面板里的正文、前置条件、表格和附注各自保留。

知识空间的外部知识源行显示索引面板数、该次响应观测到的面板数和各标签计数。两个总数不符时，扫描保留上次索引并报告失败。面板覆盖只针对本次 HTML 响应。通过 Agent 人类授权查询可输入条款号，或同时指定 `CHIPSET-17` 和 `VSR-*` 条款号。共享扫描原文沿用人类授权读取边界。

查询 `android.software.*` 或 `android.hardware.*` 的规范要求时，Agent 按完整特征标志匹配授权索引。指定 Android 版本时，优先展示该版本有明确新增或变更标记的条款，保留适用条件。显式的 CDD 查询走公开规范入口。

变更事件标记 baseline（首次基线）、reindex（重建索引）、
source_changed（源文档指纹改变）或 partial（部分覆盖补录）。
这些都是本地观察而非 Google 官方发布时间；元数据刷新不作为业务变更。
源文档变化仅说明本轮证据变化，不保证每条事件都是官方新发布。

## 验收

Action Runner 在临时数据库实际执行全量扫描和重复扫描。
核对七个数据源、八类列表 API 的完整分页、原始文档覆盖和同一指纹下的幂等性。业务库存包含九张表，变更事件单独保存。
任何源失败或覆盖不完整都使验收失败，不以非零解析数量作为成功依据。

常用工具卡片与更新中心均按 busy_sources 恢复按钮状态，按 run_id 关联结果。状态读取不初始化数据库或创建锁文件；存储不可用时返回明确的 503，前端保留已确认的锁定状态，禁止启动新扫描，并按退避间隔重试。

两个前端入口共用 web/static/js/gms-scan-controller.js；扫描任务到源的映射由后端 TASK_SOURCES 注册表经状态接口提供。界面仅负责确认及展示，公共控制器负责提交、互斥判定、状态轮询、刷新恢复和批次结果匹配。嵌入页面复用 Shell 的认证请求；完成通知使用批次 ID 与开始时间生成稳定标识。套件下载提示必须携带本次 run_id，不使用全局最新批次。
