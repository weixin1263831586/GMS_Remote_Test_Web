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

Shell 的 layoutState 与 initState 分开；内嵌页通过 markReady 报告固定布局，通过 trackInitialData 记录首轮任务是否结束。settled 不等同每个接口成功。等待子页信号超时后只标记 degraded，不能伪造 surfaceReadyReceived。外部 GMS 助手仍由代理及实际文档加载状态决定，不声称掌握上游 SPA 的内部生命周期。

GmsPageLifecycle 的页面信号组合文档身份取消信号；onDispose 可登记页面专属资源。EmbeddedWorkspace 的 activateView / beginViewRequest 用于明确归属当前视图的读取请求（目前主要 Gerrit 与 Redmine 看板、工单列表）。视图替换、iframe 隐藏及文档离开取消这些读取，不取消服务端测试、上传、解析、SSH/VNC 或其他明确归属于任务和会话的资源。原有业务层 generation 校验仍负责各自的结果归属。

## 验收

浏览器回归覆盖配置阻塞时的硬刷新、15 个 Shell 页面 100 次激活与取消、内嵌页的视图请求替换与隐藏，以及五个业务 iframe 接口阻塞时的固定布局。上述测试是接入和回归门禁，不等同全 22 页在真实局域网环境达到 500ms，亦不等同所有资源、业务 Tab 和错误路径均完成验收。真实性能、资源长时间增长、外部助手代理、剩余独立业务请求需要专项实测。

