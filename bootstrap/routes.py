from __future__ import annotations

from fastapi import FastAPI

from bootstrap.dependencies import _report_failure_analyzer_factory
from features import knowledge
from features.apk import api as apk
from features.apk.runtime import configure_runtime as configure_apk_runtime
from features.apk.service import (
    cleanup_files,
    create_apk_task,
    normalize_apk_filename,
    safe_join,
)
from features.assistant import api as assistant
from features.auth import router as auth_router
from features.auth.api import configure_client_ssh_authenticator
from features.automation import api as automation
from features.automation.api import configure_automation_service
from features.automation.repository import AutomationStore
from features.automation.service import AutomationService
from features.build import api as build
from features.build.api import configure_build_service
from features.build.repository import BuildStore
from features.build.service import BuildService
from features.cluster import api as cluster
from features.cluster import get_cluster_service
from features.cluster.diagnosis_evidence import collect_report_artifacts
from features.cluster.jobs.cluster_test_execution import start_cluster_test
from features.devices import api as devices
from features.devices import integrations_api as device_integrations
from features.devices.configuration import config_explorer_api as device_config_explorer
from features.devices.configuration import config_override_api as device_config_override
from features.devices.runtime import configure_device_dependencies
from features.devices.serial import api as device_serial_console
from features.devices.support import get_or_create_user_state
from features.email import api as email
from features.firmware import api as firmware
from features.firmware.api_helpers import (
    lock_firmware_devices,
    release_firmware_devices,
)
from features.firmware.runtime import configure_runtime
from features.gerrit import api as gerrit_dashboard
from features.gerrit.config import config_manager as gerrit_config_manager
from features.gerrit.service import query_gerrit_dual_mode
from features.gms import api as gms_update_center
from features.gms.radar import router as gms_update_radar_router
from features.kkagent import config_api as model_config_api
from features.mcp import api as mcp_gateway
from features.ops import api as ops
from features.redmine import api as redmine
from features.redmine import apk_import_api as redmine_apk_import
from features.redmine import credentials_api as redmine_credentials
from features.redmine import statistics_api as redmine_statistics
from features.redmine import users_api as redmine_users_api
from features.redmine.api import configure_redmine_service
from features.redmine.daily_brief import api as redmine_daily_brief
from features.redmine.dashboard import (
    denormalize_redmine_dashboard_config,
    normalize_redmine_dashboard_profiles,
    normalize_redmine_stats_config,
)
from features.redmine.evidence import api as redmine_evidence
from features.redmine.evidence import search_api as redmine_evidence_search
from features.redmine.evidence.intelligent import collect_linked_issue_evidence
from features.redmine.knowledge import api as redmine_knowledge
from features.redmine.reply import api as redmine_reply
from features.reports import api as reports
from features.reports.dependencies import configure_report_dependencies
from features.sdk import source_api as system_sources
from features.sdk import source_manage_api as system_source_manage
from features.system import api as system
from features.system import assets, audit, health, integrations, notifications
from features.system.api import init_templates
from features.system.api_help import generate_help_or_continue
from features.system.host import desktop
from features.system.host.ssh import ssh_async_manager, ssh_manager
from features.system.host.terminal import api as terminal
from features.system.notifications import safe_websocket_send, store_notification
from features.system.state import global_state
from features.test_execution import api as tests
from features.test_execution.api import (
    make_empty_suite_target,
    resolve_suite_diagnosis_target,
)
from features.test_execution.runtime import (
    configure_test_execution_dependencies,
)
from features.test_execution.suite_tasks import SuiteTaskStore
from features.users import api as users
from features.users import (
    client_manager,
    get_client_id_from_request,
    get_client_ip,
    probe_windows_usbipd,
    resolve_tailscale_device_host,
)
from features.users.runtime import configure_user_dependencies
from foundation.config import (
    APK_MAX_FILE_SIZE,
    APK_MAX_SOURCE_FILE_SIZE,
    APK_MAX_TASKS,
    APK_UPLOAD_DIR,
    FIRMWARE_TRANSFER_TIMEOUT,
    JADX_PATH,
    JADX_TIMEOUT,
    MAX_LOG_ENTRIES,
    PROJECT_ROOT,
    config_manager,
)
from foundation.proc.processes import run_local_shell_command
from foundation.storage.files import FileUtils
from foundation.transfer import (
    TransferStore,
    configure_transfer_protocol,
    transfer_router,
)


