# 页面加载生命周期

## 实际调用链

首次进入和 F5 的 DOMContentLoaded 启动经 shell-main 调用 switchPage，手动导航使用同一入口。early-boot 只负责预渲染及明确的强制刷新页签策略，不再独立创建 iframe。认证就绪事件不等待完整客户端配置；依赖配置的业务仍需自行等待必要数据。

```mermaid
flowchart TD
  A[登录身份与文档生命周期] --> B[switchPage]
  B --> C[Shell 固定布局]
  B --> D[认证后加载 iframe]
  D --> E[EmbeddedWorkspace markReady]
  C --> F[Page initialization]
  E --> G[Embedded initial data]
  F --> H[Page signal and disposal]
  G --> I[View read cancellation]
  H --> J[Task or session lifetime remains independent]
  I --> J
```

Shell 的 layoutState 与 initState 分开；内嵌页通过 markReady 报告固定布局，通过 trackInitialData 记录首轮任务是否结束。settled 不等同每个接口成功。等待子页信号超时后只标记 degraded，不能伪造 surfaceReadyReceived。GMS 助手先由同源本地启动壳报告布局就绪，再通过独立 iframe 导航至配置的原始 BrowserRouter 路径。上游加载失败或超时进入 error 并允许重试，不将文档加载等同于 SPA 内部所有接口已就绪。

GmsPageLifecycle 的页面信号组合文档身份取消信号；onDispose 可登记页面专属资源。EmbeddedWorkspace 的 activateView / beginViewRequest 用于明确归属当前视图的读取请求（目前主要 Gerrit 与 Redmine 看板、工单列表）。视图替换、iframe 隐藏及文档离开取消这些读取，不取消服务端测试、上传、解析、SSH/VNC 或其他明确归属于任务和会话的资源。原有业务层 generation 校验仍负责各自的结果归属。

## 验收

浏览器回归覆盖配置阻塞时的硬刷新、15 个 Shell 页面 100 次激活与取消、内嵌页的视图请求替换与隐藏，以及五个业务 iframe 接口阻塞时的固定布局。上述测试是接入和回归门禁，不等同全 22 页在真实局域网环境达到 500ms，亦不等同所有资源、业务 Tab 和错误路径均完成验收。真实性能、资源长时间增长、外部助手代理、剩余独立业务请求需要专项实测。


ATS 使用公共 initialDataState；首轮读取失败保留错误状态及刷新重试入口，创建操作保持禁用。APK 权限、源码读取使用视图信号及任务身份检查，报告诊断使用结果代数检查，等待计时器随页面暂停与恢复。新增 22 页 Chromium 禁用缓存重载测量记录（500ms 为目标，实际值由 Runner 输出），并比较固定标题栏坐标。该测量不是所有动态子区域或长时间泄漏的完整证明。

APK 工作台的 Manifest、权限、目录、文件、定义和搜索读取通过 browser-session 的 keyed request scope 注册；同键替换取消旧请求，finally 只释放当前登记。任务切换清理旧读取，源码查询同时受子 Tab 信号约束。任务进度和完成通知仍独立于页面读取。

报告诊断与源码增强复用同一按键请求作用域。替换报告、清除工作区、重新诊断会取消旧请求；最小化诊断工作台不等于取消任务。套件导入 APK 复用任务面板重置，异步源码增强绑定原诊断对象，禁止向后续报告写入旧源码结果。

普通上传与分片上传透传调用方取消信号。并发分片失败后先取消并等待同批请求退出，再向调用方返回原始错误；提权续传不得与上一批仍在运行的上传请求重叠。重试退避响应取消，文档身份失效不再启动下一批。

Gerrit 与 Redmine 的 EmbeddedWorkspace 不再维护独立 AbortController Map，直接复用 browser-session 的 keyed request scope。个人/部门/项目统计及工单/变更查询共七个读取入口在 finally 按原信号解除登记，旧请求完成不会删除新请求；切换视图仅取消尚未结束的请求。既有业务结果代数、账号生命周期与错误展示保持不变。

ATS 详情时间线、链路抽屉和构建日志接入 browser-session 按键请求作用域。同键替换、切换工作流面板、隐藏页面及关闭链路抽屉取消对应读取，finally 仅解除自己的登记；读取返回和密码确认后再次校验信号，旧请求不得打开抽屉或更新新选择。主动提交的构建密码不按读取取消重放，首轮依赖预取及各列表独立刷新仍需进一步收敛。

ATS 运行列表、测试计划、构建列表、统计、Worker 与运维三类读取统一使用同一按键请求作用域，删除列表专有 request generation。同键替换与视图离开不接受迟到结果；首轮必要预取仍归属文档，切换 Tab 不取消首轮列表依赖。轮询与手动刷新在工作区切换后停止后续旧视图读取；取消不记为首轮成功。设备与套件等向导依赖仍有独立读取链，待专项覆盖。

ATS 设备、套件、Worker、Profile、构建配置、SDK 源目录及工作区上下文读取接入同一按键请求作用域。设备回读只恢复匹配 Worker 的选择，不再递归触发整个上下文读取；切换 Worker 后旧结果不得覆盖新设备与套件。首轮预取由根信号串联阶段，隐藏时取消后不继续发起下一批，恢复可见后仅自动重试取消的首轮；普通失败由刷新重试。真实远端发现命令和提交任务仍有独立业务执行生命周期。

## 公共星轨加载动画及首屏请求优化

恢复原公共星轨动画及 Shell/业务视图的舞台交接方式；ATS 列表与告警、
Redmine/Gerrit 统计及 Cluster 概览继续复用 `setLoadingOrbit(..., true)`。
Cluster 管理表格保留数据行骨架。已有数据刷新保留内容，公共 markReady
与 trackInitialData 的语义不变。

ATS 首轮任务列表与统计独立于 SDK/Worker/套件发现优先请求，向导依赖
随后预取；保留原有取消、错误及重试约束。Lunch Target 扫描统一使用
现有按钮的公共忙碌状态，只有实际错误才展示诊断行。
