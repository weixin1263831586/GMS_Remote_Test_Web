# ADR-0040: 统一本地大模型底层内核下沉至 `foundation/ai/`

- 状态：已采纳（Accepted）
- 取代：[ADR-0034](0034-unified-model-gateway.md)（底层模型目录、HTTP 传输、通用分析器与健康探针归属部分；`features/kkagent/` 保留管理 UI/API 门面与 headless 引擎职责）
- 关联代码：`foundation/ai/`、`features/kkagent/`、`bootstrap/dependencies.py`、`tests/architecture/test_ai_boundary.py`

## 背景

[ADR-0034](0034-unified-model-gateway.md) 将模型目录、直连 HTTP 通道与 `UniversalAIAnalyzer` 收敛至 `features/kkagent/`，解决了早期双链模型配置漂移问题。但随着 `assistant`、`redmine`、`reports`、`diagnosis`、`knowledge`、`gms` 六大业务域全面接入本地大模型，底层调用能力留在 `features/` 层暴露出新的架构矛盾：

1. 业务域之间产生了事实上的横向强依赖（多个 `features/*` 依赖 `features/kkagent` 的底层传输与模型规格对象），与 [ADR-0002](0002-feature-foundation-boundary.md)“跨业务域共享基础设施下沉至 `foundation/`”的分层原则存在张力。
2. 过渡期引入的 `foundation/ai_runtime` 与 `features/kkagent` 并存，导致部分调用链路入口分散、职责边界不够清晰。

## 决策

1. **建立 `foundation/ai/` 统一底层内核**：将模型目录与规格注册表、路由与故障切换、HTTP 协议客户端、通用 `UniversalAIAnalyzer` 及健康探针统一下沉至 `foundation/ai/`。
2. **退场过渡层与业务全面迁移**：移除历史 `foundation/ai_runtime` 过渡模块；六大业务域统一迁移至 `foundation/ai/` 公共导出面，由 `bootstrap/dependencies.py` 注入实例。
3. **收窄 `features/kkagent/` 职责**：`features/kkagent/` 收敛为模型配置管理 UI/API 门面（如 `/api/config/ai`）与 kkagent headless 引擎编排，不再承担通用模型传输底座职责。
4. **静态边界守卫**：新增 `tests/architecture/test_ai_boundary.py`，强制约束 `foundation/ai/` 不得反向导入 `features/`，且各业务域不得绕过统一内核自建大模型 HTTP 调用栈。

## 后果

- 平台依赖拓扑回归清晰的 `features/* -> foundation/ai/` 单向分层，消除跨业务域大模型底座耦合。
- `configs/local/config.json` 中的 `ai_models` 继续作为唯一模型目录真源，API/UI 契约保持向后兼容。
- 后续新增 AI 业务能力只需接入 `foundation/ai/` 即可自动获得统一路由、脱敏、探针与故障切换能力。
