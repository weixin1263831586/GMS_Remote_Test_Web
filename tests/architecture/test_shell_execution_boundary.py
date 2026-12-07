"""Architecture rule: no direct shell-string execution in business code.

``shell=True`` must stay confined to the audited foundation/processes.py boundary.
Build templates use the same helper after validation.

Any new ``shell=True`` elsewhere (raw subprocess/os.system/os.popen) fails
this test so injection-prone call sites cannot creep back in.
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
ALLOWED_SHELL_TRUE_FILES = {
    "foundation/processes.py",
}
# Raw subprocess calls that are registered exceptions. Timeout-bound commands
# go through foundation.processes (run_local_command / run_checked_command);
# these need a live handle or a byte stream the executor does not model.
RAW_SUBPROCESS_ALLOWLIST = {
    "foundation/processes.py",             # is the executor
    "foundation/partner_android.py",       # third-party serial bridge protocol
    "foundation/document_parser.py",       # isolated decoder child, own kill path
    "features/sdk/source_git_search.py",   # unbounded git grep stream
    "features/test_execution/tradefed.py",  # Tradefed console stream
    "worker/adb_proxy.py",                  # daemonised adb-proxy / adb-hub binaries
    "worker/android_inspection.py",         # exec-out stream written straight to a file
    "worker/runtime.py",                    # detached job wrapper process group
}
_RAW_SUBPROCESS_ATTRS = {"run", "Popen", "call", "check_output", "check_call"}
SCAN_DIRS = ("features", "foundation", "worker", "bootstrap")
# 受控逃生口：确因模板/生成物而无法用 ast 解析的源码文件才登记在此，
# 默认必须为空——否则损坏文件会静默绕过 shell 边界检查。
UNPARSEABLE_ALLOWLIST: set[str] = set()


def _shell_api_names(tree: ast.AST) -> tuple[set[str], set[str]]:
    """Return ``(os aliases, names bound to os.system/os.popen)``.

    ``os.system`` written as ``operating_system.system`` or
    ``from os import system`` is the same shell-string API.
    """
    os_aliases = {"os"}
    shell_calls: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "os":
                    os_aliases.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module == "os":
            for alias in node.names:
                if alias.name in {"system", "popen"}:
                    shell_calls.add(alias.asname or alias.name)
    return os_aliases, shell_calls


class _ShellTrueVisitor(ast.NodeVisitor):
    def __init__(
        self, display_path: str, os_aliases: set[str], shell_calls: set[str],
    ) -> None:
        self.path = display_path
        self.os_aliases = os_aliases
        self.shell_calls = shell_calls
        self.violations: list[str] = []

    def _check_keyword(self, node: ast.Call) -> None:
        for keyword in node.keywords:
            if keyword.arg == "shell" and isinstance(keyword.value, ast.Constant):
                if keyword.value.value is True:
                    self.violations.append(
                        f"{self.path}:{node.lineno} shell=True in call to "
                        f"{ast.dump(node.func)[:60]}..."
                    )

    def visit_Call(self, node: ast.Call) -> None:
        self._check_keyword(node)
        func = node.func
        if isinstance(func, ast.Name) and func.id in self.shell_calls:
            self.violations.append(
                f"{self.path}:{node.lineno} {func.id}() is a shell-string API; "
                "use foundation.processes.run_local_command instead"
            )
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        # os.system / os.popen are shell-string APIs without a keyword flag.
        if isinstance(node.value, ast.Name) and node.value.id in self.os_aliases:
            if node.attr in {"system", "popen"}:
                self.violations.append(
                    f"{self.path}:{node.lineno} {node.value.id}.{node.attr}() is a shell-string API; "
                    "use foundation.processes.run_local_command instead"
                )
        self.generic_visit(node)


class ShellExecutionBoundaryTests(unittest.TestCase):
    def test_worker_device_commands_share_the_process_executor(self):
        path = ROOT / "worker/device_actions.py"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        calls = [
            ast.unparse(node)
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name) and node.func.value.id == "subprocess"
        ]
        # No raw subprocess in the Worker device surface.
        self.assertEqual(calls, [])
        checked = [
            ast.unparse(node)
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id == "run_checked_command"
        ]
        # PNG bytes stay byte-exact (text=False) and become the data URL the
        # Worker device API returns (worker/tests/test_device_actions.py).
        self.assertIn(
            "run_checked_command(['adb', '-s', serials[0], 'exec-out', 'screencap', '-p'], "
            "timeout=30, text=False)",
            checked,
        )

    def test_scrcpy_uses_shared_process_execution(self):
        path = ROOT / "features/devices/scrcpy_stream.py"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        direct = [
            ast.unparse(node) for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name) and node.func.value.id == "subprocess"
        ]
        self.assertEqual(direct, [])
        calls = {node.func.id for node in ast.walk(tree)
                 if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)}
        self.assertTrue({"run_local_command", "start_detached_process", "stop_detached_process"} <= calls)
        self.assertTrue(any(isinstance(node, ast.keyword) and node.arg == "target"
                            and isinstance(node.value, ast.Name) and node.value.id == "run_periodic_sync"
                            for node in ast.walk(tree)))

    def test_migrated_async_process_consumers_use_foundation(self):
        for relative in (
            "features/kkagent/session.py",
            "features/redmine/analysis/kkagent/analyzer.py",
            "features/redmine/analysis/kkagent/evidence_preflight.py",
            "features/test_execution/suite_tasks.py",
        ):
            tree = ast.parse((ROOT / relative).read_text(encoding="utf-8"))
            calls = [node.func for node in ast.walk(tree) if isinstance(node, ast.Call)]
            self.assertFalse(any(isinstance(func, ast.Attribute) and
                                 func.attr == "create_subprocess_exec" for func in calls), relative)
            self.assertTrue(any(isinstance(func, ast.Name) and
                                func.id == "start_async_process" for func in calls), relative)

    def test_raw_subprocess_calls_are_registered_exceptions(self):
        """Every raw subprocess call must be a registered long-lived exception.

        The executor already covers timeout-bound argv commands and byte-exact
        capture; a new raw ``subprocess.run`` bypasses process-group cleanup,
        the output cap and cooperative cancellation, so it needs a deliberate
        registration here.
        """
        unregistered: dict[str, list[str]] = {}
        for scan_dir in SCAN_DIRS:
            for path in sorted((ROOT / scan_dir).rglob("*.py")):
                if "tests" in path.relative_to(ROOT).parts:
                    continue
                relative = path.relative_to(ROOT).as_posix()
                if relative in RAW_SUBPROCESS_ALLOWLIST:
                    continue
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                raw = [
                    f"line {node.lineno}: {ast.unparse(node)[:80]}"
                    for node in ast.walk(tree)
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in _RAW_SUBPROCESS_ATTRS
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "subprocess"
                ]
                if raw:
                    unregistered[relative] = raw
        self.assertEqual(
            unregistered,
            {},
            "raw subprocess call outside the registered exceptions; use "
            "foundation.processes.run_local_command / run_checked_command "
            "(or register a justified long-lived exception):\n"
            + "\n".join(f"{path}: {calls}" for path, calls in unregistered.items()),
        )

    def test_shell_true_only_in_audited_boundaries(self):
        violations: list[str] = []
        parse_errors: list[str] = []
        for scan_dir in SCAN_DIRS:
            for path in sorted((ROOT / scan_dir).rglob("*.py")):
                if "tests" in path.relative_to(ROOT).parts:
                    continue
                relative = path.relative_to(ROOT).as_posix()
                try:
                    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                except (OSError, SyntaxError) as exc:
                    # 损坏/不可读文件不得静默绕过：未登记豁免即翻红。
                    if relative not in UNPARSEABLE_ALLOWLIST:
                        parse_errors.append(f"{relative}: {exc}")
                    continue
                if relative in ALLOWED_SHELL_TRUE_FILES:
                    continue
                os_aliases, shell_calls = _shell_api_names(tree)
                visitor = _ShellTrueVisitor(relative, os_aliases, shell_calls)
                visitor.visit(tree)
                violations.extend(visitor.violations)
        self.assertEqual(
            parse_errors,
            [],
            "unparseable source files in shell-boundary scan dirs (would silently "
            "bypass the shell=True gate); register in UNPARSEABLE_ALLOWLIST only if "
            "genuinely a template/generated artifact:\n" + "\n".join(parse_errors),
        )
        self.assertEqual(
            violations,
            [],
            "shell=True / os.system found outside audited boundaries:\n"
            + "\n".join(violations),
        )


if __name__ == "__main__":
    unittest.main()
