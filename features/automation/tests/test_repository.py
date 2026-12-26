import json
import shutil
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

from features.automation.execution_fence import issue_fence
from features.automation.tests.run_seed import seed_run


class AutomationModelTests(unittest.TestCase):
    def test_manual_run_request_defaults_to_queued_manual_source(self):
        from features.automation.models import RUN_STATUS_QUEUED, AutomationRunCreateRequest

        req = AutomationRunCreateRequest(
            profile_id="manual-smoke",
            project="rk3576_android16",
            branch="master",
            artifact_path="/tmp/update.img",
            devices=["ABC123"],
            test_plan={"test_type": "CTS", "test_module": "CtsAppSecurityHostTestCases"},
        )

        run = req.to_run_dict(run_id="ats_test_001")

        self.assertEqual(run["id"], "ats_test_001")
        self.assertEqual(run["trace_id"], "ats_test_001")
        self.assertEqual(run["state_version"], "1")
        self.assertEqual(run["source_type"], "manual")
        self.assertEqual(run["status"], RUN_STATUS_QUEUED)
        self.assertEqual(run["current_stage"], RUN_STATUS_QUEUED)
        self.assertEqual(run["devices_json"], '[{"serial":"ABC123"}]')
        self.assertIn("CtsAppSecurityHostTestCases", run["test_plan_json"])


