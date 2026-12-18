# GMS ATS 自动化测试

ATS 用于编排和重复执行 GMS 测试流程，而非管理设备、SDK、套件或报告本身。单次交互式测试使用测试界面；需要自动编译/烧写、批量调度、无人值守执行或追踪完整流水线时使用 ATS。

- 自动化任务：统计、统一任务表格及详情入口。新建任务分为固件、设备、测试和执行四个步骤。
- 定时计划：以表格管理多步骤配置，支持名称/标签、状态筛选及分页；新建、编辑、导入和执行历史按需打开弹框。批量调度仅作用于明确选中的计划。

参考 OmniLab ATS 的运行列表、结果统计和重跑追溯，在现有 GMS 自动化页面中提供以下能力。

## 编译环境变量

固件步骤的「编译环境变量」支持点击圆形加号直接新增变量名和值，每个变量只允许出现一次，最多 32 行。
草稿按运行模板、编译服务器与编译模板隔离保存，旧键值对象自动恢复为可编辑行。
空值不传递；变量随统一的构建参数 `parameters.environment` 进入独立编译、ATS 工作流和定时计划。

编译模板的 `environment_schema` 保留已声明变量的格式、长度及可选值约束。
未显式关闭自定义变量的非空 schema 模板支持普通自定义编译参数；空 schema 默认维持禁用。
管理员可设置 `allow_custom_environment: false` 保留严格白名单模式，或明确设置 true 启用自定义变量。
后端统一拒绝系统/执行器控制变量及常见凭证变量名；自定义值限制为普通编译参数字符，
最长 256 字符，不接受 shell 片段；所有实际导出值均使用 shell 引号转义。
已有模板声明的变量仍按其专用规则校验。环境变量会进入构建证据，请勿填写密码、Token 等敏感内容。
模板政策变更后，计划启动时重新校验，旧计划不自动绕过新的限制。

## 查看和筛选

进入 **GMS ATS → 自动化任务**，统一任务表固定展示 9 列（任务信息、启动时间、设备、主机、测试范围、执行进度、用例结果、更新时间、操作），可按执行状态、用例结果、运行模板和测试主机下拉选择筛选。
搜索支持项目、分支、设备序列号、Worker、固件路径、运行 ID 和 Gerrit 提交。
筛选先在服务端执行，再按创建时间倒序分页；每页可选 25、50 或 100 条。
“测试中”同时包含启动测试与实际测试运行阶段，“执行失败”包含构建、烧写、测试、分析和上报失败。

SSH 编译产出进入烧写前先通过 `artifact_ready -> artifact_fetching -> waiting_device` 在 Controller 完成预暂存与单趟流式 SHA-256 校验，再申请或占用物理设备锁并保留原始远端 `artifact_path`。执行期间运行编排器按 20 秒间隔续租并监听租约心跳；连续失败触发系统事件落盘，运行详情同步展示模块进度 ABI 拆解与超过 600 秒未刷新的陈旧上报提示（`MODULE_STALE_SECONDS = 600`）及系统日志告警角标。

自动化任务的 **仅已生成报告** 选项在服务端先筛选关联报告的运行；报告详情和分析沿用系统报告管理、报告分析入口。
运行列表记住筛选条件，刷新后恢复；翻页位置不跨刷新保存。
新运行出现后，点击刷新仍保留当前分页边界；返回首页可以看到最新运行。

## 执行状态与用例结果

“完成”表示流水线执行完成，用例结果另行显示：

- **用例通过**：报告提供完整的通过、失败和总数，计数一致、总数大于零，失败数为零。
- **用例失败**：报告中明确存在失败用例，同时展示失败数和总数（可用时）。
- **统计不完整**：报告存在部分计数、计数不一致或总数为零。
- **结果待确认**：历史或结束的运行没有可靠摘要。不会把未知结果显示成通过。

这里的“统计完整”只表示三项计数一致，不保证所有预期模块都已经执行。
摘要在收集报告及完成分析时持久化，不依赖远端执行会话保持在线。
旧记录不会仅凭执行状态补造统计；完整 XML、日志和模块明细仍通过报告入口查看。

