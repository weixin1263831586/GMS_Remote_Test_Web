import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from features.system.host.desktop import (
    _read_local_novnc_asset,
    _relay_novnc_tcp,
    build_novnc_upstream_url,
    create_novnc_client_session,
    default_novnc_upstream_http,
    novnc_asset_override,
    novnc_client_session,
    novnc_locale_override,
)


class DesktopProxyTests(unittest.TestCase):
    def test_default_novnc_upstream_uses_shared_web_port(self):
        self.assertEqual(default_novnc_upstream_http(), "http://127.0.0.1:6080")

    def test_build_novnc_upstream_url_normalizes_path_and_query(self):
        self.assertEqual(
            build_novnc_upstream_url("/vnc.html", b"autoconnect=true"),
            "http://127.0.0.1:6080/vnc.html?autoconnect=true",
        )

    def test_novnc_zh_locale_is_overridden_with_simplified_chinese(self):
        locale = novnc_locale_override("/app/locale/zh.json")

        self.assertIsNotNone(locale)
        self.assertIn("无法连接到服务器".encode(), locale)
        self.assertNotIn("無法連線到伺服器".encode(), locale)
        self.assertIsNone(novnc_locale_override("app/ui.js"))

    def test_novnc_clipboard_falls_back_when_iframe_is_not_focused(self):
        entry = novnc_asset_override(
            "vnc.html",
            b'import UI from "./app/ui.js";',
        )
        ui = novnc_asset_override(
            "app/ui.js",
            b'import RFB from "../core/rfb.js";',
        )
        rfb = novnc_asset_override(
            "core/rfb.js",
            b'import Keyboard from "./input/keyboard.js";\n'
            b'import AsyncClipboard from "./clipboard.js";',
        )
        keyboard = novnc_asset_override(
            "core/input/keyboard.js",
            b'import * as KeyboardUtil from "./util.js";',
        )
        keyboard_util = novnc_asset_override(
            "core/input/util.js",
            b'import DOMKeyTable from "./domkeytable.js";',
        )
        clipboard = novnc_asset_override(
            "core/clipboard.js",
            b"if (!this._isAvailable) return false;",
        )

        self.assertIn(b"gms_asset=20261230-clipboard-bridge-v13", entry)
        self.assertIn(b"gms_asset=20261230-clipboard-bridge-v13", ui)
        self.assertIn(b"gms_asset=20261230-clipboard-bridge-v13", rfb)
        self.assertIn(b'keyboard.js?gms_asset=', rfb)
        self.assertIn(b'util.js?gms_asset=', keyboard)
        self.assertIn(b'domkeytable.js?gms_asset=', keyboard_util)
        self.assertIn(b"!document.hasFocus()", clipboard)

    def test_novnc_visibility_pause_bridge_is_injected(self):
        ui = novnc_asset_override(
            "app/ui.js",
            b'import RFB from "../core/rfb.js";\n'
            b'UI.rfb.addEventListener("connect", UI.connectFinished);\n'
            b'UI.rfb.addEventListener("disconnect", UI.disconnectFinished);',
        )
        rfb = novnc_asset_override(
            "core/rfb.js",
            b'if (ret && !this._enabledContinuousUpdates) {\n'
            b'export default class RFB {}',
        )
        self.assertIn(b"gms-novnc-visibility", ui)
        self.assertIn(b"gms-novnc-clipboard-push", ui)
        self.assertIn(b"gms-novnc-clipboard-push-ack", ui)
        self.assertIn(b"gms-novnc-clipboard-write-local", ui)
        self.assertIn(b"execCommand('copy')", ui)
        self.assertIn(b"ev.code === 'KeyV'", ui)
        self.assertIn(b"isShiftInsertPaste", ui)
        self.assertIn(b"0x0043", ui)
        self.assertIn(b"includePrimary", ui)
        self.assertIn(b"syncTerminalPrimary", ui)
        self.assertIn(b"gms-novnc-clipboard-pull", ui)
        self.assertIn(b"gms-novnc-clipboard-remote", ui)
        self.assertIn(b"gms-novnc-clipboard-set", ui)
        self.assertIn(b"__gmsAttachClipboardBridge", ui)
        self.assertIn(b"__gmsDesktopVisible", ui)
        self.assertIn(b'__gmsReportNovncState?.("connected")', ui)
        self.assertIn(b'__gmsReportNovncState?.("disconnected")', ui)
        self.assertIn(b"gms-novnc-state", ui)
        self.assertIn(b"window.frameElement && window.parent.location.origin", ui)
        self.assertIn(b"UI.updateBeforeUnload = clearLeaveGuard", ui)
        self.assertIn(b"window.removeEventListener('beforeunload', UI.handleBeforeUnload)", ui)
        self.assertIn(b"window.__gmsDisposeNovnc", ui)
        self.assertIn(b"UI.inhibitReconnect = true", ui)
        self.assertIn(b"UI.disconnect()", ui)
        self.assertIn(b"!this._gmsPaused", rfb)
        self.assertIn(b"_gmsSetVisible", rfb)

    def test_read_local_novnc_asset_serves_files_and_blocks_traversal(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "vnc.html").write_bytes(b'import UI from "./app/ui.js";')
            outside = root.parent / "secret.txt"
            outside.write_text("nope", encoding="utf-8")
            with patch("features.system.host.desktop.vnc_manager._find_local_novnc_web_dir", return_value=str(root)):
                found = _read_local_novnc_asset("vnc.html")
                self.assertIsNotNone(found)
                body, media_type = found
                self.assertIn(b"gms_asset=20261230-clipboard-bridge-v13", body)
                self.assertIn("text/html", media_type)
                self.assertIsNone(_read_local_novnc_asset("../secret.txt"))


