from pathlib import Path


SCRIPT = Path("features/devices/ui/page.js").read_text(
    encoding="utf-8", errors="ignore"
)


def test_port_refresh_rejects_stale_responses_and_deduplicates_background_polling():
    assert "portsRequestGeneration" in SCRIPT
    assert "portsRequestsInFlight" in SCRIPT
    assert "if (silent && state.portsRequestsInFlight > 0) return;" in SCRIPT
    assert "const generation = ++state.portsRequestGeneration;" in SCRIPT
    assert "if (generation !== state.portsRequestGeneration) return;" in SCRIPT


def test_history_refresh_is_bound_to_the_console_session_generation():
    assert "const portKey = session.portKey;" in SCRIPT
    assert "const generation = ++session.historyGeneration;" in SCRIPT
    assert (
        "if (generation !== session.historyGeneration || session.closed) return;"
    ) in SCRIPT
    assert "session.historyGeneration += 1;" in SCRIPT


def test_websocket_disconnect_revokes_write_controls():
    assert "function setWritable(session, writable, elevationRequired = false)" in SCRIPT
    assert "socket.onerror = () =>" in SCRIPT
    assert "socket.onclose = event =>" in SCRIPT
    assert SCRIPT.count("setWritable(session, false);") >= 5
    assert (
        "if (message.type === 'backlog') "
        "setWritable(session, Boolean(message.writable), Boolean(message.elevation_required));"
    ) in SCRIPT


def test_failed_send_preserves_user_input():
    assert "return false;" in SCRIPT
    assert "return true;" in SCRIPT
    assert "if (sendInput(session, input.value, true)) input.value = '';" in SCRIPT


def test_background_refresh_tracks_embedded_visibility():
    assert "function syncPortAutoRefresh(visible)" in SCRIPT
    assert "window.GmsResources.listen(window, 'gms:embedded-visibility'" in SCRIPT
    assert "syncPortAutoRefresh(event.detail?.visible !== false);" in SCRIPT
    assert "syncPortAutoRefresh(false);" in SCRIPT


def test_console_tabs_support_multiple_concurrent_sessions():
    assert "sessions: []," in SCRIPT
    assert "function sessionByKey(portKey)" in SCRIPT
    assert "function renderConsoleTabs()" in SCRIPT
    assert "function buildConsolePane(session, port)" in SCRIPT
    assert "function closeConsole(portKey)" in SCRIPT
    # 每个会话独享终端与 WebSocket，切走后仍继续采集输出。
    assert "session.terminal.write(text);" in SCRIPT
    assert "session.socket = socket;" in SCRIPT
    # 关闭某个 tab 只销毁对应会话，不影响其它控制台。
    assert "state.sessions.filter(item => item !== session);" in SCRIPT
    # 关闭会话后必须使在途响应失效，避免写入已销毁面板。
    assert "session.closed = true;" in SCRIPT


def test_console_workspace_survives_a_page_refresh_in_the_same_browser_tab():
    html = Path("features/devices/ui/page.html").read_text(encoding="utf-8")
    assert "gms_serial_console_workspace_v1" in html
    assert "GmsPageRefresh.tabs.writeState(WORKSPACE_STORAGE_KEY" in SCRIPT
    shared_tabs = Path("web/static/js/workspace-tabs.js").read_text(encoding="utf-8")
    assert "GmsPageRefresh.tabs.readState(data.collectionStateKey" in shared_tabs
    assert "initialCollection" in SCRIPT
    assert "gmsPrivateSessionStorage.setItem(WORKSPACE_STORAGE_KEY" not in SCRIPT
    assert "function restoreWorkspace(workspace = readWorkspace())" in SCRIPT
    assert "workspace.portKeys.forEach" in SCRIPT
    assert "const initialWorkspace = readWorkspace();" in SCRIPT
    assert "restoreWorkspace(saved);" in SCRIPT
    assert "createSession(port, false)" in SCRIPT