## 重跑、Retry 与测试方式

**重跑流水线**（终态运行）按原计划执行所有已配置的阶段，包括构建、烧写和测试。
点击后会说明范围并要求确认。新运行继承原来的所有者和 Worker，保存直接来源运行 ID，
但不继承旧的结果、报告或执行租约；授权按当前主体（含临时提权状态）重新计算，
旧权限快照不自动沿用。原计划含 Gerrit 补丁构建时，重跑重新校验管理员补丁权限。
点击来源可查看原运行日志；链路抽屉展示测试配置、重跑来源和用例结果。

新建任务的「测试执行方式」区分以下路径：

- **正常测试**：重跑选定的测试范围；范围只来自模块输入和 extra JSON，历史 Retry 目录不生效。
- **指定历史报告 Retry**：通过「选择报告」挑选历史报告目录（输入框只读），只重跑报告内失败用例，
  模块/用例范围一律裁剪。报告按选择时的「测试主机 + 套件 + 目录相对路径」固化并随任务透传，
  更换主机或套件后旧选择失效，避免目录被另一台主机的结果树解释。是否编译和烧写仍由固件步骤决定。
- **沿用模板**：模板携带历史报告目录时按 Retry 执行，模块输入隐藏并裁剪。
- **不执行测试（仅固件准备）**：不携带任何测试范围或 Retry 目录。

## 设备占用与完成后的释放

“完成”说明流水线已结束，不保证存在测试报告：仅烧写和 AOA 的运行可跳过测试。
成功收敛时会清理运行自己的预约和 claim；清理失败保留原占用及诊断信息，避免误释放其他任务。

历史已完成 Run 如有遗留预约，在 **任务监控 → 已完成** 筛选后搜索
Run ID，查看卡片的 **释放预约**。创建者或管理员可操作；服务端仍核对预约归属、
租约 generation 和命令/任务状态，无法证明已安全结束时拒绝释放。
取消活跃运行也通过该区域的对应卡片操作。取消计划的未来调度不会自动终止已经启动的 Run。

可用 `#automation?run=<RUN_ID>` 打开指定运行追踪；结果与占用原因以当前状态为准。
权限见 [ADR 0032](architecture/adr/0032-ats-team-read-access.md)，
清理语义见 [ADR 0033](architecture/adr/0033-completed-run-resource-cleanup.md)。

## API

`GET /api/automation/runs` 保留 `status`、`limit`，新增：

| 参数 | 用途 |
| --- | --- |
| `query` | 文本搜索，最多 256 字符，按字面文本匹配 |
| `profile_id` / `worker_id` | 精确筛选，最多 256 字符 |
| `outcome` | `passed`、`failed`、`incomplete`、`unknown` |
| `reports_only` | 仅列出已生成报告的运行 |
| `cursor` | 上一页返回的不透明游标 |

返回 `data.items`、`data.has_more` 和 `data.next_cursor`；翻页时应保持其他筛选参数一致。
记录包含 `test_summary`、`test_type`、`test_suite`、`test_module` 和 `retry_of_run_id`。
列表不返回完整测试计划或大型分析结果。已认证的人类账号可以查看团队所有 Run；
Agent Token 和机器身份仍按原有账号范围读取。取消、重跑和释放预约只允许创建者或管理员操作，
前端以每条记录的 `permissions.can_manage` 显示操作入口。
数据库新增摘要和重跑来源字段，沿用持有 `BEGIN IMMEDIATE` 写锁的幂等迁移。
创建/预检所需能力缺失时返回 403，标注 `elevation_required` 和缺失能力，可改用管理员凭据
临时提权或请管理员授权；`POST /api/automation/gerrit/patchset/resolve` 和
`POST /api/automation/gerrit/poll` 仅限管理员。

`GET /api/automation/runs/{run_id}/system-events` 返回单次运行作用域内的有界系统诊断事件流（最多保留 500 条，经 `foundation.system_event_port` 汇总 Controller、Orchestrator、Cluster、Build 与 Worker 关键故障/恢复/清理事实）：

