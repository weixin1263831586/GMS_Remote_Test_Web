from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from features.automation import register_run_system_event_port, register_worker_status_port
from features.cluster import register_cluster_port
from features.devices.inventory.host import register_devices_port
from features.email import (
    configure_attachment_resolver,
    configure_manager_provider,
)
from features.redmine import (
    configure_agent_factories,
    get_redmine_config_for_request,
)
from features.redmine.agent import RedmineAgent
from features.redmine.repository import RedmineAgentDB
from features.redmine.service import RedmineService
from features.reports import ReportAnalyzer, ReportFailureAnalyzer
from features.sdk import search_indexed_source
from foundation.ai import ModelGateway, get_model_gateway
from foundation.config import ConfigManager, RuntimeSettings, settings


def _universal_analyzer_factory(config: dict[str, Any] | None = None) -> ModelGateway:
    """Shared unified model gateway factory."""
    return get_model_gateway(config)


def _report_failure_analyzer_factory(config: dict[str, Any] | None = None) -> ReportFailureAnalyzer:
    """Report diagnosis with an injected Android source search provider."""
    if config is None:
        from foundation.config import config_manager

        config = config_manager.get_ai_config()

    def _codesearch_source_search(class_name: str) -> list[dict[str, Any]]:
        try:
            return search_indexed_source(class_name, max_results=3) or []
        except Exception:
            return []

    return ReportFailureAnalyzer(config, source_search=_codesearch_source_search)


def _wire_sdk_source_rank_hints() -> None:
    """把 android-internals wiki 命中转成 SDK 子仓排序提示（ADR 0014 闭环）。

    wiki 的 ``source_anchors``（repo/path）与机制章节名是强相关子仓的
    先验信号；经 ``features.sdk.source_repo_rank`` 注入，只影响
    ssh_git 全库检索的**排序**，不改变任何证据判定语义（wiki 保持
    background 级）。federated_search 自身永不抛异常；这里再兜一层，
    保证排序信号故障不可能阻塞 SDK 检索。
    """
    try:
        from features.knowledge.external import federated_search
        from features.sdk import (
            configure_codesearch_hints,
            configure_knowledge_hints,
        )
    except Exception:  # pragma: no cover - feature 缺失时保持未注入
        return

    def _hints(query: str) -> list[tuple[str, float]]:
        try:
            data = federated_search(query, limit=5)
        except Exception:
            return []
        hints: dict[str, float] = {}
        for hit in (data or {}).get("results") or []:
            anchors = hit.get("source_anchors") or []
            for anchor in anchors:
                repo = str((anchor or {}).get("repo") or "").strip()
                if not repo:
                    continue
                # 锚点 repo 可能是 AOSP 全名（platform/frameworks/base），
                # 取尾两段与相对路径前缀对齐。
                parts = repo.strip("/").split("/")
                rel = "/".join(parts[-2:]) if len(parts) >= 2 else parts[-1]
                hints[rel] = max(hints.get(rel, 0.0), 2.0)
                path = str((anchor or {}).get("path") or "").strip().strip("/")
                if path:
                    hints[path] = max(hints.get(path, 0.0), 1.5)
        return list(hints.items())

    configure_knowledge_hints(_hints)

    def _codesearch_hints(query: str) -> list[tuple[str, float]]:
        """OpenGrok 符号落点 → 仓前缀提示（权重最高：真实代码索引）。

        ``search_indexed_source`` 返回 dict 或 path/line 列表；两种形状都按路径
        前两段归一化成子仓相对前缀。任何异常静默降级（排序失败不得
        阻塞检索）。
        """
        try:
            results = search_indexed_source(str(query or ""), max_results=5) or []
        except Exception:
            return []
        hints: dict[str, float] = {}
        for item in results:
            path = ""
            if isinstance(item, dict):
                path = str(item.get("path") or "").strip()
            elif isinstance(item, (list, tuple)) and item:
                path = str(item[0] or "").strip()
            path = path.strip("/").lower()
            if not path:
                continue
            parts = path.split("/")
            if len(parts) >= 2:
                prefix = "/".join(parts[:2])
                hints[prefix] = max(hints.get(prefix, 0.0), 3.0)
        return list(hints.items())

    configure_codesearch_hints(_codesearch_hints)


@dataclass
class AppServices:
    config: ConfigManager
    settings: RuntimeSettings
    redmine: RedmineService