class AutomationStoreTests(unittest.TestCase):
    def test_store_recovers_after_runtime_data_directory_deletion(self):
        from features.automation.repository import AutomationStore

        with TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "automation"
            store = AutomationStore(data_dir / "automation.sqlite3")

            shutil.rmtree(data_dir)

            self.assertEqual(store.list_runs(limit=10), [])

    def test_store_creates_run_and_appends_events(self):
        from features.automation.models import AutomationRunCreateRequest
        from features.automation.repository import AutomationStore

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            run = AutomationRunCreateRequest(
                profile_id="manual-smoke",
                devices=["ABC123"],
                test_plan={"test_type": "CTS"},
            ).to_run_dict("ats_test_001")

            created = store.create_run(run)
            event = store.append_event("ats_test_001", "queued", "info", "Run queued", {"profile_id": "manual-smoke"})

            self.assertEqual(created["id"], "ats_test_001")
            self.assertEqual(store.get_run("ats_test_001")["status"], "queued")
            self.assertEqual(event["run_id"], "ats_test_001")
            self.assertEqual(len(store.list_events("ats_test_001")), 1)
            self.assertEqual(store.list_events("ats_test_001")[0]["message"], "Run queued")
            payload = json.loads(store.list_events("ats_test_001")[0]["payload_json"])
            self.assertEqual(payload["trace_id"], "ats_test_001")

    def test_compare_and_swap_validates_transition_and_increments_version(self):
        from features.automation.models import AutomationRunCreateRequest
        from features.automation.repository import AutomationStore

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            store.create_run(AutomationRunCreateRequest().to_run_dict("run_1"))

            advanced, applied = store.update_run_if_status(
                "run_1", "queued", status="waiting_device", current_stage="waiting_device"
            )
            self.assertTrue(applied)
            self.assertEqual(advanced["state_version"], 2)
            with self.assertRaisesRegex(ValueError, "invalid automation run transition"):
                store.update_run_if_status(
                    "run_1", "waiting_device", status="reporting", current_stage="reporting"
                )

    def test_transition_and_timeline_entry_commit_or_roll_back_together(self):
        from features.automation.models import AutomationRunCreateRequest
        from features.automation.repository import AutomationStore
        from foundation.storage.database import connect_sqlite

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'automation.sqlite3'
            store = AutomationStore(path)
            store.create_run(AutomationRunCreateRequest().to_run_dict('run_1'))
            event = ('info', 'waiting for device', {})
            with connect_sqlite(path) as conn:
                conn.execute('''
                    CREATE TRIGGER prevent_event_insert BEFORE INSERT ON automation_run_events
                    BEGIN SELECT RAISE(ABORT, 'event write rejected'); END
                ''')
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'event write rejected'):
                store.update_run_if_status('run_1', 'queued', status='waiting_device', transition_event=event)
            self.assertEqual(store.get_run('run_1')['status'], 'queued')
            self.assertEqual(store.get_run('run_1')['state_version'], 1)
            self.assertEqual(store.list_events('run_1'), [])

            with connect_sqlite(path) as conn:
                conn.execute('DROP TRIGGER prevent_event_insert')
            _, applied = store.update_run_if_status('run_1', 'queued', status='waiting_device', transition_event=event)
            self.assertTrue(applied)
            _, applied = store.update_run_if_status('run_1', 'queued', status='waiting_device', transition_event=event)
            self.assertFalse(applied)
            [entry] = store.list_events('run_1')
            self.assertEqual(entry['operation_id'], 'run_1:transition:2')
            self.assertEqual(entry['from_status'], 'queued')
            self.assertEqual(entry['to_status'], 'waiting_device')
            self.assertEqual(entry['trace_id'], 'run_1')

    def test_expired_claim_recovery_is_persisted_and_observable(self):
        from features.automation.execution_fence import issue_fence
        from features.automation.models import AutomationRunCreateRequest
        from features.automation.repository import AutomationStore

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            store.create_run(AutomationRunCreateRequest().to_run_dict("run_1"))
            seed_run(store,
                "run_1", lease_owner="dead-controller",
                lease_expires_at="2000-01-01T00:00:00Z",
            )

            self.assertTrue(store.claim_run("run_1", issue_fence))
            recovered = store.get_run("run_1")
            self.assertEqual(recovered["recovery_count"], 1)
            self.assertTrue(recovered["last_recovered_at"])
            event = store.list_events("run_1")[-1]
            self.assertEqual(event["event_type"], "run.recovered")
            # The receipt names the fence the registry issued, not a host label.
            self.assertNotIn(recovered["lease_owner"], event["operation_id"])
            self.assertEqual(event["operation_id"], f"run_1:recovered:{recovered['execution_generation']}")
            self.assertNotEqual(recovered["lease_owner"], "dead-controller")

    def test_recovery_generation_and_receipt_commit_or_roll_back_together(self):
        from features.automation.models import AutomationRunCreateRequest
        from features.automation.repository import AutomationStore
        from foundation.storage.database import connect_sqlite

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "automation.sqlite3"
            store = AutomationStore(path)
            store.create_run(AutomationRunCreateRequest().to_run_dict("run_recovery"))
            self.assertTrue(store.claim_run("run_recovery", issue_fence))
            first_token = store.get_run("run_recovery")["lease_owner"]
            self.assertEqual(store.get_run("run_recovery")["execution_generation"], 1)
            seed_run(store, "run_recovery", lease_expires_at="2000-01-01T00:00:00Z")
            with connect_sqlite(path) as conn:
                conn.execute("""
                    CREATE TRIGGER reject_recovery BEFORE INSERT ON automation_run_events
                    WHEN NEW.event_type='run.recovered'
                    BEGIN SELECT RAISE(ABORT, 'recovery receipt rejected'); END
                """)
            restarted = AutomationStore(path)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "recovery receipt rejected"):
                restarted.claim_next_active(issue_fence)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "recovery receipt rejected"):
                restarted.claim_run("run_recovery", issue_fence)
            before = restarted.get_run("run_recovery")
            self.assertEqual((before["execution_generation"], before["lease_owner"], before["recovery_count"]),
                             (1, first_token, 0))
            with connect_sqlite(path) as conn:
                conn.execute("DROP TRIGGER reject_recovery")
            recovered = restarted.claim_next_active(issue_fence)
            second_token = recovered["lease_owner"]
            self.assertEqual((recovered["execution_generation"], recovered["recovery_count"]), (2, 1))
            self.assertNotEqual(second_token, first_token)
            self.assertFalse(store.renew_claim("run_recovery", first_token))
            store.release_claim("run_recovery", first_token)
            self.assertEqual(restarted.get_run("run_recovery")["lease_owner"], second_token)
            event, = restarted.list_events("run_recovery")
            self.assertEqual(json.loads(event["payload_json"])["generation"], 2)
            restarted.release_claim("run_recovery", second_token)
            self.assertTrue(restarted.claim_run("run_recovery", issue_fence))
            self.assertEqual(restarted.get_run("run_recovery")["execution_generation"], 3)

    def test_expired_worker_cannot_renew_or_publish_transition(self):
        from features.automation.models import AutomationRunCreateRequest
        from features.automation.repository import AutomationStore

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            store.create_run(AutomationRunCreateRequest().to_run_dict("run_1"))
            self.assertTrue(store.claim_run("run_1", issue_fence))
            stale_token = store.get_run("run_1")["lease_owner"]
            self.assertTrue(store.renew_claim("run_1", stale_token))
            seed_run(store, "run_1", lease_expires_at="2000-01-01T00:00:00Z")
            self.assertFalse(store.renew_claim("run_1", stale_token))
            current, applied = store.update_run_if_status(
                "run_1", "queued", expected_lease_owner=stale_token,
                status="waiting_device", transition_event=("info", "stale worker", {}),
            )
            self.assertFalse(applied)
            self.assertEqual(current["status"], "queued")
            self.assertEqual(store.list_events("run_1"), [])
            self.assertTrue(store.claim_run("run_1", issue_fence))
            successor_token = store.get_run("run_1")["lease_owner"]
            self.assertNotEqual(successor_token, stale_token)
            _, applied = store.update_run_if_status(
                "run_1", "queued", expected_lease_owner=successor_token, status="waiting_device",
            )
            self.assertTrue(applied)

    def test_store_updates_status_and_lists_runs_newest_first(self):
        from features.automation.models import AutomationRunCreateRequest
        from features.automation.repository import AutomationStore

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            store.create_run(AutomationRunCreateRequest(profile_id="p1").to_run_dict("run_1"))
            store.create_run(AutomationRunCreateRequest(profile_id="p2").to_run_dict("run_2"))

            updated = seed_run(store, "run_1", status="testing", current_stage="testing", error="")

            self.assertEqual(updated["status"], "testing")
            self.assertEqual([run["id"] for run in store.list_runs(limit=10)], ["run_2", "run_1"])

    def test_store_can_find_run_by_source_key(self):
        from features.automation.models import AutomationRunCreateRequest
        from features.automation.repository import AutomationStore

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            run_data = AutomationRunCreateRequest(
                profile_id="p1",
                source_key="gerrit:project:123:7:p1",
            ).to_run_dict("run_1")
            store.create_run(run_data)

            found = store.get_run_by_source_key("gerrit:project:123:7:p1")

            self.assertEqual(found["id"], "run_1")

    def test_only_one_worker_can_claim_the_same_run(self):
        from features.automation.models import AutomationRunCreateRequest
        from features.automation.repository import AutomationStore

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            store.create_run(AutomationRunCreateRequest().to_run_dict("run_1"))
            with ThreadPoolExecutor(max_workers=2) as pool:
                claimed = list(pool.map(
                    lambda _attempt: store.claim_run("run_1", issue_fence),
                    ("worker-a", "worker-b"),
                ))

            self.assertEqual(sum(row is not None for row in claimed), 1)

    def test_run_lists_filter_by_creator(self):
        from features.automation.models import AutomationRunCreateRequest
        from features.automation.repository import AutomationStore

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            for run_id, owner in (("run_1", "alice"), ("run_2", "bob")):
                data = AutomationRunCreateRequest().to_run_dict(run_id)
                data["created_by"] = owner
                store.create_run(data)

            self.assertEqual(
                [item["id"] for item in store.list_run_summaries(created_by="alice")],
                ["run_1"],
            )

    def test_list_active_runs_filters_sql_past_terminal_history(self):
        from features.automation.models import AutomationRunCreateRequest
        from features.automation.repository import AutomationStore

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            active_run = AutomationRunCreateRequest().to_run_dict("run_active_old")
            active_run["status"] = "jenkins_building"
            active_run["created_at"] = "2026-01-01T00:00:00Z"
            store.create_run(active_run)

            for idx in range(25):
                done_run = AutomationRunCreateRequest().to_run_dict(f"run_done_{idx:03d}")
                done_run["status"] = "completed"
                done_run["created_at"] = f"2026-02-01T00:00:{idx:02d}Z"
                store.create_run(done_run)

            # Even with a tight limit smaller than terminal history, SQL filtering returns the active run.
            active = store.list_active_runs(limit=10)
            self.assertEqual([item["id"] for item in active], ["run_active_old"])
            building_only = store.list_active_runs(statuses=("jenkins_building",), limit=10)
            self.assertEqual([item["id"] for item in building_only], ["run_active_old"])
            flashing_only = store.list_active_runs(statuses=("flashing",), limit=10)
            self.assertEqual(flashing_only, [])