ALL_ROUTERS = [
    assistant.router,
    model_config_api.router,
    assets.router,
    audit.router,
    auth_router,
    automation.router,
    automation.page_router,
    build.router,
    cluster.router,
    cluster.page_router,
    desktop.router,
    devices.router,
    device_config_explorer.router,
    device_config_override.router,
    device_integrations.router,
    device_serial_console.router,
    device_serial_console.page_router,
    email.router,
    firmware.router,
    apk.router,
    gerrit_dashboard.router,
    gerrit_dashboard.page_router,
    gms_update_center.router,
    gms_update_radar_router,
    health.router,
    integrations.router,
    notifications.router,
    ops.router,
    knowledge.router,
    knowledge.page_router,
    mcp_gateway.router,
    redmine.router,
    redmine_statistics.router,
    redmine_knowledge.router,
    redmine.page_router,
    redmine_users_api.router,
    redmine_evidence.router,
    redmine_evidence_search.router,
    redmine_daily_brief.router,
    redmine_credentials.router,
    redmine_apk_import.router,
    redmine_reply.router,
    reports.router,
    system.router,
    system_sources.router,
    system_source_manage.router,
    terminal.router,
    tests.router,
    transfer_router,
    users.router,
]


def configure_config_sections() -> None:
    config_manager.configure_section_normalizer(
        'redmine_stats',
        normalizer=normalize_redmine_stats_config,
        denormalizer=normalize_redmine_stats_config,
    )
    config_manager.configure_section_normalizer(
        'redmine_dashboard',
        normalizer=normalize_redmine_dashboard_profiles,
        denormalizer=denormalize_redmine_dashboard_config,
    )


def _resolve_device_manager():
    try:
        from features.devices.manager import device_manager

        return device_manager
    except Exception:
        return None


