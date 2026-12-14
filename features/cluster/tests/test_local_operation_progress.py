"""本机 durable_local ``aoa_sequence`` 逐条进度上报（execute_local_operation）。

远端 Worker 路径经 HTTP 上报 command events；本机路径必须直接写
``repository.append_command_events``，否则浏览器回放高亮对本机设备失效。
"""
import unittest

from features.cluster.device_operations.execution import execute_local_operation


class _FakeClaims:
    def __init__(self):
        self.released: list[str] = []
        self.source_id = ""

    def active_claim(self, device_id):
        return {"id": "lease-1", "generation": 3, "source_id": self.source_id}

    def release(self, source_id, status="released"):
        self.released.append(source_id)

    def release_operation_if_current(self, device_id, lease_id, generation, source_id, *, status="cancelled"):
        if lease_id == "lease-1" and int(generation) == 3 and source_id == self.source_id:
            self.released.append(source_id)
            return True
        return False


class _FakeRepository:
    def __init__(self, fail_writes: bool = False, *, command_override: dict | None = None):
        self.claims = _FakeClaims()
        self.fail_writes = fail_writes
        self.command_override = command_override
        self.events: list[dict] = []
        self.acked: list[tuple] = []

    def get_command(self, command_id):
        return self.command_override

    def ack_command(self, worker_id, command_id, data):
        self.last = data
        self.acked.append((command_id, data["status"]))

    def release(self, source_id, status="completed"):
        pass

    def append_command_events(self, worker_id, command_id, events):
        if self.fail_writes:
            raise RuntimeError("sqlite busy")
        self.events.extend(events)
        return len(events)


def _aoa_command() -> dict:
    return {
        "id": "cmd-local-aoa",
        "worker_id": "ats-worker-controller",
        "payload": {
            "action": "aoa_sequence",
            "devices": ["ats-worker-controller:d1"],
            "lease_tokens": [{"device_id": "ats-worker-controller:d1",
                              "lease_id": "lease-1", "generation": 3}],
        },
    }


class LocalOperationProgressTests(unittest.TestCase):
    def test_aoa_sequence_receives_callback_and_writes_events(self):
        repo = _FakeRepository()
        seen: dict = {}

        def execute(action, devices, payload, progress_callback=None, progress_event_callback=None):
            seen["callback"] = progress_callback
            self.assertIsNotNone(progress_callback)
            progress_callback(1, 3, "click 180 527")
            progress_callback(2, 3, "sleep 2000")
            return {"success": True}

        execute_local_operation(repo, _aoa_command(), execute)
        self.assertTrue(seen["callback"])
        self.assertEqual([item["sequence"] for item in repo.events], [1, 2])
        first = repo.events[0]
        self.assertEqual(first["event_type"], "progress")
        self.assertEqual(first["source"], "aoa")
        self.assertEqual(first["payload"]["index"], 1)
        self.assertEqual(first["payload"]["total"], 3)
        self.assertEqual(first["payload"]["command"], "click 180 527")

    def test_progress_write_failure_does_not_break_playback(self):
        repo = _FakeRepository(fail_writes=True)

        def execute(action, devices, payload, progress_callback=None, progress_event_callback=None):
            progress_callback(1, 2, "click 180 527")
            return {"success": True}

        execute_local_operation(repo, _aoa_command(), execute)
        self.assertEqual(len(repo.events), 0)  # 上报失败被吞，回放照常

    def test_non_aoa_action_gets_no_callback(self):
        repo = _FakeRepository()
        command = _aoa_command()
        command["payload"]["action"] = "screenshot"

        def execute(action, devices, payload, progress_callback=None, progress_event_callback=None):
            self.assertIsNone(progress_callback)
            return {"success": True}

        execute_local_operation(repo, command, execute)
        self.assertEqual(repo.last["result"]["remote_confirmation"], "completed")
        self.assertTrue(repo.last["result"]["execution_id"])

    def test_returned_business_failure_does_not_claim_completed(self):
        repo = _FakeRepository()
        command = _aoa_command()
        command["payload"]["claim_source_id"] = "operation:fail"
        command["payload"]["release_claim_on_terminal"] = True
        repo.claims.source_id = "operation:fail"

        execute_local_operation(
            repo,
            command,
            lambda *a, **kw: {"success": False, "error": "usb detached"},
        )
        self.assertEqual(repo.last["status"], "failed")
        self.assertEqual(repo.last["error"], "usb detached")
        self.assertEqual(repo.last["result"]["remote_confirmation"], "failed")
        self.assertEqual(repo.claims.released, ["operation:fail"])

    def test_async_pending_or_unconfirmed_return_retains_device_lock(self):
        repo = _FakeRepository()
        command = _aoa_command()
        command["payload"]["claim_source_id"] = "operation:async"
        command["payload"]["release_claim_on_terminal"] = True

        execute_local_operation(
            repo,
            command,
            lambda *a, **kw: {"success": True, "async_pending": True},
        )
        self.assertEqual(repo.last["status"], "failed")
        self.assertEqual(repo.last["result"]["remote_confirmation"], "unconfirmed")
        self.assertTrue(repo.last["result"]["retain_device_lock"])
        self.assertEqual(repo.claims.released, [])

    def test_stop_requested_without_stop_confirmation_remains_unconfirmed(self):
        cmd = _aoa_command()
        cmd["payload"]["claim_source_id"] = "operation:stop"
        cmd["payload"]["release_claim_on_terminal"] = True
        repo = _FakeRepository(command_override={"id": cmd["id"], "payload": {"aoa_control_action": "cancel"}})

        execute_local_operation(
            repo,
            cmd,
            lambda *a, **kw: {"success": True},
        )
        self.assertEqual(repo.last["status"], "failed")
        self.assertEqual(repo.last["result"]["remote_confirmation"], "unconfirmed")
        self.assertTrue(repo.last["result"]["stop_requested"])
        self.assertEqual(repo.claims.released, [])

    def test_stop_requested_with_confirmed_cancel_marks_stop_confirmed(self):
        cmd = _aoa_command()
        cmd["payload"]["claim_source_id"] = "operation:stop-ok"
        cmd["payload"]["release_claim_on_terminal"] = True
        repo = _FakeRepository(command_override={"id": cmd["id"], "payload": {"aoa_control_action": "cancel"}})
        repo.claims.source_id = "operation:stop-ok"

        execute_local_operation(
            repo,
            cmd,
            lambda *a, **kw: {"cancelled": True, "stop_confirmed": True},
        )
        self.assertEqual(repo.last["status"], "cancelled")
        self.assertEqual(repo.last["result"]["remote_confirmation"], "stop_confirmed")
        self.assertEqual(repo.claims.released, ["operation:stop-ok"])

    def test_cancelled_flag_without_exit_confirmation_does_not_cancel(self):
        cmd = _aoa_command()
        cmd["payload"]["claim_source_id"] = "operation:stop-open"
        cmd["payload"]["release_claim_on_terminal"] = True
        repo = _FakeRepository(command_override={"id": cmd["id"], "payload": {"stop_requested": True}})

        execute_local_operation(repo, cmd, lambda *a, **kw: {"cancelled": True})

        self.assertNotEqual(repo.last["status"], "cancelled")
        self.assertEqual(repo.last["result"]["remote_confirmation"], "unconfirmed")
        self.assertTrue(repo.last["result"]["retain_device_lock"])
        self.assertEqual(repo.claims.released, [])
