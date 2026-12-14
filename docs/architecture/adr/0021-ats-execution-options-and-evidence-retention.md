# ADR 0021：ATS 执行选项、观测与证据保留

- Status: Accepted
- Date: 2026-10-31
- Related: [ADR 0004](0004-ssh-execution-boundary.md)、[ADR 0020](0020-scheduled-test-plans-and-bounded-retries.md)

## Context

GMS 需要借鉴 ATS 的设备准备、分片、运行进度和资源管理，同时保留现有执行体系、
设备租约、账号隔离及归档报告的结果权威性。

## Decision

1. 执行选项由 Foundation 统一校验，写入配置快照和提交指纹，经现有 SSH 边界交给
   Worker。准备动作仅允许预定义、可重复的 ADB argv；顺序可配置，总预算 20 秒，
   单命令最多 5 秒。准备的设备集合必须等于被围栏保护的任务设备集合。
2. 显式分片数不得大于当前租约设备数，传入已有 Tradefed 启动器；不自行拆分模块或
   跨 Worker 合并结果。旧 Worker 缺少能力声明时拒绝高级选项，不能静默忽略。
3. 排队、执行和输出空闲预算可按运行配置；零值沿用原有默认行为。取消通过现有
   编排清理路径。空闲计时必须绑定所有者、job 和当前 attempt。
4. 模块进度从日志尽力提取，保留原日志，按 job/attempt 存储。模块计数和观察耗时
   仅供运行观测，不能替代最终报告，也不能据此宣告整套用例通过。
5. 套件哈希由用户显式触发计算，不在 GET 或页面初始化时扫描大文件。Worker 以
   SHA-256 验证缓存和下载；校验失败保留原文件，不覆盖为不可信内容。
6. 任务日志自动归档、过期删除及固定保留机制已于 2026-12-01 下线；
   已登记的任务产物及历史归档文件保留原有查询和下载能力，不再按该策略自动清理。
7. 测试计划批量修改在一个事务内检查全部所有者和版本。导出不携带执行授权及秘密，
   导入重新验证权限且强制暂停，不因文件导入启动测试或自动调度。

## Consequences

需同步更新 Controller、Automation Worker 和执行 Worker；能力协商允许旧 Worker
继续使用原有基础选项。准备动作仅覆盖 ADB 已可用的测试前设置。User build 在刷机后
恢复 USB 调试需要独立的 AOA 阶段，见 [AOA 实现说明](../../aoa-mechanism-and-architecture.md)。

历史日志及归档文件不随功能下线主动删除；Worker 原始目录及外部构建产物不受影响。


## 2026-12-12：指定 Wi-Fi 的工作流阶段

ATS 继续使用原有 AutomationOrchestrator，不新增调度引擎。可选的
`test_plan.wifi = {"ssid": "..."}` 在 AOA / 固件身份校验之后、测试之前执行；
纯固件准备任务也可进入该阶段。配置仅引用 Controller 已配置的 SSID，
密码不写入 Run 或计划模板，使用现有配置/凭据接口；新验证型 Worker 命令
在 Controller 持久化时加密密码。

Wi-Fi 阶段复用既有 device_action(wifi)、设备预约及执行围栏，Controller
以 run/action 派生幂等操作键并查询持久命令回执。响应丢失不重新创建操作。
目前验证型操作限单设备；远端 Worker 必须声明 wifi_verification_v1。
Worker 要求实际关联目标 SSID、获得有效 IP、Android 报告匹配的 VALIDATED
Wi-Fi 网络；未知格式或不满足条件均失败，不进入测试。180 秒编排预算超限
保留设备预约供对账，不因超时自动重烧或重放 AOA。Wi-Fi 操作执行期间不强制中断。
原 wifi_on 仍是单纯开启无线开关，不等价于验证连接。

尚需实机覆盖不同 Android 版本的状态输出、旧 Worker 迁移、凭据轮换、
重启恢复与故障注入；本阶段没有引入独立的多网络凭据目录。
