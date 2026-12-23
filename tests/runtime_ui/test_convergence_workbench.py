"""Playwright runtime UI E2E test for the 智能收敛 (Convergence Workbench) flow."""

from __future__ import annotations

import json
from pathlib import Path

from features.automation.models import AutomationRunCreateRequest
from features.automation.plan_store import insert_prepared_run
from features.automation.repository import AutomationStore
from features.automation.tests.run_seed import seed_run
from features.reports.repository import TestReportDB
from tests.runtime_ui.harness import RuntimeUiHarness, expect


VALID_FRAMEWORK_DIFF = """--- a/frameworks/base/services/core/java/com/android/server/wm/DisplayPolicy.java
+++ b/frameworks/base/services/core/java/com/android/server/wm/DisplayPolicy.java
@@ -100,3 +100,4 @@
     void updateLayout() {
-        return;
+        applyInsets();
     }
"""


class ConvergenceWorkbenchUiTest(RuntimeUiHarness):
    def _seed_baseline_run_and_report(self, owner_id: str) -> str:
        data_root = Path(self.runtime_dir.name)
        auto_store = AutomationStore(data_root / "automation" / "automation.sqlite3")
        report_db = TestReportDB(str(data_root / "reports" / "reports.sqlite3"))

        run_id = "ats_conv_e2e_base"
        report_id = "rep_conv_e2e_base"
        req = AutomationRunCreateRequest(
            profile_id="manual",
            source_type="manual",
            source_key=f"manual:{run_id}",
            project="rk3588-sdk",
            branch="android15",
            devices=["RK3588DEV01"],
            test_plan={
                "test_type": "CTS",
                "test_suite": "android-cts",
                "build": {"provider": "ssh", "server_id": "srv-1", "clean_mode": "incremental"},
                "flash": {"mode": "auto"},
            },
        )
        run_dict = req.to_run_dict(run_id)
        run_dict["created_by"] = owner_id
        run_dict["created_by_username"] = "ui-admin"
        run_dict["actor_id"] = owner_id
        with auto_store._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            insert_prepared_run(conn, {"run": run_dict, "secrets": {}})
            conn.commit()
        seed_run(auto_store, run_id, status="completed", report_id=report_id)

        report_db.add_report({
            "report_id": report_id,
            "timestamp": "2026-12-22_11-00-00",
            "owner_id": owner_id,
            "test_type": "CTS",
            "status": "failed",
            "automation_run_id": run_id,
            "failures": [
                {
                    "module": "CtsWindowManagerDeviceTestCases",
                    "test_class": "android.server.wm.DisplayPolicyTests",
                    "test_name": "testInsetsA",
                    "error_message": "AssertionError: missing inset",
                    "stack_trace": "at com.android.server.wm.DisplayPolicy.updateLayout(DisplayPolicy.java:101)",
                }
            ],
        })
        return run_id

    def _complete_latest_run(self, session_id: str, owner_id: str, failures: list[dict]) -> str:
        data_root = Path(self.runtime_dir.name)
        auto_store = AutomationStore(data_root / "automation" / "automation.sqlite3")
        report_db = TestReportDB(str(data_root / "reports" / "reports.sqlite3"))

        with auto_store._connect() as conn:
            row = conn.execute(
                "SELECT latest_run_id FROM automation_convergence_sessions WHERE id=?",
                (session_id,),
            ).fetchone()
        self.assertIsNotNone(row)
        run_id = str(row["latest_run_id"])
        report_id = f"rep_{run_id}"
        seed_run(auto_store, run_id, status="completed", report_id=report_id)
        report_db.add_report({
            "report_id": report_id,
            "timestamp": f"ts_{run_id}",
            "owner_id": owner_id,
            "test_type": "CTS",
            "status": "passed" if not failures else "failed",
            "automation_run_id": run_id,
            "failures": failures,
        })
        return run_id

    def test_convergence_workbench_end_to_end_flow(self):
        page = self.new_page()
        page_errors: list[str] = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        try:
            me = page.request.get(f"{self.base_url}/api/auth/me")
            self.assertTrue(me.ok, me.text())
            owner_id = str(me.json().get("data", {}).get("id") or me.json().get("id") or "")
            self.assertTrue(owner_id, me.text())
            base_run_id = self._seed_baseline_run_and_report(owner_id)

            page.goto(f"{self.base_url}/automation", wait_until="domcontentloaded")
            page.wait_for_function("() => document.documentElement.dataset.initialDataState === 'settled'")

            # 1. Switch to 智能收敛 tab
            conv_tab = page.locator('[data-workflow="convergence"]')
            expect(conv_tab).to_be_visible()
            conv_tab.click()
            expect(page.locator("#workflow-pane-convergence")).to_have_class(
                "workflow-pane active"
            )
            new_btn = page.locator("#ats-new-convergence")
            expect(new_btn).to_be_visible()
            expect(new_btn).to_be_enabled()

            # 2. Create convergence session bound to seeded baseline run
            new_btn.click()
            expect(page.locator("#workflow-pane-convergence-create")).to_be_visible()
            page.locator("#convergence-name").fill("E2E CTS 收敛验证")
            page.locator("#convergence-base-run").select_option(base_run_id)
            page.locator("#convergence-allowed-prefixes").fill("frameworks/")
            page.locator("#convergence-auto-wake").check()
            page.locator("#convergence-wake-webhook-url").fill("http://127.0.0.1:8787/hooks/convergence")
            page.locator("#convergence-wake-cooldown").fill("60")
            page.locator("#convergence-create-submit").click()

            # 3. Workbench opens with clustered failure evidence
            detail_modal = page.locator("#workflow-pane-convergence-detail")
            expect(detail_modal).to_be_visible()
            expect(page.locator("#convergence-clusters-body")).to_contain_text(
                "CtsWindowManagerDeviceTestCases"
            )
            expect(page.locator("#convergence-detail-summary")).to_contain_text("待诊断/提议补丁")
            expect(page.locator("#convergence-detail-summary")).to_contain_text("自动唤醒：已开启")

            # Capture session id via API for test synchronization & verify wake policy persisted
            sessions_resp = page.request.get(f"{self.base_url}/api/automation/convergence/sessions")
            self.assertTrue(sessions_resp.ok)
            created_session = sessions_resp.json()["data"]["items"][0]
            session_id = created_session["id"]
            self.assertTrue(created_session["policy"]["auto_wake_enabled"])
            self.assertEqual(
                created_session["policy"]["wake_webhook_url"],
                "http://127.0.0.1:8787/hooks/convergence",
            )
            self.assertEqual(created_session["policy"]["wake_cooldown_seconds"], 60)

            # 4. Submit patch proposal -> queues for human approval
            page.locator("#convergence-patch-summary").fill("Fix DisplayPolicy insets")
            page.locator("#convergence-patch-diff").fill(VALID_FRAMEWORK_DIFF)
            page.locator("#convergence-proposal-submit").click()
            expect(page.locator("#convergence-detail-summary")).to_contain_text("待人工审批")

            # 5. Human clicks 审批通过 -> dispatches targeted verification run
            approve_btn = page.locator("#convergence-iterations-body button", has_text="审批通过")
            expect(approve_btn).to_be_visible()
            approve_btn.click()
            expect(page.locator("#convergence-detail-summary")).to_contain_text("定向验证中")

            # 6. Simulate targeted verification passing -> ready for full regression
            self._complete_latest_run(session_id, owner_id, failures=[])
            page.locator("#workflow-pane-convergence-detail button", has_text="刷新状态").click()
            expect(page.locator("#convergence-detail-summary")).to_contain_text("待全量回归")

            # 7. Trigger final full regression -> passes -> 已收敛 PASS
            full_reg_btn = page.locator("#convergence-full-regression-btn")
            expect(full_reg_btn).to_be_enabled()
            full_reg_btn.click()
            expect(page.locator("#convergence-detail-summary")).to_contain_text("全量回归中")

            self._complete_latest_run(session_id, owner_id, failures=[])
            page.locator("#workflow-pane-convergence-detail button", has_text="刷新状态").click()
            expect(page.locator("#convergence-detail-summary")).to_contain_text("已收敛 PASS")

            # 8. Export clean patch series
            page.locator("#convergence-export-btn").click()
            export_out = page.locator("#convergence-export-output")
            expect(export_out).to_be_visible()
            expect(export_out).to_contain_text("DisplayPolicy.java")

            # Verify zero uncaught JS errors
            self.assertEqual(page_errors, [], f"Uncaught JS page errors: {json.dumps(page_errors)}")
        finally:
            page.close()