| 参数 | 用途 |
| --- | --- |
| `level` | 按级别筛选：`info`、`warning`、`error` |
| `query` | 关键字过滤（消息、组件、阶段与来源） |
| `limit` / `offset` | 服务端分页读取，返回 `items`、`total`、`has_more` 与 `max_events` |

系统事件在持久化前与读取响应时均经 `foundation.redaction` 脱敏凭据，并遮蔽本机路径与设备序列号；烧写前固件暂存支持按内容指纹断点续传校验（`test_flash_staging_resume.py`）。

## 测试计划与自动失败重试

进入 **GMS ATS → 自动化任务 → 新建任务**，配置第一套测试后点击 **加入定时计划**，再重复添加下一套。
草稿可上移、下移和移除步骤，最多 20 步；只保存在当前页面内存中，刷新会清空。
每一步保存完整配置。首步可构建和烧写，后续步骤可选择跳过烧写并执行其他套件。
后台不会在两个步骤之间自动修改固件或套件配置。

在 **定时计划** 填写名称、执行方式和时区，选择是否启用自动调度后保存：

- 手动：仅点击 **执行一次** 时创建批次。
- 固定间隔：5–10080 分钟；从本次派发/处理时刻计算下次执行。
- 每日 / 每周：使用填写的 IANA 时区和当地时间。夏令时缺失时刻跳过，重复时刻只执行第一次。

可以编辑调度而保留原步骤，或通过新草稿完整替换步骤列表。正在执行的批次继续使用
其原有快照。同一计划有活跃批次时跳过到期周期，服务恢复不补跑所有错过的周期。
自动调度、多步骤推进和自动重试都依赖后台 Automation Worker 运行。

**暂停调度** 只暂停未来定时触发。**停止后续** 阻止当前批次的新步骤和重试，
并取消尚未被 Worker 领取的待执行自动重试；已启动的运行继续。直到当前运行终态，
计划仍保持占用以防重叠。如需终止当前运行，使用**自动化任务**中对应运行卡片的取消入口。
失败或未知结果默认停止后续步骤；关闭此选项可以继续，但批次仍保留最终步骤失败事实。

创建运行时可直接设置 **失败用例自动重试上限**（0–5 次，0 为关闭）和
**重试间隔**（10–3600 秒）。该设置也随每个计划步骤保存。自动重试需要：

1. 流水线执行完成，归档摘要明确存在失败用例。
2. 有精确报告 ID、原 Worker 以及真实结果目录；无法确认时记录跳过原因，不猜测目录。
3. 创建者账号仍启用，当前权限和原能力快照均允许执行。

自动重试只针对本次任务归档的失败用例，区别于「指定历史报告 Retry」；在同一 Worker、
同一套件上使用既有报告目录重试流程，跳过构建和烧写，
不受原模块/用例选择限制；重试轮次、来源链和最早执行时间可在运行监控中查看。
测试执行异常、取消、通过及未知结果均不会触发新重试。
计划等待当前步骤的全部有界重试结束后，再决定是否执行下一步。

计划管理 API 位于 `/api/automation/plans`：创建、更新、设置调度、启停、
执行一次、停止后续和批次历史均按账号隔离，写操作只接受人类会话。
计划修改需要携带当前 `version`；过期修改返回状态冲突并提示刷新。
服务重启后自动完成数据库迁移；无需修改本地运行配置。
架构和权限约束见 [ADR 0020](architecture/adr/0020-scheduled-test-plans-and-bounded-retries.md)。

当前仍使用 GMS 原有执行体系，没有接入 ATS 执行后端。

## 设备准备、分片与预算

**创建运行 → 高级执行设置** 提供以下选项，保存计划时一并保存：

| 选项 | 行为 |
| --- | --- |
| 设备准备 | 保持唤醒、关闭动画、启用 Wi-Fi；按选择顺序执行，可上移/下移 |
| 分片数 | 0 按设备数使用原行为；显式值 1–32，不能超过同一 Worker 的已选设备数 |
| 排队超时 | 等待设备的单次预算，延迟执行前不计时；0 沿用平台设置 |
| 执行超时 | 测试执行阶段预算；0 沿用平台设置 |
| 输出空闲超时 | 仅本次 job/attempt 的 stdout/stderr 长时间无输出时取消；0 关闭此附加限制 |
| 设备条件 | 产品、设备变体、Build ID、Android 版本精确匹配；另支持序列号前缀与板型包含匹配 |