def include_routes(app: FastAPI, templates, services=None) -> None:
    if services is not None:
        cluster.configure_cluster(services.settings.data_root)
        from features.auth.access import require_authenticated_user_when_auth_required
        from features.cluster import authenticate_worker as authenticate_cluster_worker

        def _resolve_transfer_owner(request) -> str:
            worker_id = (request.headers.get("X-GMS-Worker-ID") or "").strip()
            if worker_id:
                authenticate_cluster_worker(
                    worker_id,
                    request.headers.get("Authorization"),
                )
                return f"worker:{worker_id}"
            user = require_authenticated_user_when_auth_required(request)
            if user is not None and getattr(user, "username", None):
                return f"user:{user.username}"
            return f"client:{get_client_id_from_request(request)}"

        configure_transfer_protocol(
            auth_resolver=_resolve_transfer_owner,
            store=TransferStore(services.settings.data_root / "transfers"),
        )
        configure_config_sections()
        configure_user_dependencies(
            config_manager=config_manager,
            data_root=services.settings.data_root,
            global_state=global_state,
            ssh_async_manager=ssh_async_manager,
            get_or_create_user_state=get_or_create_user_state,
        )
        configure_client_ssh_authenticator(client_manager.detect_username)
        # SDK 源码 provider：provider 列表只来自部署
        # 配置；result_id 签名密钥从 master secret 派生，重启后仍可验证。
        # 初始化收敛到 initialize_source_runtime（Worker/CLI 同源）。
        from features.sdk import initialize_source_runtime

        initialize_source_runtime(config_manager.load_config())
        configure_runtime(
            config_manager=config_manager,
            ssh_manager=ssh_manager,
            global_state=global_state,
            safe_websocket_send=safe_websocket_send,
            store_notification=store_notification,
            generate_help_or_continue=generate_help_or_continue,
            get_client_id_from_request=get_client_id_from_request,
            project_root=PROJECT_ROOT,
            firmware_transfer_timeout=FIRMWARE_TRANSFER_TIMEOUT,
            lock_firmware_devices=lock_firmware_devices,
            release_firmware_devices=release_firmware_devices,
        )
        configure_apk_runtime(
            config_manager=config_manager,
            global_state=global_state,
            apk_upload_dir=APK_UPLOAD_DIR,
            apk_max_tasks=APK_MAX_TASKS,
            apk_max_file_size=APK_MAX_FILE_SIZE,
            apk_max_source_file_size=APK_MAX_SOURCE_FILE_SIZE,
            jadx_path=JADX_PATH,
            jadx_timeout=JADX_TIMEOUT,
        )
        configure_device_dependencies(
            ssh_manager=ssh_manager,
            config_manager=config_manager,
            global_state=global_state,
            store_notification=store_notification,
            generate_help_or_continue=generate_help_or_continue,
            get_client_id_from_request=get_client_id_from_request,
            probe_windows_usbipd=probe_windows_usbipd,
            resolve_tailscale_device_host=resolve_tailscale_device_host,
            safe_websocket_send=safe_websocket_send,
            get_client_ip=get_client_ip,
            client_manager=client_manager,
            run_local_shell_command=run_local_shell_command,
            project_root=PROJECT_ROOT,
        )
        device_config_explorer.configure_config_explorer_dependencies(
            generate_help_or_continue=generate_help_or_continue,
            create_apk_task=create_apk_task,
            normalize_apk_filename=normalize_apk_filename,
            safe_join=safe_join,
            cleanup_files=cleanup_files,
        )
        configure_report_dependencies(
            file_utils=FileUtils,
            universal_analyzer_factory=_report_failure_analyzer_factory,
            resolve_suite_target=resolve_suite_diagnosis_target,
            make_empty_suite_target=make_empty_suite_target,
            collect_device_evidence=collect_report_artifacts,
            collect_issue_evidence=collect_linked_issue_evidence,
        )
        configure_test_execution_dependencies(
            config_manager=config_manager,
            ssh_manager=ssh_manager,
            global_state=global_state,
            project_root=services.settings.project_root,
            safe_websocket_send=safe_websocket_send,
            generate_help_or_continue=generate_help_or_continue,
            get_client_id_from_request=get_client_id_from_request,
            apk_max_file_size=APK_MAX_FILE_SIZE,
            apk_upload_dir=APK_UPLOAD_DIR,
            max_log_entries=MAX_LOG_ENTRIES,
            create_apk_task=create_apk_task,
            normalize_apk_filename=normalize_apk_filename,
            safe_join=safe_join,
            cleanup_files=cleanup_files,
            start_cluster_test=start_cluster_test,
            suite_task_store=SuiteTaskStore(
                services.settings.data_root
                / "test_execution/suite_tasks.sqlite3"
            ),
        )
        configure_redmine_service(services.redmine)
        from foundation.config.paths import automation_profiles_path, build_servers_path

        profiles_path = automation_profiles_path(services.settings.project_root)

        async def query_gerrit(owner_id: str, query: str, limit: int):
            config = gerrit_config_manager.for_owner(
                owner_id
            ).get_gerrit_dashboard_config()
            effective_query = query.strip() or 'status:open'
            if 'limit:' not in effective_query:
                effective_query = f'{effective_query} limit:{limit}'
            result = await query_gerrit_dual_mode(
                config,
                effective_query,
                max_changes=limit,
            )
            return result.get('items') or result.get('changes') or []

        configure_automation_service(
            AutomationService(
                store=AutomationStore(
                    services.settings.data_root
                    / 'automation/automation.sqlite3'
                ),
                profiles_path=profiles_path,
                gerrit_query=query_gerrit,
                device_manager=_resolve_device_manager(),
                cluster_provider=get_cluster_service,
            )
        )
        build_config_path = build_servers_path(services.settings.project_root)
        configure_build_service(
            BuildService(
                store=BuildStore(
                    services.settings.data_root / 'build/build.sqlite3'
                ),
                config_path=build_config_path,
            )
        )
    from features.assistant.executor import ActionExecutor
    from features.assistant.route_invocation import UNSUPPORTED_DIRECT_TOOLS
    from features.assistant.tools import registry as assistant_tool_registry

    mcp_gateway.configure_mcp_gateway(
        tool_registry=assistant_tool_registry,
        executor_factory=ActionExecutor,
        handler_names=ActionExecutor()._handlers.keys(),
        unsupported_tools=UNSUPPORTED_DIRECT_TOOLS,
    )
    init_templates(templates)
    app.state.shell_templates = templates
    for router in ALL_ROUTERS:
        app.include_router(router)
