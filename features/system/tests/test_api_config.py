import asyncio
import io
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from starlette.requests import Request

from features.system import api, gms_assistant_proxy


class SystemApiConfigTests(unittest.TestCase):
    def test_gms_assistant_upstream_uses_product_config(self):
        config = {"external_services": {"gms_assistant_url": "http://assistant.internal/"}}
        with patch.dict(os.environ, {}, clear=True), patch.object(
            gms_assistant_proxy.config_manager, "load_config", return_value=config
        ):
            self.assertEqual(gms_assistant_proxy._gms_assistant_upstream(), "http://assistant.internal")

    def test_gms_assistant_environment_override_wins(self):
        with patch.dict(
            os.environ, {"GMS_ASSISTANT_URL": "https://assistant.example/"}, clear=True
        ):
            self.assertEqual(gms_assistant_proxy._gms_assistant_upstream(), "https://assistant.example")

    def test_full_chat_url_keeps_origin_for_proxy(self):
        config = {"external_services": {
            "gms_assistant_url": "http://172.16.14.248:5173/public/agents/new/chat"
        }}
        with patch.dict(os.environ, {}, clear=True), patch.object(
            gms_assistant_proxy.config_manager, "load_config", return_value=config
        ):
            self.assertEqual(gms_assistant_proxy._gms_assistant_upstream(),
                             "http://172.16.14.248:5173")
            response = asyncio.run(gms_assistant_proxy.gms_assistant_entry())
            self.assertEqual(response.headers["location"],
                             "/public/agents/new/chat")

    def test_assistant_url_validation(self):
        from foundation.net.gms_assistant_url import normalize_assistant_url
        url = "http://172.16.14.248:5173/public/agents/new/chat"
        self.assertEqual(normalize_assistant_url(url), url)
        for invalid in ("http://example.org/chat", "http://169.254.169.254/chat",
                        "https://user:secret@example.org/chat", "https://example.org:99999",
                        "https://example.org/entry", "https://example.org/../api",
                        "https://example.org/public/agents/%2e%2e/chat"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                normalize_assistant_url(invalid)

    def test_gms_assistant_api_key_prefers_environment(self):
        with patch.dict(
            os.environ, {"GMS_ASSISTANT_API_KEY": "env-secret"}, clear=True
        ), patch.object(
            gms_assistant_proxy.config_manager, "load_config",
            return_value={"external_services": {"gms_assistant_api_key": "config-secret"}},
        ):
            self.assertEqual(gms_assistant_proxy._gms_assistant_api_key(), "env-secret")

    def test_gms_assistant_api_key_falls_back_to_config(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(
            gms_assistant_proxy.config_manager, "load_config",
            return_value={"external_services": {"gms_assistant_api_key": "config-secret"}},
        ):
            self.assertEqual(gms_assistant_proxy._gms_assistant_api_key(), "config-secret")

    def test_gms_assistant_proxy_removes_external_google_font_stylesheet(self):
        source = """<html><head>
        <link rel="preconnect" href="https://fonts.googleapis.com">
        <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
        <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;600&display=swap"
              rel="stylesheet">
        </head><body>chat</body></html>"""

        rewritten = gms_assistant_proxy._rewrite_gms_assistant_content(
            source,
            None,
            proxy_base="/gms-assistant",
            upstream="http://assistant.internal",
        )

        self.assertNotIn("fonts.googleapis.com", rewritten)
        self.assertNotIn("fonts.gstatic.com", rewritten)
        self.assertIn("<body>chat</body>", rewritten)

    def test_assistant_vite_modules_and_preamble_keep_strict_csp(self):
        html = """<script type="module">
import RefreshRuntime from "/@react-refresh";
RefreshRuntime.injectIntoGlobalHook(window);
window.__vite_plugin_react_preamble_installed__ = true;
</script>
<script type="module" src="/@vite/client"></script>
<script type="module" src="/src/main.tsx"></script>
<link rel="icon" href="/favicon.svg">"""
        with patch.dict(os.environ, {"GMS_ASSISTANT_DEV_PROXY": "1"}):
            rewritten = gms_assistant_proxy._rewrite_gms_assistant_content(
                html, None, proxy_base="/gms-assistant", upstream="http://127.0.0.1:5173"
            )
        self.assertIn('src="/gms-assistant/__vite_react_preamble.js"', rewritten)
        self.assertIn('src="/gms-assistant/@vite/client"', rewritten)
        self.assertIn('src="/gms-assistant/src/main.tsx"', rewritten)
        self.assertNotIn("injectIntoGlobalHook", rewritten)
        js = """import App from "/src/App.tsx";
import React from "/node_modules/.vite/deps/react.js";
fetch(\x60/api/public/agents/demo/info\x60);
const route = "/public/agents/:agentId/chat";"""
        rewritten = gms_assistant_proxy._rewrite_gms_assistant_content(
            js, None, proxy_base="/gms-assistant", upstream="http://127.0.0.1:5173"
        )
        self.assertIn('"/gms-assistant/src/App.tsx"', rewritten)
        self.assertIn('"/gms-assistant/node_modules/.vite/deps/react.js"', rewritten)
        self.assertIn("/gms-assistant/api/public/agents/demo/info", rewritten)
        self.assertIn('"/public/agents/:agentId/chat"', rewritten)

    def test_architecture_replaces_configured_build_server_safely(self):
        page = ("<text>{{BUILD_SERVER_LABEL}} • 编译服务器</text>"
                "{{PLATFORM_TOPOLOGY}}{{USBIP_TOPOLOGY}}"
                "{{AOA_TOPOLOGY}}{{FIRMWARE_TOPOLOGY}}"
                "{{TEST_FLOW_TOPOLOGY}}{{AGENT_ANALYSIS_TOPOLOGY}}"
                "{{IDENTITY_TOPOLOGY}}{{KNOWLEDGE_ASSISTANT_TOPOLOGY}}")
        topology_dir = Path(api.PROJECT_ROOT, "docs", "architecture")
        files = {
            "architecture.html": page,
            "platform-topology.mmd": (
                topology_dir / "platform-topology.mmd"
            ).read_text(encoding="utf-8"),
            "usbip-topology.mmd": (
                topology_dir / "usbip-topology.mmd"
            ).read_text(encoding="utf-8"),
            "aoa-topology.mmd": (
                topology_dir / "aoa-topology.mmd"
            ).read_text(encoding="utf-8"),
            "firmware-topology.mmd": (
                topology_dir / "firmware-topology.mmd"
            ).read_text(encoding="utf-8"),
            "test-flow-topology.mmd": (
                topology_dir / "test-flow-topology.mmd"
            ).read_text(encoding="utf-8"),
            "agent-analysis-topology.mmd": (
                topology_dir / "agent-analysis-topology.mmd"
            ).read_text(encoding="utf-8"),
            "identity-topology.mmd": (topology_dir / "identity-topology.mmd").read_text(encoding="utf-8"),
            "knowledge-assistant-topology.mmd": (topology_dir / "knowledge-assistant-topology.mmd").read_text(encoding="utf-8"),
        }

        def open_by_path(file, *args, **kwargs):
            return io.StringIO(files[os.path.basename(str(file))])

        config = {"ui_defaults": {"architecture_build_server": "build<primary>"}}
        with patch.object(api.os.path, "exists", return_value=True), patch(
            "builtins.open", side_effect=open_by_path
        ), patch.object(api.config_manager, "load_config", return_value=config):
            # The route wraps the page with the shared browser session runtime,
            # which needs the request's authenticated identity.
            request = Request({"type": "http", "method": "GET", "path": "/architecture",
                               "headers": [], "query_string": b""})
            response = asyncio.run(api.get_architecture(request))

        body = response.body.decode("utf-8")
        self.assertIn("build&lt;primary&gt;", body)
        self.assertIn("<svg", body)

    def test_shell_titles_cover_cluster_and_knowledge_pages(self):
        self.assertIn("cluster", api.SHELL_PAGE_TITLES)
        self.assertIn("notes", api.SHELL_PAGE_TITLES)


if __name__ == "__main__":
    unittest.main()