class DesktopProxyPoolTests(unittest.IsolatedAsyncioTestCase):
    async def test_lifespan_session_is_reused_without_being_closed_by_request(self):
        session = create_novnc_client_session()
        connection = SimpleNamespace(
            app=SimpleNamespace(
                state=SimpleNamespace(novnc_client_session=session)
            )
        )
        try:
            async with (
                novnc_client_session(connection) as first,
                novnc_client_session(connection) as second,
            ):
                self.assertIs(first, session)
                self.assertIs(second, session)
            self.assertFalse(session.closed)
        finally:
            await session.close()

    async def test_relay_novnc_tcp_forwards_both_directions_and_closes(self):
        class FakeWebSocket:
            def __init__(self):
                self.incoming = [
                    {"type": "websocket.receive", "bytes": b"RFB 003.008\n"},
                    {"type": "websocket.disconnect"},
                ]
                self.sent = []
                self.closed = None

            async def receive(self):
                if self.incoming:
                    return self.incoming.pop(0)
                await asyncio.Event().wait()

            async def send_bytes(self, data):
                self.sent.append(data)

            async def close(self, code=1000):
                self.closed = code

        reader = asyncio.StreamReader()
        reader.feed_data(b"RFB 003.008\n")
        reader.feed_eof()
        written = []

        class FakeWriter:
            def __init__(self):
                self.closed = False

            def write(self, data):
                written.append(data)

            async def drain(self):
                return None

            def close(self):
                self.closed = True

            async def wait_closed(self):
                return None

        ws = FakeWebSocket()
        writer = FakeWriter()
        await _relay_novnc_tcp(ws, reader, writer)
        self.assertEqual(ws.sent, [b"RFB 003.008\n"])
        self.assertTrue(writer.closed)


