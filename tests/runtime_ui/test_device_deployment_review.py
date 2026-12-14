"""Review navigation is read-only; one click approves one immutable deployment."""

import json
import time

from tests.runtime_ui.harness import RuntimeUiHarness


class DeploymentReviewBrowserTests(RuntimeUiHarness):
    def test_navigation_never_approves_and_one_click_executes_once(self):
        page = self.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        request_id = "a" * 32
        path = "/api/devices/deployments/" + request_id
        state = {"status": "pending", "approvals": 0}
        mutations = []
        page.on("request", lambda request: mutations.append(request.url) if request.method == "POST" else None)
        def handle(route):
            request = route.request
            if request.url.endswith("/review"):
                route.continue_()
                return
            if request.url.endswith("/approve"):
                self.assertEqual(request.method, "POST")
                state["approvals"] += 1
                state["status"] = "completed"
            payload = {"success": True, "deployment": {
                "id": request_id, "filename": '<script>window.injected=true</script>.apk',
                "worker_id": "worker", "serial": "SERIAL", "sha256": "1" * 64,
                "replace_existing": True, "expires_at": time.time() + 300,
                "status": state["status"], "result": {},
            }}
            route.fulfill(content_type="application/json", body=json.dumps(payload))

        page.route("**" + path + "**", handle)
        try:
            for _ in range(2):
                page.goto(self.base_url + path + "/review")
                page.wait_for_function("!document.getElementById('approve').disabled")
                self.assertEqual(mutations, [])
                self.assertEqual(page.locator("#details script").count(), 0)
                self.assertEqual(page.locator("#details > .ui-detail-pair").count(), 12)
                self.assertEqual(page.locator("#details > .ui-detail-pair > dt.ui-meta").count(), 12)
                self.assertFalse(page.evaluate("Boolean(window.injected)"))
                page.goto("about:blank")
            page.goto(self.base_url + path + "/review")
            page.wait_for_function("!document.getElementById('approve').disabled")
            for selector in ("#approve", "#review-login-open"):
                self.assertEqual(page.locator(selector).bounding_box()["height"], 36)
            page.set_viewport_size({"width": 390, "height": 844})
            for selector in ("#approve", "#review-login-open"):
                self.assertEqual(page.locator(selector).bounding_box()["height"], 40)
            page.locator("#approve").click()
            page.wait_for_function("document.getElementById('status').textContent === '安装完成'")
            self.assertEqual(state["approvals"], 1)
            self.assertEqual(mutations, [self.base_url + path + "/approve"])
            self.assertTrue(page.locator("#approve").is_disabled())
            self.assertEqual(errors, [])
        finally:
            page.close()

    def test_stale_read_after_action_never_reenables_approval(self):
        page = self.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        request_id = "a" * 32
        path = "/api/devices/deployments/" + request_id
        state = {"gets": 0, "posts": 0, "approve_responses": 0}
        mutations = []
        held = {}
        page.on("request", lambda request: mutations.append(request.url)
                if request.method == "POST" else None)
        page.on("response", lambda response: state.__setitem__(
            "approve_responses", state["approve_responses"] + 1)
            if response.request.method == "POST" and response.url.endswith("/approve") else None)

        def snapshot(marker, status):
            return {"success": True, "deployment": {"id": request_id, "filename": marker,
                "worker_id": "worker", "serial": "SERIAL", "sha256": "1" * 64,
                "replace_existing": True, "expires_at": time.time() + 300,
                "status": status, "result": {}}}

        def fulfill(route, marker, status):
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps(snapshot(marker, status)))

        def handle(route):
            request = route.request
            if request.url.endswith("/review"):
                route.continue_()
                return
            if request.method == "POST":
                state["posts"] += 1
                route.fulfill(status=200, content_type="application/json", body=json.dumps(
                    {"success": True, "deployment": {"id": request_id, "status": "queued"}}))
                return
            state["gets"] += 1
            if state["gets"] == 1:
                fulfill(route, "initial.apk", "pending")
            elif state["gets"] == 2:
                held["stale"] = route  # pre-action read held in flight
            else:
                held["fresh"] = route  # follow-up read decides the state

        def wait_until(predicate):
            deadline = time.time() + 10
            while time.time() < deadline:
                if predicate():
                    return
                page.wait_for_timeout(25)
            self.fail("condition not reached")

        page.route("**" + path + "**", handle)
        try:
            page.goto(self.base_url + path + "/review")
            page.wait_for_function("!document.getElementById('approve').disabled")
            wait_until(lambda: "stale" in held)
            page.evaluate("""() => {
                window.__reenabled = [];
                new MutationObserver(() => {
                    if (!document.getElementById('approve').disabled) window.__reenabled.push(Date.now());
                }).observe(document.getElementById('approve'), {attributes: true, attributeFilter: ['disabled']});
            }""")
            page.locator("#approve").click()
            wait_until(lambda: state["approve_responses"] >= 1)
            fulfill(held["stale"], "stale.apk", "pending")
            wait_until(lambda: "fresh" in held)
            self.assertEqual(state["posts"], 1)
            self.assertEqual(page.evaluate("window.__reenabled"), [])
            self.assertTrue(page.locator("#approve").is_disabled())
            fulfill(held["fresh"], "fresh.apk", "completed")
            page.wait_for_function("document.getElementById('status').textContent === '安装完成'")
            self.assertEqual(state["posts"], 1)
            self.assertEqual(mutations, [self.base_url + path + "/approve"])
            self.assertEqual(page.evaluate("window.__reenabled"), [])
            self.assertTrue(page.locator("#approve").is_disabled())
            self.assertEqual(errors, [])
        finally:
            page.close()

    def test_inaccessible_request_explains_account_and_stops_polling(self):
        page = self.new_page()
        page.clock.install()
        path = "/api/devices/deployments/" + "a" * 32
        state = {"reads": 0, "mutations": 0}
        def handle(route):
            if route.request.url.endswith("/review"):
                route.continue_()
                return
            if route.request.method != "GET":
                state["mutations"] += 1
            state["reads"] += 1
            route.fulfill(status=404, content_type="application/json",
                          body='{"success":false,"error":"APK 部署请求不存在","code":"NOT_FOUND"}')

        page.route("**" + path + "**", handle)
        try:
            page.goto(self.base_url + path + "/review")
            page.wait_for_function("document.getElementById('status').textContent.includes('所属平台账号')")
            self.assertTrue(page.locator("#approve").is_disabled())
            self.assertEqual(page.locator("#details").inner_text(), "")
            page.clock.fast_forward(60000)
            self.assertEqual(state, {"reads": 1, "mutations": 0})
        finally:
            page.close()
