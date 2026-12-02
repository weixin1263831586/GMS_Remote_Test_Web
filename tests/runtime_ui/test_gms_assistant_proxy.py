"""Exercise the actual Assistant proxy under Chromium's normal CSP."""
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import urlsplit

from tests.runtime_ui.harness import RuntimeUiHarness, expect


class _AssistantFixture(BaseHTTPRequestHandler):
    """Small Vite-shaped upstream; no real accounts or remote API calls."""

    def do_GET(self):
        path = urlsplit(self.path).path
        fixtures = {
            "/public/agents/test-agent/chat": (
                "text/html",
                """<!doctype html><div id="root"></div>
<script type="module">
import RefreshRuntime from "/@react-refresh";
RefreshRuntime.injectIntoGlobalHook(window);
window.__vite_plugin_react_preamble_installed__ = true;
</script>
<script type="module" src="/src/main.tsx"></script>""",
            ),
            "/@react-refresh": (
                "text/javascript",
                "export default {injectIntoGlobalHook() {}};",
            ),
            "/src/main.tsx": (
                "text/javascript",
                """import { title } from "/node_modules/.vite/deps/title.js";
if (location.pathname === "/public/agents/test-agent/chat"
    && window.__vite_plugin_react_preamble_installed__) {
  const response = await fetch("/api/public/agents/test-agent/info");
  if (!response.ok) throw new Error("Assistant info failed");
  const info = await response.json();
  document.querySelector("#root").textContent = title + " " + info.name;
}""",
            ),
            "/node_modules/.vite/deps/title.js": (
                "text/javascript",
                'export const title = "GMS";',
            ),
            "/api/public/agents/test-agent/info": (
                "application/json",
                '{"name": "知识助手"}',
            ),
        }
        if path not in fixtures:
            self.send_error(404)
            return
        content_type, body = fixtures[path]
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_args):
        pass


class RuntimeGmsAssistantProxyTests(RuntimeUiHarness):
    @classmethod
    def setUpClass(cls):
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), _AssistantFixture)
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(upstream.server_close)
        cls.addClassCleanup(thread.join, 5)
        cls.addClassCleanup(upstream.shutdown)
        url = f"http://127.0.0.1:{upstream.server_port}/public/agents/test-agent/chat"
        with patch.dict(os.environ, {"GMS_ASSISTANT_URL": url, "GMS_ASSISTANT_DEV_PROXY": "1"}):
            super().setUpClass()

    def test_native_chat_renders_through_proxy_with_strict_csp(self):
        page = self.new_page(bypass_csp=False)
        try:
            self.goto_shell(page)
            page.locator('[data-page="gms-assistant"]').click()
            frame = page.frame_locator("#gms-assistant-frame")
            expect(frame.locator("#root")).to_have_text("GMS 知识助手")
            document = self.frame_for(page, "#gms-assistant-frame")
            self.assertTrue(document.url.endswith("/public/agents/test-agent/chat"))
            response = page.request.get(document.url)
            self.assertIn("script-src 'self';", response.headers["content-security-policy"])
        finally:
            page.close()