def test_serial_management_uses_shared_elevation_instead_of_role_gate():
    assert "requireManagePermission" not in SCRIPT
    assert "canManageDevices" not in SCRIPT
    assert "window.GmsApi.requestJson(path, request)" in SCRIPT
    for label in ("保存串口绑定", "删除串口绑定", "启动串口采集", "停止串口采集", "清空串口日志"):
        assert label in SCRIPT
    assert "window.GmsApi.requestElevation('串口交互写入')" in SCRIPT
    assert "shouldRetry: () => window.GmsEmbeddedWorkspace.isVisible()" in SCRIPT
    assert "&& ModalLifecycle.isCurrentRequest" in SCRIPT


def test_binding_persists_structured_identity_and_empty_logs_explain_state():
    assert "device_id: $('binding-label').value" in SCRIPT
    assert "worker_id: $('binding-label').selectedOptions[0]?.dataset.workerId" in SCRIPT
    assert "data.capture_status?.hint" in SCRIPT


def test_binding_device_is_optional_for_unbootable_boards():
    """设备无法开机拿不到 SN 时，串口绑定必须仍然可保存。

    后端 BindingStore 允许空 device_id（仅备注+波特率+采集）；弹窗
    不得用 required 挡住该场景，空值语义要在界面与端口卡片上可见。
    """
    HTML = Path("features/devices/ui/page.html").read_text(
        encoding="utf-8", errors="ignore"
    )
    import re

    select = re.search(r'<select\b[^>]*\bid="binding-label"[^>]*>', HTML)
    assert select is not None
    assert not re.search(r'\brequired\b', select.group())
    assert 'ui-device-select' in select.group()
    assert 'GmsUi.deviceOption(' in SCRIPT
    assert 'GmsUi.replaceSelectOptions(' in SCRIPT
    assert "设备无法开机" in HTML
    assert "不关联设备（无法开机/未枚举的板卡）" in SCRIPT
    assert "未关联（见备注）" in SCRIPT


def test_console_distinguishes_channel_from_port_and_reconnects():
    assert "通道已连接" in SCRIPT
    assert "串口已打开" in SCRIPT
    # 重连契约随 WebSocket 重构更新：手动重连是
    # page.html 重连按钮的 data-console-action="reconnect" 事件绑定，
    # 自动重连由 connectSocket 内的 reconnectTimer 承接，
    # socketGeneration 会话代次保护丢弃旧会话的迟到回调。
    assert "connectSocket(session)" in SCRIPT
    assert 'window.gmsCancelSocketReconnect(session.reconnectTimer)' in SCRIPT
    assert 'session.reconnectTimer = window.gmsScheduleSocketReconnect' in SCRIPT
    assert "session.socketGeneration" in SCRIPT
    assert 'data-console-action="reconnect"' in Path(
        "features/devices/ui/page.html"
    ).read_text(encoding="utf-8", errors="ignore")


def test_binding_accepts_controller_worker_heartbeat_inventory():
    """Controller 本机 Worker 心跳清单（source=worker-heartbeat）必须允许绑定本机串口。"""
    assert "const LOCAL_MANAGEMENT_SOURCES = new Set(['local', 'worker-heartbeat']);" in SCRIPT
    assert "function isLocalManagementInventory(data)" in SCRIPT
    assert "if (typeof data?.is_local === 'boolean') return data.is_local;" in SCRIPT
    assert "const localInventory = isLocalManagementInventory(data);" in SCRIPT
    assert "if (!localInventory && (data.is_local === false || data.source))" in SCRIPT


def test_closable_tabs_use_shared_component():
    apk = Path("web/static/js/pages/apk-analysis.js").read_text(encoding="utf-8")
    styles = Path("features/devices/ui/page.css").read_text(encoding="utf-8")
    shared = Path("web/static/js/workspace-tabs.js").read_text(encoding="utf-8")
    assert "GmsWorkspaceTabs.appendClosable" in SCRIPT
    assert "GmsWorkspaceTabs.appendClosable" in apk
    assert ".console-tab .tab-close" not in styles
    assert ".console-tab .tab-title" not in styles
    assert "function appendClosable(" in shared
    assert "event.key === 'Delete'" in shared