class AutomationProfileTests(unittest.TestCase):
    def test_profile_loader_reads_enabled_profiles(self):
        from features.automation.profiles import load_profiles

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "profiles.json"
            path.write_text(json.dumps({
                "profiles": [
                    {"id": "p1", "name": "Profile 1", "enabled": True},
                    {"id": "p2", "name": "Profile 2", "enabled": False},
                ]
            }), encoding="utf-8")

            profiles = load_profiles(path, enabled_only=True)

            self.assertEqual([profile["id"] for profile in profiles], ["p1"])

    def test_profile_loader_can_save_and_update_profiles(self):
        from features.automation.profiles import load_profiles, save_profiles, upsert_profile

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "profiles.json"
            profile = {"id": "p1", "name": "Profile 1", "enabled": True, "test_plan": {"test_type": "CTS"}}

            save_profiles(path, [profile])
            upsert_profile(path, {"id": "p1", "name": "Profile 1 Updated", "enabled": False})

            profiles = load_profiles(path)

            self.assertEqual(len(profiles), 1)
            self.assertEqual(profiles[0]["name"], "Profile 1 Updated")
            self.assertEqual(profiles[0]["enabled"], False)


def test_execution_fence_rejects_missing_registry(monkeypatch):
    from features.automation import execution_fence

    monkeypatch.setattr(execution_fence, 'bound_task_registry', lambda: None)
    assert not execution_fence.fence_is_current({
        'id': 'run-1',
        'created_by': 'owner-1',
        'lease_owner': 'token-1',
        'execution_generation': 1,
    })
