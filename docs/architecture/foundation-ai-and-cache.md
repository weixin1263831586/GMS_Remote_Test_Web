# 统一 AI 与本地缓存底座（`foundation/ai/` 与 `foundation/cache/`）

平台将跨业务域共享的大模型调用内核与本地缓存抽象统一下沉至 `foundation/` 层，消除历史上的业务域横向耦合与重复实现，并由架构边界测试长期守护。

## 1. 统一本地大模型内核（`foundation/ai/`）

在 [ADR-0040](adr/0040-foundation-ai-unified-kernel.md) 落地后，模型目录、直连 HTTP 传输、故障切换、健康探针与通用分析能力均下沉为底层基础设施，取代历史上的 `foundation/ai_runtime` 过渡层和分散在业务域中的客户端代码：

- **职责划分**：
  - `foundation/ai/`：承载唯一权威模型目录与规格注册表、路由与故障切换、HTTP 协议传输、通用 `UniversalAIAnalyzer` 以及模型健康探针。
  - `features/kkagent/`：专注作为模型目录管理 UI / API 门面（如 `/api/config/ai`）以及 kkagent headless 引擎编排，不再让其他业务域直接依赖其内部底层传输实现。
- **业务接入面**：`assistant`、`redmine`、`reports`、`diagnosis`、`knowledge`、`gms` 等六大业务域统一通过 `foundation/ai/` 公共契约调用大模型，共享同一份 `configs/local/config.json` 中的 `ai_models` 模型目录。
- **依赖方向与边界守卫**：
  - 严格维持 `features/* -> foundation/ai/` 单向依赖，`foundation/ai/` 严禁反向导入任何 `features/*` 模块。
  - `tests/architecture/test_ai_boundary.py` 静态校验全仓导入路径，阻止业务域绕过 `foundation/ai/` 自建大模型 HTTP 客户端或引用已退场的旧运行时模块。

## 2. 统一本地缓存底座（`foundation/cache/`）

为避免各业务模块各自维护散落的内存字典、无界缓存或不一致的过期策略，平台在 `foundation/cache/` 提供统一的本地缓存抽象：

- **统一语义**：提供有界容量、TTL 过期控制与线程安全的本地缓存原语，统一规范缓存键命名与失效清理。
- **边界守卫**：`tests/architecture/test_cache_boundary.py` 守护 `foundation/cache/` 的分层边界与调用约定，防止业务域退回无界全局字典或破坏依赖方向。

## 3. 相关文档

- [架构总览](overview.md)
- [AI 治理与诊断质量](ai-governance.md)
- [ADR-0002 Feature 与 Foundation 的包边界](adr/0002-feature-foundation-boundary.md)
- [ADR-0034 统一模型网关（历史记录，底层内核部分已由 ADR-0040 取代）](adr/0034-unified-model-gateway.md)
- [ADR-0040 统一本地大模型底层内核下沉至 `foundation/ai/`](adr/0040-foundation-ai-unified-kernel.md)
