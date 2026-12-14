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

        self.assertIn(b"gms_asset=20261211-embedded-lifecycle-v5", entry)
        self.assertIn(b"gms_asset=20261211-embedded-lifecycle-v5", ui)
        self.assertIn(b"gms_asset=20261211-embedded-lifecycle-v5", rfb)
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
                self.assertIn(b"gms_asset=20261211-embedded-lifecycle-v5", body)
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


if __name__ == "__main__":
    unittest.main()