class DesktopClipboardBridgeTests(unittest.TestCase):
    def test_local_clipboard_utf8_round_trip_and_xclip_devnull_hygiene(self):
        from features.system.host.clipboard import (
            MAX_CLIPBOARD_BYTES,
            read_local_clipboard,
            write_local_clipboard,
        )
        from foundation.proc.command_result import CommandResult

        calls = []

        def fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs))
            if "-o" in cmd:
                return CommandResult(stdout_bytes="中文测试 ABC".encode(), stderr_bytes=b"", code=0)
            return CommandResult(stdout_bytes=b"", stderr_bytes=b"", code=0)

        with patch("features.system.host.clipboard.shutil.which", side_effect=lambda name: "/usr/bin/xclip" if name == "xclip" else None), \
             patch("features.system.host.clipboard.run_local_command", side_effect=fake_run):
            written = write_local_clipboard("中文测试 ABC")
            self.assertTrue(written["success"])
            self.assertEqual(written["engine"], "xclip")
            self.assertTrue(calls[0][1]["discard_output"])

            fetched = read_local_clipboard(include_primary=True)
            self.assertTrue(fetched["success"])
            self.assertEqual(fetched["text"], "中文测试 ABC")
            self.assertEqual(fetched["primary"], "中文测试 ABC")

            too_large = write_local_clipboard("x" * (MAX_CLIPBOARD_BYTES + 1))
            self.assertFalse(too_large["success"])

    def test_remote_clipboard_ssh_uses_base64_utf8_transport(self):
        import base64

        from features.system.host.clipboard import read_host_clipboard, write_host_clipboard
        from foundation.proc.command_result import CommandResult

        executed = []

        class FakeSsh:
            def get_connection(self, _cfg):
                return object()

            def return_connection(self, _ssh):
                return None

            def execute_command(self, _ssh, cmd, timeout=None):
                executed.append(cmd)
                if "-ob" in cmd:
                    encoded = base64.b64encode("远端中文剪贴板".encode()).decode("ascii")
                    return CommandResult(stdout=encoded + "\n", stderr="", code=0)
                return CommandResult(stdout="", stderr="", code=0)

        ssh = FakeSsh()
        w = write_host_clipboard(ssh, "hcq@172.16.14.244", "pw", "本地中文文本")
        self.assertTrue(w["success"])
        self.assertIn(base64.b64encode("本地中文文本".encode()).decode("ascii"), executed[0])

        r = read_host_clipboard(ssh, "hcq@172.16.14.244", "pw")
        self.assertTrue(r["success"])
        self.assertEqual(r["text"], "远端中文剪贴板")

    def test_local_clipboard_surfaces_x11_display_auth_errors(self):
        from features.system.host.clipboard import read_local_clipboard
        from foundation.proc.command_result import CommandResult

        def fake_run(_cmd, **_kwargs):
            return CommandResult(
                stdout_bytes=b"",
                stderr_bytes=b"Can't open display: :0\n",
                code=1,
            )

        with patch("features.system.host.clipboard.shutil.which", side_effect=lambda name: "/usr/bin/xclip" if name == "xclip" else None), \
             patch("features.system.host.clipboard.run_local_command", side_effect=fake_run):
            result = read_local_clipboard()
            self.assertFalse(result["success"])
            self.assertIn("Can't open display", result["error"])

    def test_terminal_primary_selection_promotes_to_clipboard_only_for_terminal(self):
        from features.system.host.clipboard import read_local_clipboard
        from foundation.proc.command_result import CommandResult

        written_clipboard = []

        def fake_run(cmd, **kwargs):
            if cmd[:2] == ["xprop", "-root"]:
                return CommandResult(stdout_bytes=b"_NET_ACTIVE_WINDOW(WINDOW): window id # 0x3800007\n", stderr_bytes=b"", code=0)
            if cmd[:2] == ["xprop", "-id"]:
                return CommandResult(stdout_bytes=b'WM_CLASS(STRING) = "gnome-terminal-server", "Gnome-terminal"\n', stderr_bytes=b"", code=0)
            if cmd == ["xsel", "-ob"]:
                return CommandResult(stdout_bytes=b"old_clip", stderr_bytes=b"", code=0)
            if cmd == ["xsel", "-op"]:
                return CommandResult(stdout_bytes=b"terminal_word", stderr_bytes=b"", code=0)
            if cmd == ["xsel", "-ib"]:
                written_clipboard.append((kwargs.get("input_data") or b"").decode("utf-8"))
                return CommandResult(stdout_bytes=b"", stderr_bytes=b"", code=0)
            return CommandResult(stdout_bytes=b"", stderr_bytes=b"", code=0)

        with patch("features.system.host.clipboard.shutil.which", side_effect=lambda name: f"/usr/bin/{name}" if name in {"xsel", "xprop"} else None), \
             patch("features.system.host.clipboard.run_local_command", side_effect=fake_run):
            result = read_local_clipboard(sync_terminal_primary=True)
            self.assertTrue(result["success"])
            self.assertTrue(result["promoted_from_primary"])
            self.assertEqual(result["text"], "terminal_word")
            self.assertEqual(written_clipboard, ["terminal_word"])

    def test_browser_primary_selection_is_not_promoted_to_clipboard(self):
        from features.system.host.clipboard import read_local_clipboard
        from foundation.proc.command_result import CommandResult

        written_clipboard = []

        def fake_run(cmd, **kwargs):
            if cmd[:2] == ["xprop", "-root"]:
                return CommandResult(stdout_bytes=b"_NET_ACTIVE_WINDOW(WINDOW): window id # 0x3800009\n", stderr_bytes=b"", code=0)
            if cmd[:2] == ["xprop", "-id"]:
                return CommandResult(stdout_bytes=b'WM_CLASS(STRING) = "google-chrome", "Google-chrome"\n', stderr_bytes=b"", code=0)
            if cmd == ["xsel", "-ob"]:
                return CommandResult(stdout_bytes=b"external_secret", stderr_bytes=b"", code=0)
            if cmd == ["xsel", "-op"]:
                return CommandResult(stdout_bytes=b"old_input_text", stderr_bytes=b"", code=0)
            if cmd == ["xsel", "-ib"]:
                written_clipboard.append((kwargs.get("input_data") or b"").decode("utf-8"))
                return CommandResult(stdout_bytes=b"", stderr_bytes=b"", code=0)
            return CommandResult(stdout_bytes=b"", stderr_bytes=b"", code=0)

        with patch("features.system.host.clipboard.shutil.which", side_effect=lambda name: f"/usr/bin/{name}" if name in {"xsel", "xprop"} else None), \
             patch("features.system.host.clipboard.run_local_command", side_effect=fake_run):
            result = read_local_clipboard(sync_terminal_primary=True)
            self.assertTrue(result["success"])
            self.assertNotIn("promoted_from_primary", result)
            self.assertEqual(result["text"], "external_secret")
            self.assertEqual(written_clipboard, [])

    def test_remote_clipboard_rejects_corrupted_non_ascii_payload_cleanly(self):
        from features.system.host.clipboard import read_host_clipboard
        from foundation.proc.command_result import CommandResult

        fake_ssh = SimpleNamespace(
            get_connection=lambda _cfg: object(),
            execute_command=lambda _ssh, _cmd, timeout=5: CommandResult(
                stdout="错误提示非base64", stderr="", code=0
            ),
            return_connection=lambda _ssh: None,
        )
        with patch("features.system.host.clipboard.is_local_host", return_value=False):
            result = read_host_clipboard(fake_ssh, "ubuntu@10.0.0.9")
        self.assertFalse(result["success"])
        self.assertIn("无法解析", result["error"])


if __name__ == "__main__":
    unittest.main()
