"""Regression gates for account-scoped private data and session ownership."""
import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def test_website_storage_only_uses_account_owner():
    tree = ast.parse((ROOT / "features/system/tools_data_api.py").read_text(encoding="utf-8"))
    calls = [node.func.id for node in ast.walk(tree)
             if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)]
    assert "owner_id_from_request" in calls
    assert "get_client_display_id_from_request" not in calls
    assert "get_client_id_from_request" not in calls


def test_assistant_explicit_owner_is_not_overridden_by_actor():
    from features.assistant.session_registry import session_owned_by

    assert session_owned_by({"owner_id": "alice", "client_id": "agent:x"}, "alice")
    assert not session_owned_by({"owner_id": "alice", "client_id": "agent:x"}, "bob")
    assert not session_owned_by({"client_id": "alice"}, "alice")
    assert not session_owned_by({"owner_id": "alice", "client_id": "agent:x"}, "")


def test_sensitive_browser_state_uses_account_storage():
    private_keys = {
        "web/static/js/pages/conversational-agent.js": ("gms_agent_session_id", "gms_agent_input_history"),
        "web/static/js/shell/shell-workspace.js": ("gms_host_workspace",),
        "web/static/js/shell/shell-terminal-workspace.js": ("gms_terminal_workspace",),
        "web/static/js/shell/shell-terminal.js": ("gms_terminal_worker",),
        "web/static/js/pages/test-control.js": ("active_cluster_job",),
        "web/static/js/shell/status-polling.js": ("active_cluster_job", "pyudev_warning_shown"),
        "web/static/js/shell/workspace-devices.js": ("active_cluster_job",),
        "web/static/js/shell/logging.js": ("gms-log-max-entries",),
        "web/static/js/shell/system-settings.js": ("gms-log-history-limit", "gms-log-max-entries"),
    }
    import re

    for path, keys in private_keys.items():
        source = (ROOT / path).read_text(encoding="utf-8")
        for key in keys:
            pattern = rf"""(?:localStorage|sessionStorage)\.(?:getItem|setItem|removeItem)\(\s*['"]{key}['"]"""
            assert not re.search(pattern, source), (path, key)
        assert any(name in source for name in (
            "gmsReadPrivateStorage", "gmsWritePrivateStorage", "gmsRemovePrivateStorage",
            "GmsPageRefresh.tabs.readState", "GmsPageRefresh.tabs.writeState",
            "GmsPageRefresh.tabs.read", "GmsPageRefresh.tabs.write",
        )), path
    owner = (ROOT / "web/static/js/browser-session.js").read_text(encoding="utf-8")
    assert "window.gmsReadPrivateStorage(key, session)" in owner
    assert "window.gmsWritePrivateStorage(key, JSON.stringify(value), session)" in owner


def test_business_identity_adapters_delegate_to_public_context():
    adapters = {
        "features/devices/support.py": ("device_fencing_owner_id", "require_identity_context"),
        "features/test_execution/execution_api.py": ("start_test", "require_identity_context"),
        "features/test_execution/status_api.py": ("_durable_jobs_owner_id", "require_identity_context"),
        "features/test_execution/logs_api.py": ("_request_log_scope", "require_identity_context"),
        "features/users/device_groups.py": ("current_username_for_request", "owner_id_from_request"),
    }
    for path, (name, resolver) in adapters.items():
        tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
        handler = next(node for node in ast.walk(tree)
                       if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name)
        calls = [node.func.id for node in ast.walk(handler)
                 if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)]
        assert resolver in calls, (path, name)
        assert "get_authenticated_user" not in calls, (path, name)
        assert "get_client_display_id_from_request" not in calls, (path, name)


def test_account_creation_never_uses_username_as_primary_key():
    tree = ast.parse((ROOT / "features/auth/service.py").read_text(encoding="utf-8"))
    for name in ("create_user", "create_initial_admin"):
        method = next(node for node in ast.walk(tree)
                      if isinstance(node, ast.FunctionDef) and node.name == name)
        for node in ast.walk(method):
            if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "user_id" for target in node.targets
            ):
                assert not (isinstance(node.value, ast.Name) and node.value.id == "username")


def test_pending_terminal_commands_and_group_preferences_are_account_scoped():
    paths = (
        "web/static/js/state.js", "web/static/js/shell/shell-page-switching.js",
        "web/static/js/pages/vpn-control.js", "web/static/js/notifications.js",
        "web/static/js/shell/shell-device-groups.js",
        "web/static/js/pages/test-suite-browser-devices.js", "web/static/js/shell/logging.js",
    )
    import re
    for path in paths:
        source = (ROOT / path).read_text(encoding="utf-8")
        assert not re.search(
            r"""(?:localStorage|sessionStorage)\.(?:getItem|setItem|removeItem)\(\s*['"](?:pending_terminal_command|command_source|gms_collapsed_groups|gms_follow_filter|gms_browser_notifications|gms_group_view|gms_test_log_tab)['"]""",
            source,
        ), path
