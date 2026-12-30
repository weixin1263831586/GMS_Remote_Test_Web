# ADR 0042：双 MCP 服务长期定位与 Schema 单源策略

- **Status**: Accepted
- **Date**: 2026-12-29

## Context

仓库目前存在两套独立运行的 MCP（Model Context Protocol）服务入口：

1. **Controller 原生 HTTP MCP（`features/mcp/`，端点 `/mcp`）**：
   - 采用 Streamable HTTP 传输；
   - 直接投影 `features.assistant.tools.registry` 的工具定义（例如 `devices_list`、`reports_diagnose`）；
   - 运行在 Controller 进程内，面向远程 Web Agent、自动化编排及无需安装本地 CLI 的 MCP 客户端。

2. **本地 stdio CLI MCP（`agent/gms-remote-test/runtime/mcp_server.py`）**：
   - 采用 stdio 传输，随发行版 Agent 包（`plugins/gms-remote-test/` 镜像）分发；
   - 读取静态 `mcp-tool-schemas.json`（72 个 `gms_rt_*` 工具），通过本地 Shell CLI 调用 Controller REST API；
   - 面向开发者本机 IDE / 终端 Agent，支持离线版本守卫、参数校验与本机工作目录文件读写。

两者并存曾引发“是否应当强行合并为单一 MCP 进程”以及“工具 Schema 演进如何避免能力断层”的疑问。

## Decision

1. **明确双轨互补定位（不强行合并运行进程）**：
   - **`features/mcp/`（HTTP `/mcp`）**作为平台侧**权威服务端 MCP**，与私人助理（`features/assistant/`）共享同一套进程内工具注册表与 RBAC/ResourceOwner 鉴权上下文，适合远程多租户、后台自动化与零安装客户端。
   - **`agent/gms-remote-test/runtime/mcp_server.py`（stdio `gms_rt_*`）**作为客户端侧**发行版 CLI 适配层**，负责本地文件操作、CLI 子命令封装、版本契约守卫与跨网络环境重连；它不直接导入服务端内部模块，只消费受版本保护的公开 REST API。

2. **Schema 单源与漂移门禁策略**：
   - 服务端工具 Schema 唯一真源为 `features.assistant.tools.registry`；任何新增服务端能力先在该注册表登记，再按需暴露至 `/mcp`。
   - 客户端 `gms_rt_*` 工具 Schema 唯一真源为 `agent/gms-remote-test/runtime/cli/` 与 `mcp-tool-schemas.json`；`plugins/gms-remote-test/` 严格保持为只读生成镜像，不得手工修改。
   - 每次修改 CLI 命令或 MCP Schema 必须通过 `make agent-test`、`generate_cli_docs.py --check` 与 `audit_contract.py` 门禁验证 REST 契约与文档一致。

3. **演化与收敛边界**：
   - 当某项新能力**仅依赖 Controller 数据与权限**时，优先只接入 `features.assistant.tools.registry`（自动覆盖 Web 助理与 HTTP `/mcp`），仅在本地 CLI/IDE Agent 有明确工作流需求时同步补充 `gms_rt_*` 适配工具。
   - 禁止在两套 MCP 中各自维护相互矛盾的业务规则或权限校验；鉴权、所有权隔离与危险操作审批必须始终下沉至 Controller REST / 领域服务层。

## Consequences

- 消除了关于“两套 MCP 是历史遗留还是刻意分层”的歧义，开发与审计可直接依据本决策判断是否需要同步修改两端。
- 在不破坏已发行 `0.22.x` Agent 客户端契约的前提下，确保核心业务与权限边界保持单源。
- 未来若推出无 CLI 依赖的远程-only 客户端，可直接对接 `/mcp`，无需扩展 stdio 包装层。