非零超时至少 60 秒。排队/执行最多 7 天，输出空闲最多 1 天。
设备条件同时约束手动选择和自动选择；不会用条件不符的设备补足数量。
分片交给套件自己的 Tradefed 启动器执行，不跨 Worker 拼接结果。

准备动作仅操作已获租约的设备，失败即停止启动测试。总预算 20 秒、单条 ADB 命令
最多 5 秒；Wi-Fi 动作只启用无线开关，连接使用设备已有配置，不保存网络密码。
这里的准备依赖 ADB，不能直接恢复 user build 上已经关闭的 USB 调试。

## Gerrit 匹配与补丁构建

**Gerrit 匹配调试（只匹配，不触发构建）** 只按运行模板的 Gerrit 规则试算是否匹配，
不访问 Gerrit、不创建运行。真实触发只有两种：更多操作中的 **轮询 Gerrit（创建新运行）**
（管理员操作，立即拉取 Gerrit 并按启用模板创建新任务）和配置了 `X-GMS-Automation-Token`
的后端 Webhook。

**手动补丁构建**：编译服务器与 SDK 来源并列，下拉列出与所选服务器（主机/账号/端口）一致且
仓库根位于授权 workspace_root 内的已登记 `ssh_git` 源。选定来源即绑定源码目录并自动读取 Lunch Target，
不再提供独立源码目录或 Revision 输入。默认 Revision 来自 SDK 登记配置，历史模板固定的 Revision 保留；
构建服务在创建期固定工作区 manifest（失败即拒绝），启动前再次核对。单一编译模板自动应用，
仅有多个有效模板或模板配置异常时显示选择。无登记来源时刷新可发现授权根目录内的历史兼容构建目录，
但不允许对未登记目录使用 Gerrit 补丁。

绑定 SDK 来源后才可勾选 **应用 Gerrit 补丁**，取消勾选或切换来源会清除输入。
输入 Gerrit 提交链接，通过添加、移除及上下移动维护 1 至 10 个有序补丁。重复 Change 不允许提交。
服务端解析固定的 Change/Patchset，客户端不提交可信 SHA。管理员接口
`POST /api/automation/gerrit/patchset/resolve`、预检及构建分发均使用已有可信解析逻辑。
历史单补丁对象与有序补丁数组共用同一执行入口；单补丁持久化格式保持兼容。

前置条件（任一不满足即冲突拒绝）：

- 构建服务器 opt-in `gerrit_patch_builds=true`，并配置 `gerrit_fetch_base` 为可信 Gerrit
  HTTPS/SSH 仓库地址（不得内嵌密码；HTTPS 不内嵌用户名）。补丁拉取使用构建服务器账号自身的
  只读 fetch 凭据。
- 使用 SSH 编译服务器和已登记 SDK。创建、预检、定时计划分发和重跑都要求创建者具备平台管理员
  角色；临时提权只放宽能力校验，不替代管理员角色。
- SSH 构建主机需具备 bash、rsync、git、tmux、Python 3、GNU timeout、sha256sum；repo 工作区另需 `repo` 命令。

**仓库身份与镜像配置**：默认只接受 Gerrit 项目全名及可信 fetch 地址完全一致的 Repo 项目。
如存在合法镜像、项目重命名或同一项目多个 checkout，可在构建服务器的受控配置中增加
`gerrit_project_bindings`，按 SDK 来源 ID 和 Gerrit 完整项目名逐级限定：

```json
{
  "gerrit_project_bindings": {
    "example-sdk": {
      "android/vendor/project": {
        "manifest_projects": ["vendor/renamed-project"],
        "remote_urls": ["https://mirror.example/vendor/renamed-project"],
        "repo_path": "device/vendor/common"
      }
    }
  }
}
```

