# 全系统架构整改与验收记录

## 基线

- 分支为 `audit/main-unification-followup-20261211`。起始 HEAD、`main`、merge base 及两个远端引用均为 `03469bc6f4bfef7664a30e542ff6a4368d4e4abf`。起始 `git diff main...HEAD` 为空，新增、修改、删除和重命名均为零。
- 完整核对工作树根目录 `architecture_review.md` 的 494 行。其统计和框图描述前序审核，当前分支以本记录的测量为准。
- 基线架构与契约测试为 389 通过、8 失败，另有 33 个子测试通过。基线仓库清单审计覆盖 2,296 个跟踪文件，报告 0 个发现。资源版本检查为 352 条引用、29 条过期、0 个缺失。
- 当前生产 Controller 服务 `gms-web-app.service` 已在运行，存活和就绪均返回 HTTP 200。两次探测均为只读，适用于既有实例。Python 3.10.12 和 Node 22.22.0 可用，开发测试环境 `pip check` 通过。
- 基线整改分支的完整 CI 为 [48702372335](https://github.com/weixin1263831586/GMS_Remote_Test_Web/actions/runs/48702372335)，仓库完整性工作流为 [48702372307](https://github.com/weixin1263831586/GMS_Remote_Test_Web/actions/runs/48702372307)，后者失败。实机基线工作流为 [48702372309](https://github.com/weixin1263831586/GMS_Remote_Test_Web/actions/runs/48702372309)。
- 远端并发提交 `265a6536a14c9491660f33444a2c6336dde427e8` 修复普通按钮焦点环。经逐文件核对后快进纳入整改分支，`main` 基线仍为 `03469bc6f4bf`。

## 已复核的生产边界

```mermaid
flowchart TD
    Web[Shell / API / CLI] --> Feature[业务应用服务]
    Feature --> Registry[TaskRegistry / OwnedExecution]
    Feature --> Domain[领域状态与提交收据]
    Domain --> Outbox[公共 Outbox]
    Outbox --> Registry
    Feature --> Claims[DeviceClaimRegistry]
    Feature --> Cluster[Cluster Port / Controller 命令队列]
    Cluster --> Worker[Worker 注册 / 心跳 / Poll / ACK]
    Feature --> Artifacts[公共产物发布与对账]
    Feature --> Diagnosis[公共诊断能力]
```

Automation 认领与套件恢复从公共 TaskRegistry 取得执行世代和凭证。领域事务记录凭证、业务状态及 Outbox 收据，并用本领域租约决定接管时机。`foundation/cluster_port.py` 向设备、Automation、报告和 ATS 提供资源查询与命令操作契约，Cluster 内部维护 Repository 和 Worker 状态。

## 整改清单

最终关闭要求生产入口、旧实现和同一 HEAD 验收均有证据。当前状态列描述已取得的证据和仍需完成的条件。

| 项 | 当前状态和证据 |
| --- | --- |
| 01 公共唯一执行权 | Automation 和套件已由 TaskRegistry 签发执行世代。全业务副作用使用同一权威凭证的覆盖仍待核对。 |
| 02 Owner、Actor、SYSTEM | 部分复核。套件三个写入口先解析显式身份，清除两个历史门禁豁免。其余模块的身份覆盖待验收。 |
| 03 Generation 与副作用 | 部分整改。APK 持久化变更和本地发布重新核对 Registry 颁发的凭据。各模块外部副作用仍需逐入口验收。 |
| 04 Automation | 认领和接管使用公共凭证。ATS 执行与恢复共用退出确认规则，退出未确认时保留设备占用。领域续租、取消和写入覆盖继续按入口核验。 |
| 05 Outbox 事务 | 开放。APK、Automation、套件已查到领域 SQLite 内的收据，尚缺全业务覆盖证明。 |
| 06 Outbox 冲突与对账 | 开放。公共隔离和修复入口存在，APK 仍有专有修复路径。 |
| 07 实际退出与恢复 | 开放。停机、对账和断点恢复仍需实际链路验证。 |
| 08 知识与 APK 并发 | 部分整改。APK 公共凭据核查已补入写入及发布，知识导入跨存储边界待验证。 |
| 09 产物中断与补偿 | 公共发布同步暂存数据及目录元数据，并在发布前重新核对权限。套件解压在完成写入和回读同时遇到 SQLite 锁竞争时保留备份，重启后恢复旧目录。单机断电与远端发布待验收。 |
| 10 多设备 Claim | 部分复核。拒绝批量申请时保存独立的过期隔离且未占用空闲设备，相关回归通过。物理设备及别名的所有调用方仍需验证。 |
| 11 Claim 回收和旧回调 | 部分整改。单条和批量来源释放提交前重算过期状态，批量更新仅覆盖提供的凭证。旧别名释放路径待收口。 |
| 12 远端停止和失联 | 缺少退出证据的 Worker 重启回执保留执行 ID，已派发且退出未确认的 Tradefed 作业在失联宽限期结束后进入设备审核。SSH 与真实断链恢复待验收。 |
| 13 固件、GSI、AOA、ATS | 开放。设备副作用入口和实机权限待逐项验收。 |
| 14 设备守卫与错误语义 | 部分整改。公共空目标分支保留明确选择错误，删除 scrcpy 同义分支。其余入口及 CLI 对应关系待复核。 |
| 15 套件授权与文件安全 | 部分整改。人类主体依赖显式声明，身份在真实落盘前解析，发布前重新验证领域世代。远端执行权与路径边界待验收。 |
| 16 Cluster Port | 报告下载通过 Cluster 套件导出能力处理命令和传输。公共端口提供按资源划分的契约，设备、报告、ATS 与 Automation 的调用按能力核查。 |
| 17 跨业务内部依赖 | 部分复核。已检查公共层静态导入。完整跨业务状态访问仍需复核。 |
| 18 套件职责 | 开放。`transfers_api.py` 仍承担远端发布、恢复和路由编排。 |
| 19 诊断 | Assistant 与 HTTP 报告入口复用公开诊断服务。中断后重新取证，输入、模型及来源摘要一致时复用已完成的综合阶段。多故障批次和 APK 增强进度待恢复接入。 |
| 20 文件结构 | 开放。起始分支差异为空，基线全仓库职责和抽象仍需逐模块复核。 |
| 21 桌面和终端工作区 | 开放。需实测布局复用及实际会话释放。 |
| 22 Shell 运行时 | 开放。需确认全部页面与子 Tab 的首帧、Ready 和释放。 |
| 23 导航、刷新、焦点 | 部分整改。架构页使用公共导航契约，旧 Gerrit 和 Redmine handler 从生成快照移除。全部子 Tab 需要浏览器覆盖。 |
| 24 动态弹框 | 部分整改。晨报长阅览弹框的窄屏操作使用公共触控尺寸，已有 Chromium 回归。全弹框待验收。 |
| 25 Token 与尺寸 | 部分整改。架构图从共享字号单向派生，删除环状覆盖。其余视口和业务控件待验收。 |
| 26 首帧 | 开放。待执行全部 22 页逐帧和异步状态验收。 |
| 27 公共模板 | 部分整改。套件表头去掉重复表格盒模型，真实布局与动态控件待复验。 |
| 28 资源完整性 | 已修复基线过期摘要，现有生成器核对 352 条引用、0 过期、0 缺失。同一 HEAD 发布验证待执行。 |
| 29 Semgrep | 已重写架构图中的数字条件表达式。首轮扫描解析目标文件，随后发现本机终端环境透传问题并修复。完整扫描门禁待复验。 |
| 30 残留清理与 Diff | 部分整改。移除架构图环状变量、重复字号选择器、公共导航未用导出，并完成全仓单源底座（SHA-256 / 字节与时长格式化 / 剪贴板 / 时间源 / 观察收据）、`foundation/pinned_runtime.py` 统一 `scrcpy`/`jadx` 懒加载、同机固件硬链接 staging 快速通道、`build/service.py`、`automation/ui/build-config.js` 与 `shell-personal-knowledge.js` 拆解、ATS 锁前暂存与 SSH 取消退出围栏、Worker 流式下载哈希、租约心跳、多故障断点恢复、工作区与 Shell/Page 定时器及账号私有存储纳管、65 工具 MCP 参数 Schema 描述全量补齐及台账同频（`0.22.123`）。仍需最终 HEAD 的 CI 与实机复核。 |
| 31 实机 | 基线生产服务健康。最终 Runner、三档视口和授权物理设备待验收。 |
| 32 完整验收 | 开放。基线架构 8 项失败，本地专项回归和最终提交的 CI 状态分别记录。 |
| 33 Claim 批量事务 | 已实现并验证拒绝路径保存过期隔离，针对异常显式回滚可复用的内存 SQLite 连接。 |
| 34 产物持久化顺序 | 已实现暂存数据、恢复标记、可见目录的刷盘顺序，针对 I/O 错误及执行权撤销的故障注入待复验。 |
| 35 健康门禁回归 | 已按当前共享导航契约修正旧测试探针。启动任务类型仍从各领域模块注册，显式导入调用通过未使用代码扫描。 |
| 36 本机终端子进程 | 已隔离 Controller 环境变量并修复 PTY EOF 后跳过关闭的路径。本机 PTY 启动、环境及回收实测通过，完整远端生命周期待验收。 |
| 37 报告导出与传输状态 | Cluster 接管套件归档派发、轮询、文件路径限制和超时。保留已完成的 Worker 传输收据，报告只负责合并领域结果和日志。 |
| 38 主机桌面投屏窗口 | 现有实例的请求证据显示 VNC 就绪后已派发 scrcpy，投屏进程在首帧前退出。`945aa317f67dd17465fe83e06b4331dc5b9e5a8d` 修复本机投屏的 ADB 路径、SSH 标准输入分离、兼容版本的纯视频启动及画面就绪判定。设备专项 32 通过，现有实例重新部署和授权设备端到端验收仍待执行。 |
| 39 桌面 iframe 挂载顺序 | 快速加载 iframe 时，桌面会话先登记资源，再插入 DOM。Chromium 已复现原先的连接状态停留问题，布局切换保留同一个浏览上下文。 |

## 本地证据位置

日志和 JUnit 文件存于 `/tmp/gms-unification-03469/`。仅将可复核的结果摘要写入仓库。当前设备 Claim 验证命令为 `python -m pytest foundation/tests/test_device_claim_review.py features/cluster/tests/test_unified_device_claims.py features/cluster/tests/test_force_release_aoa.py features/automation/tests/test_resource_cleanup.py -q`，结果为 50 通过。

工作树 Chromium 专项为 5 通过、90 子测试通过，覆盖架构图八个视图、晨报窄屏阅览、22 页面强刷布局和纵向键盘导航。两个真实 ASGI 握手拒绝用例通过，保留 4403 断言。已为复跑区分本地工作树结果、注册 Runner 结果和现有生产实例结果。
