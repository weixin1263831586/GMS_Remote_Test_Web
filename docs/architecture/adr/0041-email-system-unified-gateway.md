# ADR-0041: 统一邮件系统网关与全局 SMTP 配置收口

- 状态：已采纳（Accepted）
- 关联代码：`features/email/`、`features/redmine/`、`features/automation/`、`features/ops/`、`features/gms/`、`tests/architecture/test_email_boundary.py`

## 背景

平台内存在多类外发邮件场景（手工通知、自动工坊汇总、无人值守运维告警、GMS 更新雷达摘要、Redmine 工单提醒）。早期演进中出现两类结构性问题：

1. **全局 SMTP 配置裂脑**：部分链路读取顶层 `smtp` 配置，部分历史链路仍直接读取 `redmine_dashboard.email`，导致修改一处配置后另一处静默失效或发信参数不一致。
2. **台账与重试断链**：Redmine 提醒等链路绕过统一出站台账直接发信，无法在统一邮件台账中追踪投递状态、错误原因或享受瞬时故障自动重试。

## 决策

1. **确立顶层 `smtp` 为唯一规范配置真源**：统一由 `features/email/` 解析 `configs/local/config.json` 的顶层 `smtp` 配置；仅在顶层 `smtp` 缺失时对历史 `redmine_dashboard.email` 执行只读兼容回退，写入端统一收口至顶层 `smtp`。
2. **统一五通道邮件网关与出站台账**：`manual`、`automation`、`ops`、`redmine_reminder`、`update_radar` 五个业务通道全部通过 `features/email/` 统一发送入口投递并写入统一 SQLite 出站台账，接入后台瞬时故障有界重试。
3. **提供连通性探针端点**：暴露 `POST /api/email/smtp/test` 供管理员在保存或排障时验证真实 SMTP 连接与认证状态。
4. **静态边界守卫**：新增 `tests/architecture/test_email_boundary.py`，禁止 `features/email/` 之外的业务模块直接导入 `smtplib` 或私自建立 SMTP 发送链路。

## 后果

- 全平台 SMTP 配置、探针、投递台账与失败重试收敛为单一权威实现，彻底消除配置裂脑与 Redmine 提醒台账断链。
- 旧部署升级无需手动迁移即可通过只读回退平稳运行，保存一次新配置即完成向顶层 `smtp` 切换。
- 业务接入与运维说明详见 [统一邮件系统](../../features/email.md)。
