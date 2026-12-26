# 统一邮件系统（`features/email/`）

平台所有邮件发送、SMTP 配置解析、连接探针、出站台账记录与瞬时故障后台重试均收敛至 `features/email/` 统一邮件网关。业务域禁止绕过网关直接构造 `smtplib` 连接或维护独立的 SMTP 凭据配置。

## 1. 全局 SMTP 单一配置真源

- **规范配置键**：`configs/local/config.json` 顶层 `smtp` 对象（`host`、`port`、`username`、`password`、`use_tls`、`use_ssl`、`from_addr`、`from_name`、`timeout_seconds` 等）。
- **兼容回退**：当顶层 `smtp` 未配置时，配置解析层自动只读回退至历史 `redmine_dashboard.email` 字段以兼容旧部署；管理员通过 Web 或 API 保存配置时统一写入顶层 `smtp`，不再产生配置裂脑。
- **连通性探针**：管理员可调用 `POST /api/email/smtp/test` 执行真实 SMTP 握手与认证探针（可选校验收件人投递），及时发现端口、TLS/SSL 模式或凭据错误。

配置字段与迁移说明见 [配置与迁移](../deployment/configuration.md)。

## 2. 五大业务通道与统一出站台账

所有邮件请求经 `features/email/` 统一服务入口投递，并写入 SQLite 统一出站台账（记录收件人、主题、通道类型、状态、错误原因、重试次数及原始 UTC 时间戳）：

| 通道标识 | 业务来源 | 典型场景 |
| --- | --- | --- |
| `manual` | Web 运维 / 管理端手工发送 | 测试邮件与管理员手动通知 |
| `automation` | 自动工坊（`features/automation/`） | 流水线完成、失败或阻塞汇总通知 |
| `ops` | 无人值守运维底座（`features/ops/`） | 磁盘空间告警、看门狗异常与运维日报 |
| `redmine_reminder` | Redmine 后台服务（`features/redmine/`） | 工单 SLA 提醒、未处理工单通知与每日晨报提醒 |
| `update_radar` | GMS 更新雷达（`features/gms/`） | 每日全量扫描差异汇总与高优安全更新通知 |

- **时间契约**：邮件台账界面按浏览器本地时区展示发送时间，悬停提示与 CSV 导出保留原始 ISO 8601 UTC 时间戳。
- **失败重试**：针对网络抖动、瞬时连接超时或 4xx 临时拒收等可恢复故障，后台重试器按有界退避策略自动重投，并更新台账终态；永久配置错误或认证失败直接标记失败并保留脱敏错误信息。

## 3. 架构边界与自动化守卫

- **边界守卫**：`tests/architecture/test_email_boundary.py` 通过静态扫描约束全仓邮件接入点：
  - 禁止 `features/email/` 之外的业务模块直接导入 `smtplib` 或私自建立 SMTP 连接。
  - 禁止各业务域自行读取底层 SMTP 密钥或跳过统一出站台账直接发信。
- **决策记录**：完整重构背景与边界约定见 [ADR-0041 统一邮件系统网关与全局 SMTP 配置收口](../architecture/adr/0041-email-system-unified-gateway.md)。
- **关联专题**：[GMS 更新雷达](gms-update/radar.md)、[Redmine 每日晨报](redmine-daily-brief.md)、[自动工坊](automation.md)。
