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