上述为配置示例，不代表真实 SDK 映射。Remote 别名必须是完整可信 HTTPS/SSH 地址；
`repo_path` 只能选择实际 Manifest 中匹配的候选目录，不能覆盖或伪造 Manifest。
未配置明确路径的歧义匹配仅在只读候选发现入口返回经实际 Remote 校验的候选。
操作者必须明确选择，所选 `repo_path` 随 Patchset 进入任务和模板，服务端重新验证；
正式执行不允许使用候选列表作为仓库证据，且选择不能覆盖管理员固定路径。
补丁 fetch 始终使用可信 Gerrit 地址，
镜像只用于 SDK 身份核验，不作为 Patchset 下载源。配置变化使旧匹配证据失效。

**轻量兼容性检查**：在真正复制 SDK 前，通过独立临时 checkout 按顺序应用涉及的 Git 项目，
校验 Patchset SHA、分支祖先关系、已合入状态、父提交依赖和 Cherry-pick 冲突。
原始仓库只提供只读对象；新 refs、index、工作树位于临时目录，正常退出及信号终止时清理。
检查有时间上限，正式隔离构建再次应用并核对结果 tree，不能直接复用预检 checkout。
预检目录通过同用户文件锁持有所有权，HUP/TERM/INT 退出清理；后续预检仅回收超过一小时、
私有权限、带有效所有权标记且已释放锁的同用户孤儿目录。
预检、人工创建、自动触发、定时计划派发、私人助理创建及 Build 启动共享该流程。
定时计划已有证据变化时拒绝分发，须重新确认并保存；无旧证据的历史模板可在派发时重新解析。
旧排队 Build 仅在持有原 ATS 证据、重新核验一致且尚未被 claim 时允许补齐缺失证据，
否则必须重新创建，不能用当前 HEAD 冒充原来的基线。
同事件循环中无运行时密码的并发兼容性检查共用 in-flight 请求，不缓存可变工作区的历史验证结果。

**执行与回执**：编译在 `workspace_root/.gms_ats_builds/<job_id>/sdk` 的独立 SDK 副本中进行，
原源码目录不被修改；产物规则改写为相对该目录的路径，绝对路径或含 `..` 的规则拒绝。
编译前依次校验，任一步失败整单失败且不写回执：

- SDK 源干净：repo 工作区各项目无修改/未跟踪文件（单仓同理），快照复制前后 manifest 与 HEAD 不变。
- Gerrit project 恰好映射一个 SDK 项目；拉取到的 Patchset SHA 与 Gerrit 一致。
- 分支与依赖：SDK 项目原始 base 属于目标分支；同项目补丁使用同一目标分支。
  Patchset 必须单父，依赖父提交须已在当前源码或此前同项目已应用补丁中；顺序错误或冲突即失败。
- repo SDK 允许跨项目补丁，普通单仓 SDK 不允许映射到多个不同 Gerrit 项目。
  全部补丁成功后才执行一次编译。

全部补丁成功后原子发布 `.gms_ats_source` 回执（每条包含 revision/base/head/tree 四个 SHA）。
构建完成必须核对回执数量、顺序、固定 SHA 及同项目提交连续性，否则判失败；
产物只收集晚于回执的文件。完整回执随构建、运行及 Retry 归档（`applied_gerrit_patches`），
单补丁保留旧回执字段兼容。多补丁顺序或 Patchset 变化均视为不同构建身份。
请将终态隔离目录纳入构建主机的存储运维策略。清理前确认相关固件和日志已按需要归档。

**自动触发补丁构建**（轮询/Webhook）需要：

1. 运行模板 `gerrit.apply_patchset=true`，事件的 Change/Patchset 注入构建。
2. 触发 owner 是启用的平台账号 ID；事件已分配给其他账号时拒绝。
3. 只按该账号存储的角色与权限判定（补丁计划要求管理员），不沿用人工会话的临时提权。
4. 构建前核对 Patchset 与触发事件的 project/branch/Change/Patchset，不一致拒绝构建。