def register_local_worker_port() -> None:
    """Wire ``foundation.ports.local_worker`` to same-host ``worker.*`` modules.

    Uses late attribute lookup on the imported ``worker.*`` modules so tests
    that patch ``worker.device_actions.*`` or ``worker.suite_actions.*`` keep
    working transparently without coupling ``features/cluster/`` to ``worker/``.
    """
    from foundation.ports.local_worker import configure_local_worker_port

    def _aoa_capabilities():
        import worker.device_actions as da

        return da.aoa_capabilities()

    def _probe_devices(*, include_details: bool = False):
        import worker.device_actions as da

        return da.probe_devices(include_details=include_details)

    def _execute_device_action(action, devices, options, **kwargs):
        import worker.device_actions as da

        return da.execute_device_action(action, devices, options, **kwargs)

    def _browse_directory(path, *, default_path=None, allowed_roots=None):
        import worker.device_actions as da

        return da.browse_directory(path, default_path=default_path, allowed_roots=allowed_roots)

    def _scan_suite_roots(roots):
        import worker.suite_actions as sa

        return sa.scan_suite_roots(roots)

    def _tradefed_launcher_families(roots):
        import worker.suite_actions as sa

        return sa.tradefed_launcher_families(roots)

    def _execute_suite_action(config, payload):
        import worker.suite_actions as sa

        return sa.execute_suite_action(config, payload)

    def _prepare_suite_export(config, payload):
        import worker.suite_actions as sa

        return sa.prepare_suite_export(config, payload)

    def _import_suite_report(config, archive, target_suite_path, report_name):
        import worker.suite_actions as sa

        return sa.import_suite_report(config, archive, target_suite_path, report_name)

    def _read_runtime_config():
        import worker.config as wc

        return wc.read_runtime_config()

    def _update_runtime_config(updates):
        import worker.config as wc

        return wc.update_runtime_config(updates)

    configure_local_worker_port(
        aoa_capabilities=_aoa_capabilities,
        probe_devices=_probe_devices,
        execute_device_action=_execute_device_action,
        browse_directory=_browse_directory,
        scan_suite_roots=_scan_suite_roots,
        tradefed_launcher_families=_tradefed_launcher_families,
        execute_suite_action=_execute_suite_action,
        prepare_suite_export=_prepare_suite_export,
        import_suite_report=_import_suite_report,
        read_runtime_config=_read_runtime_config,
        update_runtime_config=_update_runtime_config,
    )


def _wire_cross_feature_services(runtime_settings: RuntimeSettings = settings) -> None:
    """Connect cross-feature seams that features cannot wire themselves.

    - cluster / automation: register the foundation access ports that
      devices / reports / system / test_execution / users consume.
    - local_worker: same-host Controller -> Worker delegators.
    - email: per-request owner config manager (SMTP credentials live in the
      redmine config tree).
    - redmine: per-owner agent analyzer factories (reports / assistant).
    - device locks: identity-aware owner display-name resolver.
    """
    register_cluster_port()
    register_local_worker_port()
    register_worker_status_port()
    register_run_system_event_port()
    register_devices_port()
    from features.gerrit import gerrit_config_manager, query_gerrit_dual_mode
    from features.gms.mainline_queries import configure_gerrit_match_access

    configure_gerrit_match_access(
        config_provider=lambda owner: gerrit_config_manager.for_owner(owner).get_gerrit_dashboard_config(),
        query_provider=query_gerrit_dual_mode,
    )
    _wire_sdk_source_rank_hints()
    from features.ops import register_ops_ports

    register_ops_ports()
    # 固件暂存（gms_firmware_uploads）不在通用上传临时根内，其回收策略
    # （重试窗口、进行中的烧写/merge 锁）属于 firmware 自身；无人值守清扫
    # 通过 port 触发，避免 ops 直接遍历另一个 feature 的暂存布局。
    from features.firmware import register_firmware_ports

    register_firmware_ports()
    # 依赖倒置：磁盘卫生需要"非终态 run 集合"保护暂存固件（fail-closed），
    # automation 经 foundation.ports.automation 反向提供，避免 ops→automation
    # 内部模块直连闭合跨 feature 依赖。
    from features.automation import get_automation_service
    from features.automation.repository import AutomationStore
    from foundation.ports.automation import configure_active_run_ids_provider

    def _active_automation_run_ids() -> set[str]:
        if runtime_settings.data_root.resolve() == settings.data_root.resolve():
            return set(get_automation_service().active_run_ids())
        store = AutomationStore(runtime_settings.data_root / "automation/automation.sqlite3")
        # 必须全量查询非终态任务：list_runs 的 limit 上限（500）会把更早
        # 入队/在途的任务漏掉，其暂存固件会被清理语义误判为可回收。
        return set(store.active_run_ids())

    configure_active_run_ids_provider(_active_automation_run_ids)
    configure_manager_provider(get_redmine_config_for_request)
    # 依赖倒置：报告附件解析（owner 校验 + ZIP 打包）由 reports
    # feature 提供，email 通过 provider 使用——避免 email→reports 直连
    # 闭合跨 feature 依赖环。
    from features.reports.files_api import resolve_report_attachments

    configure_attachment_resolver(resolve_report_attachments)
    configure_agent_factories(
        report_analyzer_factory=ReportAnalyzer,
        ai_analyzer_factory=_universal_analyzer_factory,
    )


def build_services(
    *,
    runtime_settings: RuntimeSettings | None = None,
) -> AppServices:
    selected = settings if runtime_settings is None else runtime_settings
    _wire_cross_feature_services(selected)
    redmine_repository = RedmineAgentDB(
        db_path=selected.data_root / "redmine/redmine.sqlite3",
        docs_dir=selected.data_root / "redmine/docs",
    )
    return AppServices(
        config=ConfigManager(project_root=selected.project_root),
        settings=selected,
        redmine=RedmineService(
            repository=redmine_repository,
            agent=RedmineAgent(
                redmine_repository,
                report_analyzer_factory=ReportAnalyzer,
                ai_analyzer_factory=_universal_analyzer_factory,
            ),
        ),
    )
