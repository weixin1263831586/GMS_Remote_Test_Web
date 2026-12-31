# 废弃/移除 API 迁移说明

本页记录已从 Controller 移除的 HTTP API，供外部脚本、定时任务与既有
客户端迁移使用。仓库内调用残留由架构与契约测试保证为空；本页面向
**仓库外**的调用方——接口删除后，外部调用只会得到 404，本页回答
"是永久移除还是临时故障、有没有替代"。

规则：接口先在快照与文档中标记移除，删除提交必须同步更新本页；
每条记录保留被删接口、删除版本（commit）、原用途、替代路径与调用示例。

## 2026-11-14（commit 4151b19b "Clean up unused APIs and harden SDK evidence handling"）

### `GET /api/apk/doctor` — 已移除，无直接替代

- **原用途**：JADX/Java 环境健康检查（jadx 路径、版本探测、修复建议），
  供部署排障使用。
- **移除原因**：仓库内无调用方；环境健康属于部署时一次性检查，常驻
  API 暴露内部环境细节的收益为负。
- **迁移**：
  - 环境问题现在在**创建反编译任务时**以任务错误形式暴露：先上传 APK 或 JAR，再用
    `POST /api/apk/analyze/{task_id}` 启动反编译。JADX 或 Java 不可用时，
    通过任务状态查看原因。
  - 部署期环境自检使用 Agent 包的验收路径：
    `gms-agent doctor --json`（见 [Agent 安装](../agent/installation.md)），
    其中包含 kkagent 运行时依赖检查。
  - APK 分析状态用 `GET /api/apk/tasks` 观察（每个任务含 status/error）。

### `GET /api/cluster/suite-library/{filename}` — 已移除，有直接替代

- **原用途**：按文件名下载 Controller 套件库压缩包。
- **移除原因**：该路径允许任意 `filename` 直接定位磁盘文件，存在路径
  遍历面；已被带双重文件名校验的下载端点取代。
- **替代**：`GET /api/cluster/suite-library-download/{safe_filename}/{filename}`
  （`safe_filename` 是文件名的 URL 编码形式，服务端校验两者一致后才
  允许下载）。

  ```bash
  # 旧（已 404）：
  curl --cacert "$GMS_CURL_CA_CERT" "https://<controller>/api/cluster/suite-library/android-cts.zip"

  # 新：
  curl --cacert "$GMS_CURL_CA_CERT" -O "https://<controller>/api/cluster/suite-library-download/android-cts.zip/android-cts.zip"
  ```

  列出可用压缩包仍用 `GET /api/cluster/suite-library`；完整性校验用
  `POST /api/cluster/suite-library/{filename}/fingerprint`。

### `GET /api/agent/capabilities` — 已移除，无直接 HTTP 替代

- **原用途**：返回私人助理能力清单与完整工具目录（JSON），供外部
  概览 Agent 支持面。
- **移除原因**：仓库内无调用方；工具目录随 Agent 会话动态呈现，静态
  HTTP 快照与真实可用面漂移，容易被外部脚本当作稳定性契约。
- **迁移**：
  - 能力概览内置于**私人助理会话**：在会话里问"你能做什么"，
    Agent 返回基于当前注册表的能力说明（含页面跳转入口）。
  - 程序化查询 Agent 状态用 `GET /api/agent/sessions`（会话列表）与
    `GET /api/agent/sessions/{session_id}`（单会话含消息与步骤）。
  - Agent 部署验收沿用 `gms-agent doctor --json`。

## SN 烧写占位接口

`POST /api/burn/serial` 已移除。该入口没有对应的设备烧写实现，旧版只返回占位结果。
Web 页面和私人助理已移除对应的控件和工具。查询当前设备序列号可使用设备列表
或 `gms-rt-devices-list --json`。旧 `gms-rt-burn-serial` CLI 同步移除。

## 2026-12-31 冻结与退场矩阵（652 条 API / 4 套传输 / 固件烧写收口）

为阻止多轨接口继续扩张并引导调用方迁往统一主路径，下列遗留接口域处于**只减不增架构冻结**状态（受 `tests/architecture/test_legacy_surface_freeze.py` 门禁约束）：

| 领域 | 冻结 / 遗留接口 | 规范替代主路径 | 退场阶段 |
| :--- | :--- | :--- | :--- |
| 传输协议 | `POST /api/cluster/jobs/{job_id}/artifacts/uploads*`、`PUT .../chunks/{index}` | 统一分片上传 `POST /api/transfers` 协议家族（`POST /api/transfers` → `PUT /api/transfers/{id}/chunks/{i}` → `POST .../complete`） | 禁止新接入；存量完成迁移后移除 |
| 集群传输 | `GET/POST /api/cluster/transfers/{transfer_id}*` | `POST /api/transfers` 协议家族 + Worker staged execution | 仅保留历史结果/分析兼容读 |
| 烧写进度 | `GET /api/burn/upload-progress`（旧 `client_id` 轮询） | 统一传输状态查询 `GET /api/transfers/{transfer_id}` 与 Worker Job 进度 | 禁止新控件调用 |
| 单机测试 | `POST /api/test/start`、`POST /api/test/stop`、`POST /api/test/clean` | 自动工坊与集群调度 `/api/automation/runs`、`POST /api/cluster/jobs` | 单机直控退化为兼容入口 |
| 固件 / GSI 烧写 | `POST /api/burn/firmware`、`POST /api/burn/firmware/async`、`GET /api/burn/firmware/{operation_id}`、`POST /api/burn/gsi` | Worker Job 规范链路：`POST /api/cluster/firmware/preflight` → `POST /api/cluster/firmware/stage` → `POST /api/cluster/jobs`（Worker 侧 `flash_firmware` 执行） | Controller 直连 SSH 烧写模块同步冻结 |
| VPN 直控 | `GET /api/vpn/connections`、`GET /api/vpn/status`、`POST /api/vpn/connect`、`POST /api/vpn/disconnect` | Worker 侧托管网络与系统配置收敛 | 不再扩展单机 VPN 接口 |

> 约束说明：冻结名单仅允许随下线而**缩减**，不得在冻结前缀下新增路由或新增 Controller 直连 SSH 烧写模块。

## 维护

新增移除记录时：在对应小节写入被删接口、删除 commit、原用途、替代
路径与 curl 示例；有直接替代的端点必须给出可执行的新旧对照命令。