**Verified 投票边界**：仅当构建回执含 commit 与 tree、存在构建产物、烧写固件 SHA 一致、
烧写后校验通过，且回执 Change/Patchset 与运行一致时才可能投 Verified：报告可靠且无失败投 +1，
明确存在失败投 -1；统计缺失或不完整不投票并提示人工检查。来源不可靠且未配置评论时不发送。
失败用例自动 Retry 在指纹一致时沿用原运行的完整补丁回执与固件 SHA。
多补丁组合编译不自动向其中某个单独 Change 投 Verified；单事件自动触发仍要求唯一匹配的补丁。

## 烧写后 AOA 恢复时机

默认仅在设备 ADB 不可用时触发 AOA 恢复；烧写后 ADB 已在线则跳过恢复，直接校验固件。
**烧写后必须回放** 仅在烧写流程且已选有效 AOA 配置时可选，跳过烧写或未选配置时自动清空回
默认语义。勾选后即使 ADB 已在线也必须完整回放，未回放按 AOA 失败处理；必须回放的触屏操作
要求带画面前置条件的语义模板，否则创建/预检被拒绝。任务模板可携带回放语义并自动回填，
确认页显示「回放时机」。

## 实时模块观测

运行日志详情增加模块/ABI、观察状态、已观察到的通过/失败计数、观察耗时和最近输出，
同时展示准备动作状态。来自不同 attempt 或不同所有者的事件不混合展示。
日志格式无法识别、缺少开始/结束行、历史 Worker 不上报时，观测可能不完整；
观察耗时从收到事件开始计算。最终用例结果仍以归档报告为准，原始日志继续可查。

## 编译日志归档生命周期

编译业务终态与日志归档状态独立。构建状态轮询和终态取消仅返回任务状态；
编译产物摘要仍在终态发布链路中封存，日志传输、日志摘要及远端清理由
后台归档通道处理，不占用 ATS 运行推进或维护轮询通道。

终态任务行与远端日志路径是持久化待归档依据。后台按批扫描未完成归档的
任务，使用现有任务锁和 attempt generation / execution token 防止重复操作。
Controller 先校验并持久化归档回执，再清理远端任务专属文件；
异常时保留原件并退避重试，Controller 重启后继续对账。
已归档日志从 Controller 读取，清理未确认不影响其读取和完整下载。
本地及无法确认所有权的历史日志不执行远端删除。

该归档通道由 Controller 生命周期独立驱动，不依赖 ATS Worker 的启用状态。
关闭 Controller 时先等待已接受的归档操作退出，再释放 SSH 连接池。
通用任务日志历史归档功能与此编译日志机制不同。

归档按实际文件大小预检 Controller 可用空间，分块传输；容量不足时保留远端原件。
Controller 周期维护在原有任务锁内回收超过 24 小时的未发布传输临时文件，
包括历史临时文件命名格式；按任务和执行代际统计无登记归档的数量和容量。
完整孤立归档可能是仅存证据，不自动删除，需管理员核实归属和保留策略。
历史任务只有具备原始服务器绑定及任务专属路径才自动迁移和清理远端文件；
缺少绑定的历史记录保持 unsupported，不能依据当前服务器配置推定所有权。

编译环境变量草稿使用账号隔离的会话存储，按运行模板、服务器和编译模板区分；
只有当前编译模板授权的环境变量字段进入草稿，不保存 SSH 或 Wi-Fi 密码。
提交前仍由公共构建服务执行模板校验，定时计划保存参数快照而非浏览器草稿。

## 资源与存储（公共模块）

套件指纹及缓存预热由主机集群管理；运行产物磁盘审计为只读查询。

进入 **主机集群 → 套件管理区域**，选择 Controller 套件文件，显式点击计算 SHA-256，再选择 Worker
预热。已有同 SHA 文件直接命中缓存；下载校验失败不会覆盖原文件。
哈希只描述所选压缩包字节版本，不代表签名认证；解压仍走原有套件管理流程。
大包计算哈希可能需要等待，普通页面刷新只读取目录元数据。

