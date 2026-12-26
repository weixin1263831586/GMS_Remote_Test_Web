import asyncio
import contextlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from features.system import assets, tools_data_api
from features.system.icon_fetcher import FaviconResolver, IconFetcher
from foundation.net.outbound import ResolvedOutboundTarget
from foundation.proc.command_result import CommandResult


class FileListingTests(unittest.TestCase):
    def test_local_host_uses_filesystem_without_ssh(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "GMS Suite"
            root.mkdir()
            (root / "images").mkdir()
            (root / "system image.img").write_bytes(b"image")
            os.utime(root / "images", (1790000000, 1790000000))
            os.utime(root / "system image.img", (1790000100, 1790000100))
            config = {"ubuntu_host": "127.0.0.1", "ubuntu_user": "tester"}

            with patch.object(assets.config_manager, "load_config", return_value=config), \
                    patch.object(assets.config_manager, "get_ubuntu_user", return_value="tester"), \
                    patch.object(assets.config_manager, "is_config_host_local", return_value=True), \
                    patch.object(
                        assets.ssh_manager,
                        "optional_connection",
                        side_effect=AssertionError("local listing must not use SSH"),
                    ):
                response = asyncio.run(assets.list_files({"path": str(root)}, None))

            payload = json.loads(response.body)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(payload["path"], str(root))
            self.assertEqual(
                [(item["name"], item["type"]) for item in payload["files"]],
                [("images", "directory"), ("system image.img", "file")],
            )
            self.assertEqual([item["modified"] for item in payload["files"]], [1790000000, 1790000100])
            self.assertEqual([item["size"] for item in payload["files"]], [0, 5])

    def test_local_default_expands_configured_suite_home(self):
        config = {
            "ubuntu_host": "localhost",
            "ubuntu_user": "tester",
            "suites_path": "~/GMS-Suite",
        }
        with patch.object(assets.config_manager, "load_config", return_value=config), \
                patch.object(assets.config_manager, "get_ubuntu_user", return_value="tester"), \
                patch.object(assets.config_manager, "is_config_host_local", return_value=True), \
                patch.object(assets, "_list_local_files", return_value=[]) as listing:
            response = asyncio.run(assets.list_files({}, None))

        self.assertEqual(response.status_code, 200)
        listing.assert_called_once_with("/home/tester/GMS-Suite")

    def test_remote_host_keeps_ssh_listing(self):
        config = {"ubuntu_host": "192.0.2.10", "ubuntu_user": "tester"}
        ssh = object()
        output = ("drwxr-xr-x 2 tester tester 4096 1790000000 images\n"
                  "-rw-r--r-- 1 tester tester 4096 1790000100 system  image.img\n")
        with patch.object(assets.config_manager, "load_config", return_value=config), \
                patch.object(assets.config_manager, "get_ubuntu_user", return_value="tester"), \
                patch.object(assets.config_manager, "is_config_host_local", return_value=False), \
                patch.object(
                    assets.ssh_manager,
                    "optional_connection",
                    return_value=contextlib.nullcontext(ssh),
                ), patch.object(
                    assets.ssh_manager,
                    "execute_command",
                    return_value=CommandResult(stdout=output, stderr="", code=0),
                ) as execute:
            response = asyncio.run(assets.list_files({"path": "~/GMS-Suite"}, None))

        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.body)
        self.assertEqual([item["modified"] for item in payload["files"]], [1790000000, 1790000100])
        self.assertEqual([item["size"] for item in payload["files"]], [0, 4096])
        self.assertEqual(payload["files"][1]["name"], "system  image.img")
        execute.assert_called_once_with(
            ssh,
            "ls -la --time-style=+%s -- /home/tester/GMS-Suite 2>/dev/null",
        )


class OpenGrokTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_search_uses_pinned_origin_and_keeps_success_payload(self):
        base = "http://grok.internal:8080/source"
        target = ResolvedOutboundTarget(
            base + "/search?project=Android&defs=Service&refs=Service", "grok.internal", 8080, ("10.0.0.3",)
        )
        upstream = MagicMock(status=200)
        upstream.text = AsyncMock(return_value='<a href="/source/xref/Android/Service.java#12">Service</a>')
        config = {"opengrok": {"base_url": base, "default_project": "Android"}}
        with (
            patch.object(assets.config_manager, "load_config", return_value=config),
            patch.object(assets, "resolve_outbound_target", return_value=target) as resolve,
            patch.object(assets, "pinned_http_session") as transport,
        ):
            session = MagicMock()
            transport.return_value.__aenter__.return_value = session
            session.get.return_value.__aenter__.return_value = upstream
            result = await assets.search_opengrok({"query": "Service"}, None)

        resolve.assert_called_once_with(target.url, allowed_private_hosts={"grok.internal"})
        session.get.assert_called_once_with(target.url, allow_redirects=False)
        body = json.loads(result.body)
        self.assertTrue(body["success"])
        self.assertEqual(body["results"][0]["path"], "Service.java")
        self.assertEqual(body["results"][0]["line"], 12)

    async def test_search_connection_error_uses_sanitized_502(self):
        config = {"opengrok": {"base_url": "https://grok.internal", "default_project": "Android"}}
        with (
            patch.object(assets.config_manager, "load_config", return_value=config),
            patch.object(assets, "resolve_outbound_target", side_effect=OSError("/private/path")),
        ):
            result = await assets.search_opengrok({"query": "Service"}, None)

        self.assertEqual(result.status_code, 502)
        self.assertEqual(json.loads(result.body)["code"], "UPSTREAM_FAILURE")
        self.assertNotIn(b"/private/path", result.body)


class FaviconSecurityTests(unittest.TestCase):
    def test_static_url_to_path_rejects_path_traversal(self):
        path = IconFetcher.static_url_to_path(
            "/static/icons/favicons/../../../../configs/config.json"
        )

        self.assertEqual(path, "")

    def test_private_favicon_target_is_rejected_without_allowlist(self):
        fetcher = IconFetcher(timeout=1)
        try:
            result = asyncio.run(
                fetcher.localize_icon_url("http://127.0.0.1/favicon.ico")
            )
        finally:
            asyncio.run(fetcher.close())

        self.assertFalse(result.success)
        self.assertIn("Private or reserved", result.error)

    def test_svg_is_active_content_not_a_safe_image(self):
        payload = b'<?xml version="1.0"?><svg><script>alert(1)</script></svg>'

        self.assertTrue(IconFetcher._is_svg_content(payload))
        self.assertFalse(IconFetcher._is_image_content(payload))

    def test_favicon_resolver_pins_validated_address(self):
        target = ResolvedOutboundTarget(
            url="https://example.com/favicon.ico",
            hostname="example.com",
            port=443,
            addresses=("93.184.216.34",),
        )
        with patch(
            "features.system.icon_fetcher.resolve_outbound_target",
            return_value=target,
        ):
            resolved = asyncio.run(FaviconResolver().resolve("example.com", 443))

        self.assertEqual(resolved[0]["host"], "93.184.216.34")
        self.assertEqual(resolved[0]["hostname"], "example.com")


class WebsiteToolsValidationTests(unittest.TestCase):
    def test_accepts_https_relative_and_legacy_bare_host_urls(self):
        tools = {
            "Development": [
                {"title": "Docs", "url": "https://example.com/docs", "icon": "📘"},
                {"title": "Reports", "url": "/reports", "icon": "📊"},
                {"title": "Legacy", "url": "example.org", "icon": ""},
            ]
        }

        tools_data_api._validate_tools_data(tools)

    def test_rejects_script_protocol(self):
        tools = {"Bad": [{"title": "Unsafe", "url": "javascript:alert(1)", "icon": ""}]}

        with self.assertRaisesRegex(ValueError, "Unsupported"):
            tools_data_api._validate_tools_data(tools)

    def test_rejects_protocol_relative_url(self):
        tools = {"Bad": [{"title": "Unsafe", "url": "//example.com", "icon": ""}]}

        with self.assertRaisesRegex(ValueError, "Invalid"):
            tools_data_api._validate_tools_data(tools)


if __name__ == "__main__":
    unittest.main()
