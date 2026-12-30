# GMS Remote Test 文档

这里维护当前使用、部署、功能专题、架构决策与工程规范说明。产品概览见根 [README](../README.md)。

## 1. 部署与运维（`deployment/`）

| 主题 | 入口 | 范围 |
| --- | --- | --- |
| Controller 部署 | [快速安装](deployment/quick-install.md) | [生产服务](deployment/production.md)、[编译版独立部署](deployment/compiled-independent-install.md)、[配置与迁移](deployment/configuration.md) |
| Worker 与数据布局 | [Worker 节点](deployment/worker.md) | [运行时落盘路径](deployment/runtime-data-layout.md)、[VPN 代理管理](deployment/vpn-proxy-management.md)、[排障手册](deployment/troubleshooting.md) |
| 支持环境 | [Python / Ubuntu 支持矩阵](platform-support-matrix.md) | 当前 CI 基线、OCR 限制及升级迁移条件 |

## 2. 业务功能专题（`features/`）

| 主题 | 入口 | 范围 |
| --- | --- | --- |
| 自动工坊（ATS） | [运行管理与设备释放](features/automation.md) | 创建、测试计划、团队可读权限、追踪、重跑、设备预约释放 |
| 统一邮件系统 | [邮件网关与 SMTP 通道](features/email.md) | 全局 `smtp` 单一真源、五通道出站台账、连接探针与后台重试 |
| GMS 更新中心与雷达 | [统一扫描服务](features/gms-update/scanner.md) | [更新雷达监听与通知](features/gms-update/radar.md)、并发锁、扫描批次、差异记录与邮件汇总 |
| AOA 工作台 | [用户指南](features/aoa/user-guide.md) | [AOA 原理与实现](features/aoa/architecture.md)、命令编辑、回放、调试与刷机接续 |
| 设备接入与烧写 | [USB/IP 接入选型](features/devices/usbip-overview.md) | [ADB Proxy 对比](features/devices/adb-proxy-vs-usbip.md)、[烧写流程](features/devices/firmware-flashing.md)、[故障处理](features/devices/troubleshooting.md)、[Bootloader OEM 命令](features/devices/bootloader-oem-commands.md) |
| Redmine 晨报 | [每日晨报](features/redmine-daily-brief.md) | 账号配置、后台 Worker、诊断、进度、取消与统一提醒通道 |
| VPN 代理面板 | [Web VPN 代理面板](features/vpn-proxy-panel.md) | 代理状态观测、切换与控制面交互 |

## 3. Agent 与 CLI（`agent/`、`cli/`）

| 主题 | 入口 | 范围 |
| --- | --- | --- |
| Agent Runtime | [概览](agent/overview.md) | [安装](agent/installation.md)、[profile](agent/profiles.md)、[安全边界](agent/security-model.md)、[排障](agent/troubleshooting.md) |
| Agent 闭环诊断 | [Redmine → APK/SDK → 构建与设备](agent/redmine-to-device-diagnosis.md) | 证据链、CodeSearch/Wiki、受控编译/部署、串口与复测 |
| CLI 工具 | [约定与示例](cli/examples.md) | [生成的命令参考](cli/command-reference.md)（自动生成，禁止手改） |

## 4. 架构、安全与开发（`architecture/`、根目录）

- [架构总览](architecture/overview.md)：四角色拓扑、八视图 Mermaid 图源与核心子系统职责。
- [统一 AI 与本地缓存底座](architecture/foundation-ai-and-cache.md)：`foundation/ai/` 大模型内核、`foundation/storage/` 统一缓存层及架构边界守卫。
- [AI 治理与诊断质量](architecture/ai-governance.md)：执行账本、证据门禁、失败身份与质量门禁。
- [统一故障诊断服务](architecture/unified-diagnosis.md)：报告与 Redmine 晨报共享诊断编排、证据门禁与收据复用。
- [PDF 文档解析器](architecture/pdf-document-parser.md)：原生/扫描 PDF 解析流水线、保真校验与进度契约。
- [页面加载生命周期](architecture/page-load-lifecycle.md)：Shell 与独立页资源加载顺序、定时器托管与销毁契约。
- [发布版本所有权](architecture/release-version-ownership.md)：平台与 Agent 版本号单一真源及同步校验。
- [ADR 索引](architecture/adr/README.md)：不可变历史架构决策账本（0001–0041）。
- [平台安全模型](security.md)与[开发指南](development.md)。

## 5. 前端 UI 契约（`ui/`）

- [全局字体与排版体系](ui/typography.md)：中英文字体栈、字号阶梯与等宽数据规范。
- [全局 UI 尺寸与控件间距契约](ui/sizing.md)：`web/static/css/ui-sizing.css` 单一真源（`--ui-page-edge`、`--ui-spacing-*`、控件高度与表格行高）。
- [弹框视觉与布局契约](ui/modal-style.md)：共享切角框架、内容级验收及缓存版本同步。
- [全局图标和操作文案规范](ui/icon-semantics.md)：图标颜色、操作语义、状态和测试界面约定。

## 6. 综合参考与迁移（`reference/`）

- [废弃/移除 API 迁移说明](reference/api-deprecations.md)：外部脚本的迁移指引、替代路径与 curl 对照。
- [项目说明手册](reference/project-manual.md)：平台定位、完整能力矩阵、底层底座与运维速查。
- [项目汇报演示稿（HTML）](reference/briefing-deck.html)：离线 14 页 16:9 汇报演示稿。

## 维护规则

- 操作路径、配置和能力以当前源码为准；修改相关 UI、权限、接口或加载顺序时同步说明。
- `cli/command-reference.md` 由 `python3 tools/scripts/docs/generate_cli_docs.py` 生成，禁止手改；`tests/contract/test_cli_docs_drift.py` 检查漂移。
- Agent 包的手工维护源位于 `agent/gms-remote-test/`；插件副本通过 sync 工具生成。安装包使用说明与开发源码流程分别维护，生成路径见 [Agent 概览](agent/overview.md)。
- 新 ADR 加入索引；决策被替代时保留原决策和后继指针，操作指南只介绍当前行为。
- 现行指南只说明当前行为、操作、必要约束与验收方法；所有站内相对链接由 `tests/architecture/test_docs_links.py` 自动守卫。