任务日志自动归档及过期清理功能已下线。已登记的任务产物及历史归档文件继续保留并可通过原有接口下载；不影响报告、Worker 原始任务目录及构建服务器文件。

## 计划标签与交换

测试计划支持最多 20 个标签、按标签筛选、选中多项批量暂停或应用当前调度。
批量写入会一次验证所有计划的所有者和版本；任何版本过期则整批失败，刷新后重试。

导出 JSON 保留可重用步骤和调度，移除授权快照、密码/Token 等敏感字段以及 URL 凭据和
查询参数。导入创建新计划并强制暂停，需重新补齐外部凭据并明确启用。导入不会立即运行。

## 升级和边界

高级执行、观测和缓存能力需要 Controller、Automation Worker 与目标 Worker 使用兼容实现。
目标 Worker 重新注册后应声明 `execution_options_v1`、`module_progress_v1` 和
`suite_cache_sha256_v1`；旧 Worker 的高级选项和 SHA 固定预热会返回明确冲突。
仅重启 Web 服务不能更新远程 Worker。Agent 部署验收仍使用 `gms-agent doctor --json`
及 `gms-rt-system-selfcheck --json` 的既有路径。

架构约束见 [ADR 0021](architecture/adr/0021-ats-execution-options-and-evidence-retention.md)。
刷机后的 AOA 恢复与后续验证流程见 [AOA 架构](aoa-mechanism-and-architecture.md)，
具体回放、认证和模板操作见 [AOA 用户指南](aoa/user-guide.md)。

## 参考

