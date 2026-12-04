"""Architecture rule: periodic background loops come from foundation.tasks.

A function that keeps running an unbounded ``while`` loop with a sleep or a
``wait()`` in its body is either a periodic loop (a scheduler) or one of the
registered loop kinds that are not schedulers: waiting for a condition with a
deadline, relaying a stream, a per-task heartbeat, a watchdog, or the main loop
of a dedicated process.

Periodic loops must use ``foundation.tasks.run_periodic`` (asyncio),
``run_periodic_sync`` (threads) or ``WallClockTrigger`` for fixed local times,
so pacing, stop handling, error isolation and the missed-run policy come from
one contract instead of being re-derived per loop. New unregistered loops fail
this test, and a registered function may not gain additional unbounded loops.
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SCAN_DIRS = ("features", "foundation", "worker", "bootstrap")
# The periodic helpers themselves own the loop that callers delegate to.
SKIP_FILES = {"foundation/tasks.py"}

CONDITION = "condition"
PUMP = "pump"
HEARTBEAT = "heartbeat"
WATCHDOG = "watchdog"
PROCESS_MAIN = "process-main"
OPERATION_POLL = "operation-poll"

KINDS = {
    CONDITION: "waits for an external state with a deadline; exits when met or timed out",
    PUMP: "relays bytes/events of one stream until it ends or its owner stops",
    HEARTBEAT: "renews one task or lease and ends with it",
    WATCHDOG: "observes the process it belongs to and must not share its scheduling",
    PROCESS_MAIN: "main loop of a dedicated Worker/CLI process with its own claim protocol",
    OPERATION_POLL: "progress poll while one operation is in flight",
}

# (file, function) -> (kind, why it is not a periodic scheduler, regression test)
ALLOWED_LOOPS: dict[tuple[str, str], tuple[str, str, str]] = {
    ("foundation/document_parser.py", "_parse_isolated"): (
        OPERATION_POLL, "forwards decoder progress while one isolated PDF parse is in flight", "features/knowledge/tests",
    ),
    ("foundation/fastboot_workflow.py", "_wait_for_mode"): (CONDITION, "polls adb/fastboot until the device reaches a mode", "features/firmware/tests"),
    ("foundation/loop_watchdog.py", "_watch"): (WATCHDOG, "measures event-loop lag around its own sleep", "tests/unit/test_loop_watchdog.py"),
    ("foundation/ssh_executor.py", "run"): (PUMP, "drains a Paramiko channel until exit and deadline", "features/system/tests/test_ssh_executor.py"),
    ("foundation/ssh_executor.py", "run_stream"): (PUMP, "streaming drain of a Paramiko channel", "features/system/tests/test_ssh_executor.py"),
    ("features/assistant/test_runs.py", "_monitor_agent_run"): (OPERATION_POLL, "watches one assistant test run until a terminal state; ends with the run", "features/assistant/tests"),
    ("features/assistant/workflow_execution.py", "monitor_workflow_run"): (HEARTBEAT, "watches one workflow run and ends with it", "features/assistant/tests"),
    ("features/auth/websocket_lifecycle.py", "__call__"): (PUMP, "receives frames of one WebSocket until it closes", "features/auth/tests"),
    ("features/auth/websocket_lifecycle.py", "guarded_receive"): (PUMP, "frame receive of one WebSocket session", "features/auth/tests"),
    ("features/devices/aoa/api.py", "record_stream_ws"): (PUMP, "receive side of one AOA record WebSocket; ends with the socket", "features/devices/tests"),
    ("features/devices/scrcpy_stream.py", "_ensure_reaper"): (HEARTBEAT, "reaps one scrcpy process tree when it exits", "features/devices/tests"),
    ("features/devices/scrcpy_stream.py", "reap"): (HEARTBEAT, "waits for one scrcpy process to exit", "features/devices/tests"),
    ("features/firmware/chunk_uploads.py", "handle_chunk_upload"): (PUMP, "copies one upload body to its staging file", "features/firmware/tests"),
    ("features/firmware/upload_transport.py", "upload_firmware_to_test_host"): (OPERATION_POLL, "reports progress while one upload is in flight", "features/firmware/tests"),
    ("features/firmware/usbip_transport.py", "wait_for_single_rockusb_loader"): (CONDITION, "waits for exactly one rockusb loader", "features/firmware/tests"),
    ("features/firmware/usbip_transport.py", "wait_for_rockusb_loader_exit"): (CONDITION, "waits for the loader device to leave", "features/firmware/tests"),
    ("features/firmware/usbip_transport.py", "wait_for_adb_devices"): (CONDITION, "waits for adb devices to reappear", "features/firmware/tests"),
    ("features/redmine/ai_execution_ledger.py", "keep_alive"): (HEARTBEAT, "renews one execution receipt and ends with it", "features/redmine/tests"),
    ("features/redmine/analysis/kkagent/analyzer.py", "_run_configured_stream"): (PUMP, "reads stdout/stderr of one analyzer process until EOF or deadline", "features/redmine/tests"),
    ("features/redmine/analysis/kkagent/evidence_preflight.py", "_wait_cancel_flag"): (HEARTBEAT, "watches one preflight process for cancellation", "features/redmine/tests"),
    ("features/redmine/daily_brief/cancellation.py", "analyze_with_persisted_cancel"): (HEARTBEAT, "watches one analysis for a persisted cancel flag", "features/redmine/tests"),
    ("features/redmine/daily_brief/worker.py", "_heartbeat"): (HEARTBEAT, "renews the lease of the claimed job", "features/redmine/tests"),
    ("features/redmine/daily_brief/worker.py", "worker_loop"): (PROCESS_MAIN, "dedicated worker process: lease-claimed jobs, per-owner fairness, stop-event-interruptible idle", "features/redmine/tests"),
    ("features/redmine/daily_brief/worker.py", "retry_source_init"): (HEARTBEAT, "retries source initialisation for the life of the worker process", "features/redmine/tests"),
    ("features/redmine/evidence/service.py", "wait_for_snapshot"): (CONDITION, "waits for one snapshot to finish", "features/redmine/tests"),
    ("features/system/api.py", "websocket_endpoint"): (PUMP, "receive loop of one client WebSocket with heartbeat; ends with the socket", "tests/integration"),
    ("features/system/host/ssh.py", "_healthy"): (CONDITION, "probes one SSH connection with a deadline", "features/system/tests"),
    ("features/system/host/terminal/output.py", "_terminate_child"): (CONDITION, "waits for a terminal child to exit after SIGTERM", "features/system/tests"),
    ("features/system/host/terminal/output.py", "run"): (PUMP, "terminal output pump of one session", "features/system/tests"),
    ("features/test_execution/status_api.py", "log_stream"): (PUMP, "tails one test log file until it ends", "features/test_execution/tests"),
    ("features/test_execution/status_api.py", "stream_test_logs"): (PUMP, "streams one test log over SSE", "features/test_execution/tests"),
    ("worker/adb_proxy.py", "_wait_for_devices_gone"): (CONDITION, "waits for proxied devices to disappear", "worker/tests"),
    ("worker/aoa_actions.py", "_wait_adb_state"): (CONDITION, "waits for one adb state", "worker/tests"),
    ("worker/aoa_semantics.py", "run_semantic_sequence"): (CONDITION, "runs one semantic step until its condition holds", "worker/tests"),
    ("worker/aoa_semantics.py", "wait_condition"): (CONDITION, "waits for one semantic condition", "worker/tests"),
    ("worker/aoa_session.py", "debug_steps"): (HEARTBEAT, "executes the steps of one AOA debug session", "worker/tests"),
    ("worker/app.py", "run"): (PROCESS_MAIN, "Worker process main loop: register, heartbeat, poll and ack commands", "worker/tests"),
    ("worker/command_events.py", "_run"): (PUMP, "ordered batch uploader of the command event queue", "worker/tests"),
    ("worker/device_actions.py", "flash_firmware"): (OPERATION_POLL, "reports progress while one burn is in flight", "worker/tests"),
    ("worker/firmware_recovery.py", "wait_for_boot"): (CONDITION, "waits for a device to boot", "worker/tests"),
    ("bootstrap/lifecycle.py", "_dispatch_usb_events"): (PUMP, "forwards queued USB events to WebSocket clients", "tests/integration"),
}


# Registered functions that legitimately hold more than one loop (alternative
# branches of the same stream, one per source) with the reason.
ALLOWED_LOOP_COUNTS: dict[tuple[str, str], tuple[int, str]] = {
    ("features/test_execution/status_api.py", "log_stream"): (
        2, "one tail loop per event source: durable job events, or the legacy in-process stream",
    ),
}


def _is_wait_call(node: ast.AST) -> bool:
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Name) and func.id == "sleep":
            return True
        if isinstance(func, ast.Attribute) and func.attr in {"sleep", "wait"}:
            return True
        if isinstance(func, ast.Attribute) and func.attr == "wait_for":
            return True
    return False


def _unbounded(node: ast.While) -> bool:
    test = node.test
    return (isinstance(test, ast.Constant) and test.value is True) or (
        isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not)
    )


def _periodic_loops(tree: ast.AST) -> dict[str, int]:
    """Count unbounded sleep-bearing loops per outermost function."""
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    counts: dict[str, int] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.While) or not _unbounded(node):
            continue
        if not any(_is_wait_call(inner) for statement in node.body for inner in ast.walk(statement)):
            continue
        current: ast.AST = node
        owner = "module"
        while current in parents:
            current = parents[current]
            if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
                owner = current.name
                break
        counts[owner] = counts.get(owner, 0) + 1
    return counts


class SchedulerBoundaryTests(unittest.TestCase):
    def test_registered_kinds_are_known_and_entries_exist(self):
        stale = sorted(key for key, (_, _, _) in ALLOWED_LOOPS.items() if not (ROOT / key[0]).exists())
        self.assertEqual(stale, [], "stale scheduler-boundary entries; remove them")
        unknown = sorted(key for key, (kind, _, _) in ALLOWED_LOOPS.items() if kind not in KINDS)
        self.assertEqual(unknown, [], "register each loop with one of the documented kinds")
        unregistered = sorted(key for key in ALLOWED_LOOP_COUNTS if key not in ALLOWED_LOOPS)
        self.assertEqual(unregistered, [], "loop-count entries must refer to a registered function")

    def test_detector_flags_periodic_loops_and_spares_bounded_ones(self):
        flagged = {
            "periodic": "def loop():\n    while True:\n        time.sleep(5)\n",
            "stop": "def loop(stop):\n    while not stop.is_set():\n        stop.wait(1)\n",
            "thread_target": "def tick():\n    while True:\n        asyncio.sleep(1)\n",
        }
        for name, source in flagged.items():
            expected = "tick" if name == "thread_target" else "loop"
            self.assertEqual(_periodic_loops(ast.parse(source)), {expected: 1}, name)
        # A nested helper owns its own loop; the outer function is not charged for it.
        nested = ast.parse(
            "def outer():\n    def inner():\n        while True:\n            time.sleep(1)\n    inner()\n"
        )
        self.assertEqual(_periodic_loops(nested), {"inner": 1})
        plain = {
            "bounded": "def f(items):\n    while index < len(items):\n        time.sleep(0)\n",
            "no_sleep": "def f():\n    while True:\n        handle()\n",
            "dispatch": "def f():\n    while True:\n        line = read()\n        if not line:\n            break\n",
        }
        for name, source in plain.items():
            self.assertEqual(_periodic_loops(ast.parse(source)), {}, name)

    def test_no_unregistered_periodic_loops(self):
        violations: list[str] = []
        for scan_dir in SCAN_DIRS:
            for path in sorted((ROOT / scan_dir).rglob("*.py")):
                relative = path.relative_to(ROOT).as_posix()
                if "tests" in path.relative_to(ROOT).parts or relative in SKIP_FILES:
                    continue
                try:
                    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                except (OSError, SyntaxError) as exc:
                    violations.append(f"{relative}: unparseable ({exc})")
                    continue
                for function, count in _periodic_loops(tree).items():
                    entry = ALLOWED_LOOPS.get((relative, function))
                    if entry is None:
                        violations.append(
                            f"{relative}:{function} hand-rolled periodic loop; use foundation.tasks "
                            "(run_periodic / run_periodic_sync / WallClockTrigger) or register it "
                            "with a documented loop kind"
                        )
                    elif count > ALLOWED_LOOP_COUNTS.get((relative, function), (1, ""))[0]:
                        violations.append(
                            f"{relative}:{function} has {count} unbounded loops; a registered "
                            f"{entry[0]} function may not grow a periodic loop"
                        )
        self.assertEqual(violations, [], "\n".join(violations))


if __name__ == "__main__":
    unittest.main()
