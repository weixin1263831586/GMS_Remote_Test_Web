# 运行时落盘路径

本文列出本安装实际运行时会在磁盘上产生并保留的文件位置。目标是**一个可清理
的根**：本机 Controller 与同机 Worker 的全部运行数据都落在
`<project>/data/` 之下（可用 `GMS_DATA_ROOT` 整体迁移）。

远端 Worker、远端测试主机与 Android 设备上的路径**不受此约定约束**，它们各
自持有自己的磁盘（见文末）。

## 根路径与环境变量

| 变量 | 默认值 | 作用 |
| --- | --- | --- |
| `GMS_DATA_ROOT` | `<project>/data` | 全部运行时数据的唯一根 |
| `GMS_CONFIG_ROOT` | `<project>/configs` | 部署配置与密钥根 |
| `GMS_UPLOAD_DIR` | `<data_root>/uploads` | 上传临时基目录覆盖 |
| `GMS_WORKER_DATA_ROOT` | `<data_root>/worker` | Worker 数据根覆盖 |
| `GMS_TEST_LOG_ROOT` | `<data_root>/tmp/test-logs` | 人工保存的测试日志 |
| `GMS_REPORT_TEMP_DIR` | `<data_root>/tmp/gms_report` | 报告解析 workspace |

路径解析的唯一入口是 `foundation/config/paths.py`
（`runtime_data_root` / `runtime_tmp_root` / `make_runtime_scratch_dir`）与
`foundation/transfer/uploads.py::upload_temp_root`。业务代码不应再自行拼 `tempfile` 或
`Path.home()`。

## data 目录分类

| 路径 | 内容 | 回收时机 |
| --- | --- | --- |
| `transfers/{sessions,blobs}/` | 统一 CAS 大文件传输会话与只读 Blob 池（固件/APK/套件/终端/集群共用） | 每小时 `disk_hygiene` 过期清扫（24h 窗口） |
| `uploads/gms_uploads/` | 终端/通用分片上传会话 | 每小时 `disk_hygiene` 过期清扫 |
| `uploads/gms_firmware_uploads/` | 旧版固件分片残留暂存（向后兼容统计） | 每小时 staging janitor（24h 窗口） |
| `apk_uploads/` | APK 原包与 JADX 反编译产物 | 按任务数配额淘汰（`APK_MAX_TASKS`） |
| `automation/artifact-stage/` | 自动化暂存固件 | 非终态 run 受保护，需管理员显式清理 |
| `cluster/{firmware,artifacts,artifact-uploads,transfers}/` | 集群测试产物与传输暂存 | 任务终态 ACK 后回收 |
| `worker/` | 本机 Worker：`jobs/`、`report-copies/`、`firmware/`、`tasks/`、`worker.sqlite3` | Worker 任务终态后自行回收 |
| `tmp/` | 报告解析 workspace、suite 打包暂存、日志下载、agent 沙箱 home | 每小时按顶层目录 mtime 回收 |
| `reports/` | 报告索引 | 历史保留 |
| `redmine/` | 证据快照、附件、Markdown 报告、SQLite | 快照策略 + 历史保留 |
| `knowledge/` | 内部知识库与外部索引 SQLite | 业务数据，不按年龄删除 |
| `devices_console/logs/` | 设备串口日志 | 活跃串口写入触发保留期清理 |
| `config_explorer_cache/` | 配置浏览缓存 | 缓存管理 |
| `security_audit*.json` | 安全审计日志及轮换文件 | 日志轮换，须保持审计完整性 |
| `settings/` | 运行时偏好（`preferences.json`、`user_tools.json`）及 Agent 发布身份账本（`agent-publications.sqlite3`） | 业务配置及持久发布元数据，不按年龄清理 |

Agent 发布身份账本记录版本与首次发布 SHA-256 的不可变绑定，独立于历史 ZIP 产物。服务重启、源码/编译版部署切换及历史包清理均不得删除或重建账本；升级和数据根迁移必须保留它。首次部署只能从当时可信的包建立绑定；若已有历史发布，须保留并核对原发布摘要，不能凭新包推断旧摘要。账本损坏时拒绝发布，使用可信备份恢复。

## 需要人工清理的位置

以下位置不在无人值守清扫范围内，需按需人工处理：

- `apk_uploads/`：只有任务配额淘汰，没有时间上限。
- `automation/artifact-stage/`：完整镜像可能被排队回放引用，只能显式清理。
- `redmine/`、`knowledge/`：业务与证据数据，任何按年龄删除都会丢证据。
- `data/worker/report-copies/`：由 Worker 按任务生命周期管理。

## 配置与密钥

| 路径 | 内容 |
| --- | --- |
| `configs/local/` | 部署配置（`config.json`、`environment.json`、`cluster.json`） |
| `configs/secrets/` | Worker Token、证书（`certs/`）、密钥环境变量 |
| `~/.local/state/gms-remote-test/<profile>.token` | Agent 服务令牌（0600） |
| `~/.config/gms-worker/` | 本机 Worker 配置、Token 与 Controller CA |

**不要把 `configs/` 或 `data/` 提交到版本库。**

## 远端路径（不受本约定约束）

这些路径由对应主机的运维方管理，Controller 只通过 SSH 访问：

| 主机 | 路径 | 内容 |
| --- | --- | --- |
| 远端 Worker | `<其 data_root>/jobs/` 等 | 该 Worker 自己的任务数据 |
| 远端测试主机 | `/tmp/scrcpy_<serial>.log` | scrcpy 会话日志 |
| 远端测试主机 | `/tmp/gms-apk-<id>/`、`/tmp/gms-identity-*` | 装机与身份校验中转 |
| 远端测试主机 | `~/GMS-Suite/tmp/` | **终端拖拽上传的默认落点** |
| 远端测试主机 | `/tmp/usbipd-gms.log`、`/tmp/usbipd-gms-upload` | USB/IP 服务日志与二进制 |
| Android 设备 | `/data/local/tmp/` | 设备侧中转文件 |

终端拖拽上传默认写到 SSH 用户的 `~/GMS-Suite/tmp/`——单个可整体清理的目录，
而不是散落在 `$HOME` 根下。终端里可以显式指定目标目录来改落点。

## 校验方式

安全审计页面的磁盘清单（`GET /api/security-audit/disk-artifacts`）按上表分类统计，未匹配到具体
分类的 data 内容会归入「Controller 其他数据」。确认所有落点都在 data 树内：

```bash
PYTHONPATH=. python - <<'PY'
from pathlib import Path
from foundation.config.paths import runtime_data_root, runtime_tmp_root
from foundation.transfer.uploads import upload_temp_root
from worker.config import _default_worker_data_root

data = runtime_data_root('.').resolve()
for label, path in {
    'tmp': runtime_tmp_root(),
    'uploads': upload_temp_root(),
    'firmware': upload_temp_root('gms_firmware_uploads'),
    'worker': _default_worker_data_root(),
}.items():
    print(label, Path(path).resolve().is_relative_to(data), path)
PY
```