- [OmniLab ATS 用户指南](https://source.android.com/docs/core/tests/development/android-test-station/ats-user-guide)
- [OmniLab ATS FAQ](https://source.android.com/docs/core/tests/development/android-test-station/faq)

### 手动任务配置的四个步骤

- **固件**：选择设备当前固件、烧写已有固件或编译新的固件，按需加载运行模板。仅编译模式显示编译专属参数，Gerrit 匹配预览还需显式选择模板。
- **设备**：独立选择测试主机、目标设备、AOA 恢复和 Wi-Fi 验证，保持现有设备数量及授权约束。
- **测试**：明确正常测试、模板继承、历史报告 Retry 或仅准备固件；失败用例 Retry 与服务端阶段异常重试是独立策略。
- **执行**：展示有效执行阶段及参数，仅此步骤提供预检、加入定时计划及启动入口。预检期间或确认之后配置发生变化必须重新预检。预检不替代实际创建时的权限与资源校验。

已有固件选择复用 Shell 的 Controller 固件文件浏览器，路径须位于服务端授权固件目录，亦可输入受支持的下载 URL。测试 Worker、编译服务器与固件来源不是同一概念，禁止将任意远端路径当成 Controller 本地文件。当前擦除 Flash 仍仅限人工提权的本地 USB 固件入口，ATS 不展示尚未具备相同安全契约的选项。

#### 固定工作流弹框及烧写能力边界

任务创建使用公共 XL 固定高度弹框；步骤导航、标题及底部操作栏保持固定，只有配置正文滚动。源码发现继续使用构建服务授权根目录及现有 SSH 发现接口；可指定根目录内的扫描范围，服务端解析实际路径并拒绝目录逃逸。模板声明的产物匹配规则供确认页展示，实际完整 update.img 及 SHA-256 仍由执行链路确认。

ATS 预检、创建、完整重跑及实际烧写仍拒绝完整固件路径中不支持的擦除 Flash 与 GKI 参数。擦除仍限人工提权的单台本地 USB 入口；GSI System 和 Vendor Boot 镜像通过独立分区准备阶段配置，并复用公共 Cluster 烧写及 GKI/非 GKI 策略，不允许自动重新锁定修改后的分区环境。历史任务若已占用设备且请求了不支持的烧写选项，需要安全对账。

### 分区镜像与设备恢复

本机完整固件、System 和 Vendor Boot 镜像通过同一分块上传入口暂存及发布，按账号、镜像类型和 SHA-256 隔离，服务器端文件选择仍受授权路径限制。运行创建时冻结分区镜像摘要，执行时重新校验。流程为完整固件 → AOA → 基础环境验证 → 分区烧写 → 独立恢复检查点 → 分区环境验证 → 可选 Bootloader 操作及独立恢复 → Wi-Fi → 测试。分区及 Bootloader 恢复沿用相同 AOA 执行器，按 run 和阶段关联命令；已恢复 ADB 的设备仅记录新的属性观察，不重放 HID。Worker 必须支持阶段恢复协议，复用原 USB 端口与 Android 启动等待门禁。Bootloader 命令已生效但 Android 未启动时，仅在退出证据明确且仍持有租约的情况下进入恢复，未知退出禁止重复执行。基础固件兼容性声明不可作为 GSI 修改后环境的触摸回放证明；不兼容时保留设备并要求核对配置。真实设备及故障注入验收仍是关闭条件。

Bootloader-only plans also require one local USB/USB-IP target with a frozen physical port. Before an actual lock/unlock mutation, the current lock state and AOA readiness must be confirmed; a target that already matches is skipped. After the operation, verify the unchanged System/Vendor fingerprints and the requested lock state. Remote Workers without the stage recovery capability are rejected before destructive operations.


### ATS GSI 与 Retry 紧凑配置

- 编译模式启用 GSI 时，Vendor Boot 使用同一次构建的 `update.img` 同目录下 `vendor_boot-debug.img`；GKI 选择目标分区。镜像必须经过当前构建新鲜度检查、公共产物登记、SHA256 封存和现有 SSH 产物传输，缺少可信产物时禁止进入烧写阶段。独立固件路径或上传不推断 Vendor Boot；已有持久化手动路径仍按原契约执行，旧模板重新编辑时需选择新的来源。
- 测试报告为可编辑的原生 datalist 组合框；选择报告加载当前 Worker/套件的 results 目录，切换 Worker/套件清除旧选项及报告绑定。

ATS partition execution receipts now require the Worker-observed input SHA-256, exact target partition (system / boot / vendor_boot), serial, physical USB port, and confirmed successful fastboot script exit. Test admission and report collection use the same preparation proof gate. This proves the executed operation, not a raw partition readback; the final Android properties separately attest the booted environment. Old GSI receipts missing the new evidence require reconciliation, not silent promotion.

The GSI stage has an independent optional AOA profile selection. Without it, only a fresh, physically bound ADB readiness observation may satisfy the post-partition recovery gate; if ADB is unavailable, the run is held for reconciliation instead of replaying the base profile. To enable replay, save an owned AOA profile with metadata `gsi_compatibility`: version (1), base_sha256, sha256 (system/vendor image digests), gki, system_fingerprint, validated_by, validated_at (timezone-aware), evidence. Touch profiles also require the existing firmware compatibility declaration and verified mappings for the target environment. The Controller freezes the selected profile, checks known image hashes at admission, and compares the full actual base and partition digests before dispatch; a fresh same-build Vendor Boot digest that differs from the declaration must not silently inherit it. This declaration is operator-supplied evidence, not an independent hardware certification. Real hardware qualification and a dedicated metadata editor remain required.

If a GSI or Bootloader dispatch response is ambiguous, ATS persists the unresolved receipt and polls the original durable command correlation every ten seconds for up to five minutes without redispatching the destructive operation. A missing terminal receipt after that window requires reconciliation; the reservation is not automatically released. The failed-stage checkpoint keeps the original command or pending-dispatch identity.


### ATS 四步向导布局

已有固件来源与对应镜像字段在宽屏同行；GSI System 与预期 Fingerprint 同行，窄屏回退单列。仅同次编译产物可自动提供 Vendor Boot 时展示 GKI，默认开启；独立固件模式仅配置 System。设备准备集中展示完整固件后 AOA（`aoa`）及启用 GSI 时的 GSI 后 AOA（`gsi.recovery_profile`，为空仅检测 ADB），复用原冻结、兼容校验和恢复执行器。测试高级参数始终展开；Wi-Fi 未启用时隐藏 SSID，但保留一键使用默认配置入口。确认页显示实际分区、两阶段恢复及设备准备顺序。
