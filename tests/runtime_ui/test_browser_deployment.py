"""Browser generation guards on a real isolated Controller and Chromium."""

import re

from tests.runtime_ui.harness import RuntimeUiHarness


class BrowserDeploymentTests(RuntimeUiHarness):
    def test_stale_generation_rejects_api_and_lazy_asset(self):
        page = self.new_page()
        try:
            live = page.request.get(self.base_url + "/api/system/health")
            generation = live.headers["x-gms-browser-generation"]
            self.assertRegex(generation, r"^[a-f0-9]{64}$")
            stale = "0" * 64
            rejected = page.request.post(
                self.base_url + "/api/auth/logout",
                headers={"X-GMS-Expected-Generation": stale},
            )
            self.assertEqual(rejected.status, 409)
            self.assertEqual(rejected.headers["x-gms-deployment-changed"], "1")
            status = page.request.get(self.base_url + "/api/auth/status")
            self.assertTrue(status.json()["authenticated"])
            url = self.base_url + "/static/js/uploads/chunk-transfer.js"
            rejected_asset = page.request.get(url, params={"gms_generation": stale})
            self.assertEqual(rejected_asset.status, 409)
            self.assertIn("no-store", rejected_asset.headers["cache-control"])
            current = page.request.get(url, params={"gms_generation": generation})
            self.assertTrue(current.ok, current.text())
            self.assertIn("export async function", current.text())
            for path in ("/automation/page.js", "/cluster/page.js"):
                url = self.base_url + path
                old = page.request.get(url, params={"gms_generation": stale})
                self.assertEqual(old.status, 409)
                self.assertEqual(old.headers["x-gms-deployment-changed"], "1")
                self.assertIn("no-store", old.headers["cache-control"])
                current = page.request.get(url, params={"gms_generation": generation})
                self.assertTrue(current.ok, current.text())
            ats = page.request.get(self.base_url + "/automation")
            self.assertTrue(ats.ok, ats.text())
            self.assertRegex(ats.text(), rf'/automation/page\.js\?v=[a-f0-9]{{12}}&amp;gms_generation={generation}"')
        finally:
            page.close()

    def test_same_content_controller_restart_preserves_document_generation(self):
        page = self.new_page()
        try:
            self.goto_shell(page)
            page.wait_for_function("typeof window.gmsExpectedBrowserGeneration === 'function'")
            generation = page.evaluate("window.gmsExpectedBrowserGeneration()")
            self.assertRegex(generation, r"^[a-f0-9]{64}$")
            page.evaluate("window.__deploymentRestartMarker = 'same-document'")
            self.stop_server()
            self.start_server()
            live = page.request.get(self.base_url + "/api/system/health")
            self.assertEqual(live.headers["x-gms-browser-generation"], generation)
            page.wait_for_function("window.GmsService?.available()", timeout=30000)
            result = page.evaluate("""async () => {
                const url = window.gmsDeploymentAssetUrl('/static/js/uploads/chunk-transfer.js');
                const module = await import(url);
                return {
                    marker: window.__deploymentRestartMarker,
                    generation: window.gmsExpectedBrowserGeneration(),
                    loaded: typeof module.uploadFileInChunks === 'function'
                };
            }""")
            self.assertEqual(result, {
                "marker": "same-document", "generation": generation, "loaded": True,
            })
        finally:
            if self.server.poll() is not None:
                self.start_server()
            page.close()

    def test_stale_document_recovers_through_existing_api_lifetime(self):
        page = self.new_page()
        try:
            generation = page.request.get(self.base_url + "/api/system/health").headers[
                "x-gms-browser-generation"
            ]
            stale = "0" * 64
            served = []

            def first_document_only(route):
                served.append(route.request.url)
                if len(served) > 1:
                    route.continue_()
                    return
                response = route.fetch()
                html, count = re.subn(
                    r'(<meta name="gms-browser-generation" content=")[a-f0-9]{64}(">)',
                    lambda match: match.group(1) + stale + match.group(2),
                    response.text(),
                )
                self.assertEqual(count, 1)
                route.fulfill(response=response, body=html)

            page.route(self.base_url + "/", first_document_only)
            page.goto(self.base_url, wait_until="domcontentloaded")
            page.wait_for_function(
                "(generation) => window.gmsExpectedBrowserGeneration?.() === generation",
                arg=generation, timeout=30000,
            )
            self.assertGreaterEqual(len(served), 2)
        finally:
            page.close()
