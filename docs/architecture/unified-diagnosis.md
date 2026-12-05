# 统一故障诊断服务

报告诊断 HTTP 路由与私人助理的报告失败分析共享 `features.reports.diagnose_report`。
该领域适配器授权后调用 `features.diagnosis.run_diagnosis`，并行收集证据，
等待结果后再分析。保留现有报告 API 与公共 DiagnosisReadModel。

证据收集状态只表示可用性，不等价于完整性。CodeSearch 路径是未验证的候选，
不能证明固件、套件与 Git commit 一致。报告模型使用已有失败输入、公开 CDD、
有界源码定位候选；不扩大私有附件、历史工单或设备日志的外发范围。
Worker 使用公共命令执行器，截断及超时不当作完整证据，上传失败不计入成功清单。

## 未完成的收口

故障指纹及聚类算法统一在 `foundation/failure_identity.py`，报告与 Redmine 共用。
Redmine 单号及晨报仍使用原有执行引擎和证据门禁。完整诊断记录、Owner 隔离的
持久化证据清单、任务租约与恢复、精确版本解析及构建 Manifest、设备/报告/
附件/反编译原文提供方、时间线、多失败聚类、补充取证循环尚未接入公共编排。
私人助理仍只选择首个失败用例。取消异步调用不等价于停止在途线程或远程模型。
必须通过真实报告、设备、工单及 Runner/CI 验收后才能标记完成。


## 报告关联的现场证据

报告诊断请求可使用稳定 report_id，服务端按当前 Owner 读取报告，沿可信
cluster_job_id/attempt_id 定位设备工件；复用 jobs.read/任务归属检查，
按原有 SHA256 校验有界日志读取，输出事件类型及行号，不将整份日志发送给模型。
同一任务的设备日志不等于当前用例的直接因果证据。设备工件名带设备标识，
避免同 Attempt 多台设备互相覆盖。关联 Redmine 工单时只在当前 Owner 的
保留快照内检索，复用原有 scope 与快照 revision 校验，返回引用而非原文。
这些关联均不声称覆盖完整；版本绑定、全量附件分析、精确时间线、诊断
持久化、Redmine 编排和真实设备验收仍是独立未完成任务。


## 公共门禁、版本与任务收口

通用 claim/reference 绑定与 confirmed 源码条件迁入 foundation/diagnosis_gate.py；
Redmine 保留工单专用门禁，报告使用公共保守结论策略。单号与晨报共享的
_analyze_one 经 run_diagnosis 执行必需预采集与原 Analyzer，保留既有预算、
取消、账本与 live owner 校验。版本比较迁入 foundation/diagnosis_version.py；
报告返回服务端构建/套件上下文，未取得 Manifest 和构件映射不声称精确。
稳定 Report ID 的任务写入 owner/actor 隔离 SQLite receipt，返回 diagnosis_id；
GET /api/reports/diagnosis/{diagnosis_id} 重验当前报告权限，只返回历史状态，
不重复保存原文。未实现跨证据版本自动复用、租约恢复、Redmine 账本持久化统一。

Controller 在持有运行目录排他锁的启动阶段对账上次进程遗留的 running 诊断收据，标记 failed 并明确记录 controller_restart 中断原因；不会重放模型请求或将未完成诊断伪装成成功。终态收据及属主/actor 访问约束保持不变。


## 诊断任务租约及批量分析

诊断任务具备持久化租约和心跳；未续租的任务标记 failed/lease_expired，
不自动重发可能已执行的模型请求。终态写入检查 Owner/Actor 与有效租约。
报告诊断阻塞线程复用公共 owned-thread，取消时先收口在途操作。
私人助理对同报告完全相同的失败输入分组，每次最多诊断5组并明确返回
遗漏组数；相似故障不自动共享根因。confirmed 门禁要求实际证据绑定。
尚缺可信构建 Manifest、完整原文联合分析和安全的跨任务结果复用。


版本上下文复用已校验 SHA256 的当前 Attempt getprop 工件，保留限定版本属性与引用；
多设备或报告指纹不一致明确标记冲突，不把运行时快照当成固件构建 Manifest。
套件版本匹配不能覆盖明确的 Git revision 冲突。
