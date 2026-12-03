# 0010. Actor 与 ResourceOwner 身份分离

- 状态: 已接受
- 日期: 2026-09-16
- 相关: ADR 0002（Feature/Foundation 边界）、ADR 0006（Agent Service 边界）

## 背景

平台同时存在两类主体：

- **人类用户**：`platform_users.id`（独立账号 ID；新建账号使用 `usr_` 加随机值）。
- **Agent Service Token**（ADR 0006）：认证后得到合成 principal id
  `agent:<token_id>`，其 token 记录里另有 `owner_user_id` 指回登记它的账号。

改造前，两处在“资源归属”语义上分裂：

| 位置 | 归属取值 |
| --- | --- |
| `owner_id_from_request()`（Redmine/KB 等 owner-scoped 数据） | `owner_user_id`（人类账号） |
| `principal_owner_id()`（Build/Cluster/Transfer 等） | `principal.id` = `agent:<token_id>` |

由此产生一个隐性危险：**Agent token 轮换会制造资源孤儿**。用 token A 创建的
Build 任务 owner 记为 `agent:agt_A`；轮换为 token B（`agent:agt_B`）后，同一
账号既看不到、也无法拥有该任务；审计日志里“谁创建的”与“谁拥有资源”也被混为一谈。

## 决策

把 principal 显式拆成两个身份，二者分别承载不同职责：

- `CurrentUser.id` / `actor_id` —— **acting principal**，审计归属身份，Agent 场景
  下是稳定的 `agent:<token_id>`（token 生命周期内不变）。
- `CurrentUser.resource_owner_id` —— **资源归属账号**，人类 principal 即其自身 id；
  Agent principal 即 token 的 `owner_user_id`。

配套规则：

1. `principal_owner_id(request)` 返回 `resource_owner_id`，供**新建资源的归属**使用。
2. 新增 `principal_actor_id(request)` 返回 `actor_id`，供**审计/溯源**使用。
3. `require_resource_owner*` 的归属比较改用 `resource_owner_id`：Agent token 可访问
   其登记账号拥有的资源，与 `owner_id_from_request()` 既有语义一致。
4. 人类 principal 的 `id == resource_owner_id`（dataclass 默认自填），行为不变。
5. 数据库里的归属列（`owner_user_id` / `owner_id` 等）继续存**账号 id**；Agent 的
   合成 id 只出现在审计字段，不进归属列。
6. APK 分析任务的保留数量上限按 `resource_owner_id` 分别计算；管理员与普通
   账号使用相同规则，其他账号的任务不占用本账号额度。达到上限时仅轮换本账号
   最旧的非分析中任务；分析中的任务及其他账号的结果保持不动。

## 后果

- Agent token 轮换/吊销后，账号仍拥有先前由其 Agent 创建的资源，不再产生孤儿。
- 审计与业务归属解耦：`created_by_actor_id`（审计）与 `owner_user_id`（业务）各司其职。
- 现有以人类账号 ID 归属的数据继续按该 ID 读取。历史 `agent:<token_id>`
  归属行需核对原账号并单独迁移，资源查询按当前账号 ID 分区。

## 测试

- `features/auth/tests/test_agent_tokens.py`：Agent principal 的
  `resource_owner_id == owner_user_id`、`actor_id == agent:<token_id>`。
- Build/Cluster toggle 测试：Agent 创建的资源 owner 为登记账号；轮换 token 后
  同账号仍可查询（ownership 不随 token 变化）。


## 浏览器登录与身份上下文

```mermaid
flowchart TD
    S[登录 / 注销 / 切换账号] --> I[IdentityContext]
    I --> U[User ID]
    I --> A[Actor ID]
    I --> O[Owner ID]
    I --> H[Host ID 独立主机适配]
    U --> P[权限与会话生命周期]
    A --> P
    O --> R[私有资源归属]
    H --> W[SSH / ADB / Worker 路由]
    P --> B[全业务模块]
    R --> B
    W --> B
    E[临时提权] --> P
    K[显式公共知识库] --> B
```

- 新建平台账号的主键与登录用户名、显示名称、IP 完全解耦；SSH 形态用户名仍用于凭据验证与主机连接，不能作为业务归属键。
- 已有账号的持久化主键不自动改写。旧数据若需保留，应先核对全部引用并独立迁移；开发环境可在备份后自行重新初始化。不在登录路径增加用户名/IP 资源回退。
- 人类临时提权只增加当前会话的授权，不修改角色、Actor 或 Owner；记录授权管理员及有效期。显式切换账号才轮换会话。
- Agent/Machine 必须具有明确账号 Owner。任务、设备占用及私有数据的所有权不随 token 轮换、浏览器切换而变化。
- 助理会话的目录、恢复锚点、对话记录和删除操作均校验同一个 Owner。删除会话后，旧监控或模型回调的记录不再持久化。
- 主 Shell、独立工作区和审批页加载同一浏览器会话脚本。文档绑定渲染时的 Actor，同源 API 的 fetch、进度上传和 WebSocket 携带该标识。Cookie 切换后，Controller 拒绝旧页面请求，页面重新加载。Actor 标识仅用于一致性校验，认证仍由 Cookie 完成。
- 工作区选择、上传恢复、查询条件和私有缓存使用账号命名空间。旧的全局私有缓存不自动导入。审计记录分别存储 User、Actor、Owner、Host 和授权管理员。
- 公共知识库采用专用公共归属；普通账号只读，不能通过临时提权读取管理员私有库。
- 最终验收须通过全量 CI、实际 Chromium 三账号切换及授权回归，真实设备、Worker 和外部服务另行验收；静态门禁不能替代实机结果。
