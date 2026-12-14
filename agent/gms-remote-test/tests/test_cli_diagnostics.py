"""CLI help, command suggestions, read-only diagnostics and output contracts."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "agent" / "gms-remote-test" / "runtime" / "gms-remote-test.sh"
SCRIPT_ARG = SCRIPT.as_posix()
BASH = os.environ.get("SHELL", "")
if Path(BASH).name.lower() not in {"bash", "bash.exe"} or not Path(BASH).is_file():
    BASH = "bash"

sys.path.insert(0, str(SCRIPT.parent))
from gms_agent import cli_inventory  # noqa: E402


# Controller URL on loopback keeps _is_test_host() true so the local adb
# branch (stubbed via PATH) is exercised without SSH or a real device.
BASE_ENV = {
    "GMS_REMOTE_TEST_SERVER": "https://127.0.0.1:5001",
}


class CliDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        config_root = self.root / "config"
        state_root = self.root / "state"
        config_root.mkdir()
        state_root.mkdir()
        self.env = {
            **os.environ,
            **BASE_ENV,
            "XDG_CONFIG_HOME": str(config_root),
            "XDG_STATE_HOME": str(state_root),
            "HOME": str(self.root / "home"),
        }
        (self.root / "home").mkdir()
        self.state_root = state_root

    def run_cli(self, *args: str) -> subprocess.CompletedProcess:
        """Execute the real script through its dispatcher (production path)."""
        return subprocess.run(
            [BASH, SCRIPT_ARG, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self.env,
        )

    def run_snippet(self, snippet: str) -> subprocess.CompletedProcess:
        """Source the script and run a snippet (for overriding inner helpers)."""
        command = f'source "$1"\n{snippet}\n'
        return subprocess.run(
            [BASH, "-c", command, "bash", SCRIPT_ARG],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self.env,
        )

    def test_sdk_http_timeout_is_overridable_and_scoped_to_sdk_calls(self):
        result = self.run_snippet('''
set -e
unset GMS_SDK_CURL_TIMEOUT
CURL_TIMEOUT=23
GMS_RT_OUTPUT=json
api_call() {
    printf 'timeout=%s\\n' "$CURL_TIMEOUT" >&2
    printf '{"data":{}}\\n'
}
gms-rt-sdk-search --source sdk --revision HEAD --query needle
gms-rt-sdk-read signed-result
printf 'global=%s\\n' "$CURL_TIMEOUT" >&2
GMS_SDK_CURL_TIMEOUT=615
gms-rt-sdk-search --source sdk --revision HEAD --query needle
gms-rt-sdk-read signed-result
printf 'global=%s\\n' "$CURL_TIMEOUT" >&2
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        observed = [line for line in result.stderr.splitlines()
                    if line.startswith(("timeout=", "global="))]
        self.assertEqual(observed, [
            "timeout=480", "timeout=480", "global=23",
            "timeout=615", "timeout=615", "global=23",
        ])

    def test_sdk_exact_search_uses_only_the_exact_controller_endpoint(self):
        result = self.run_snippet('''
set -e
GMS_RT_OUTPUT=json
api_call() {
    printf '%s\\n' "$1" >&2
    printf '{"data":{}}\\n'
}
gms-rt-sdk-search --source sdk --revision HEAD --query needle \\
  --path frameworks/base/A.java --repo-scope frameworks/base --exact-path
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("/sdk/search/exact?", result.stderr)
        self.assertIn("&path=frameworks%2Fbase%2FA.java", result.stderr)
        self.assertNotIn("path_filter=", result.stderr)

    # ------------------------------------------------------------------
    # Global --help / -h interception
    # ------------------------------------------------------------------

    def test_help_flag_prints_usage_instead_of_positional_leak(self):
        result = self.run_cli("gms-rt-devices-snapshot", "--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Usage: gms-rt-devices-snapshot <device_id>", result.stdout)
        self.assertNotIn('"--help"', result.stdout)

    def test_short_help_flag_prints_usage(self):
        result = self.run_cli("gms-rt-devices-info", "-h")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Usage: gms-rt-devices-info", result.stdout)

    def test_test_start_help_provides_gts_interactive_suite_paths(self):
        usage = self.run_cli("gms-rt-test-start", "--help")
        self.assertEqual(usage.returncode, 0, usage.stderr)
        self.assertIn("<suite>", usage.stdout)
        result = self.run_snippet("_gms_rt_test_start_help")
        self.assertEqual(result.returncode, 0, result.stderr)
        examples = [line.strip() for line in result.stdout.splitlines()
                    if line.strip().startswith("gms-rt-test-start ") and " GTS-INTERACTIVE " in line]
        self.assertEqual(len(examples), 2)
        self.assertTrue(all(line.endswith("/path/to/android-gts/tools") for line in examples))

    def test_help_flag_respects_json_output_contract(self):
        result = self.run_cli("gms-rt-devices-wait", "--json", "--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["command"], "gms-rt-devices-wait")
        self.assertIn("<devices>", payload["usage"])

    def test_help_with_extra_arguments_still_reaches_the_command(self):
        # Only a sole --help/-h is intercepted; anything else must keep the
        # historical behavior so per-command parsers stay in charge.
        result = self.run_cli("gms-rt-devices-wait", "DEV", "--state", "bogus")
        self.assertEqual(result.returncode, 2)
        self.assertIn("--state requires online, fastboot, or any", result.stderr)

    # ------------------------------------------------------------------
    # Closest-match hints for unknown commands
    # ------------------------------------------------------------------

    def test_unknown_command_suggests_closest_match(self):
        result = self.run_cli("gms-rt-devices-shel")
        self.assertEqual(result.returncode, 2)
        self.assertIn("Unknown command: gms-rt-devices-shel", result.stderr)
        self.assertIn("gms-rt-devices-shell", result.stderr)
        self.assertIn("Closest matches:", result.stderr)

    def test_unknown_command_without_match_points_at_help(self):
        result = self.run_cli("gms-rt-xyzzyq")
        self.assertEqual(result.returncode, 2)
        self.assertIn("Unknown command: gms-rt-xyzzyq", result.stderr)
        self.assertIn("gms-rt-system-help", result.stderr)

    # ------------------------------------------------------------------
    # gms-rt-devices-diag read-only front door
    # ------------------------------------------------------------------

    def _service_token_env(self):
        token_file = self.root / "agent.token"
        token_file.write_text("test-token\n", encoding="utf-8")
        token_file.chmod(0o600)
        self.env["GMS_AUTH_TOKEN_FILE"] = str(token_file)

    def _stub_adb(self) -> Path:
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "adb"
        stub.write_text(
            "#!/bin/bash\n"
            'if [ "$1" = "devices" ]; then echo "DIAGDEV\tdevice product:box"; exit 0; fi\n'
            'echo "stub-adb: $*"\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)
        self.env["PATH"] = f"{bin_dir}{os.pathsep}{self.env.get('PATH', '')}"
        return bin_dir

    def test_diag_requires_device_and_command(self):
        result = self.run_cli("gms-rt-devices-diag")
        self.assertEqual(result.returncode, 2)
        self.assertIn("设备ID必填", result.stderr)
        result = self.run_cli("gms-rt-devices-diag", "DIAGDEV")
        self.assertEqual(result.returncode, 2)
        self.assertIn("缺少诊断命令", result.stderr)

    def test_diag_allowlisted_command_runs_and_is_audited(self):
        self._service_token_env()
        self._stub_adb()
        result = self.run_cli(
            "gms-rt-devices-diag", "DIAGDEV", "getprop ro.build.fingerprint"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("stub-adb: -s DIAGDEV shell getprop ro.build.fingerprint", result.stdout)
        audit = self.state_root / "gms-remote-test" / "diag-audit.log"
        lines = audit.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("\tDIAGDEV\tgetprop ro.build.fingerprint\tstart", lines[0])
        self.assertIn("\texit=0", lines[1])

    def test_diag_denies_non_allowlisted_command_without_approval_token(self):
        self._service_token_env()
        self._stub_adb()
        result = self.run_cli("gms-rt-devices-diag", "DIAGDEV", "reboot")
        self.assertEqual(result.returncode, 4)
        self.assertIn("一次性审批令牌", result.stderr)
        self.assertEqual(result.stdout, "")
        audit = self.state_root / "gms-remote-test" / "diag-audit.log"
        self.assertIn("exit=4", audit.read_text(encoding="utf-8"))

    def test_optional_config_denial_does_not_poison_shell_or_snapshot_status(self):
        self._service_token_env()
        for command in ("gms-rt-devices-shell DIAGDEV 'ls /vendor/etc/permissions'",
                        "gms-rt-devices-snapshot DIAGDEV"):
            with self.subTest(command=command):
                result = self.run_snippet('''
_is_test_host() { return 1; }
api_call() { _record_api_exit_code 4; return 4; }
ssh() { printf '%s\n' 'diagnostic output' 'topResumedActivity=com.example.app' 'mDreamingLockscreen=false' '[ro.build.id]: [test]' '[ro.boot.mode]: [normal]'; }
GMS_RT_TYPED_READONLY=1
_gms_rt_dispatch ''' + command + ' --json --non-interactive')
                self.assertEqual(result.returncode, 0, result.stderr)
                payload = json.loads(result.stdout)
                self.assertTrue(payload["ok"], payload)
                if "snapshot" in command:
                    self.assertEqual(payload["data"]["collected"], 9)
                    self.assertEqual(payload["data"]["errors"], [])
                else:
                    self.assertIn("diagnostic output", payload["output"])

    def test_optional_config_denial_does_not_mask_actual_ssh_failure(self):
        self._service_token_env()
        result = self.run_snippet('''
_is_test_host() { return 1; }
api_call() { _record_api_exit_code 4; return 4; }
ssh() { echo 'Worker SSH failed' >&2; return 255; }
GMS_RT_TYPED_READONLY=1
_gms_rt_dispatch gms-rt-devices-shell DIAGDEV 'ls /vendor/etc/permissions' --json
''')
        self.assertEqual(result.returncode, 7, result.stderr)
        payload = json.loads(result.stdout)
        self.assertFalse(payload["ok"])
        self.assertIn("Worker SSH failed", payload["diagnostics"])

    def test_ssh_configuration_uses_canonical_deployment_without_symlink(self):
        project = self.root / "project"
        deployment = project / "configs/local/deployment.json"
        deployment.parent.mkdir(parents=True)
        deployment.write_text(json.dumps({
            "ubuntu_host": "192.0.2.10", "ubuntu_user": "fixture-user", "ssh_port": 2222,
        }), encoding="utf-8")
        self.env["GMS_WEB_APP_DIR"] = str(project)
        for legacy_exists in (False, True):
            with self.subTest(legacy_exists=legacy_exists):
                if legacy_exists:
                    (project / "configs/config.json").write_text(json.dumps({
                        "ubuntu_host": "192.0.2.99", "ubuntu_user": "legacy-user",
                    }), encoding="utf-8")
                result = self.run_snippet("_resolve_ssh_host")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), "192.0.2.10 fixture-user 2222")
        self.assertFalse((project / "configs/config.json").is_symlink())

    def test_missing_debug_apk_reports_actionable_json_diagnostics(self):
        result = self.run_cli("gms-rt-debug-session-request", "worker", "SERIAL", "com.android.vending",
                              "/product/priv-app/Phonesky/Phonesky.apk", "--json", "--non-interactive")
        self.assertEqual(result.returncode, 2, result.stderr)
        payload = json.loads(result.stdout)
        self.assertFalse(payload["ok"])
        self.assertIn("Agent host", payload["diagnostics"])
        self.assertIn("installed=true", payload["diagnostics"])

    def test_diag_denies_shell_metacharacters(self):
        self._service_token_env()
        self._stub_adb()
        # First token must be allowlisted so the gate reaches the
        # metacharacter check (a bad first token is rejected earlier with
        # the approval-token guidance instead).
        result = self.run_cli(
            "gms-rt-devices-diag", "DIAGDEV", "getprop ro.build.fingerprint; reboot"
        )
        self.assertEqual(result.returncode, 4)
        self.assertIn("元字符", result.stderr)

    def test_diag_allows_single_restricted_pipe_like_mcp(self):
        # MCP gms_rt_shell 放行 "getprop | grep build" 一类的单管道过滤；
        # CLI typed-readonly 门禁必须接受同一形态（工具契约一致）。
        self._service_token_env()
        self._stub_adb()
        result = self.run_cli("gms-rt-devices-diag", "DIAGDEV", "getprop | grep build")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("stub-adb: -s DIAGDEV shell getprop | grep build", result.stdout)

    def test_diag_rejects_non_filter_pipe_tail(self):
        self._service_token_env()
        self._stub_adb()
        result = self.run_cli("gms-rt-devices-diag", "DIAGDEV", "getprop | reboot")
        self.assertEqual(result.returncode, 4)
        self.assertIn("grep/wc/head/tail", result.stderr)

    def test_diag_rejects_double_pipe(self):
        self._service_token_env()
        self._stub_adb()
        result = self.run_cli(
            "gms-rt-devices-diag", "DIAGDEV", "getprop | grep a | wc -l"
        )
        self.assertEqual(result.returncode, 4)
        self.assertIn("管道", result.stderr)

    # ------------------------------------------------------------------
    # Snapshot diagnostic bundle
    # ------------------------------------------------------------------

    def test_snapshot_reports_collected_total_and_per_probe_errors(self):
        self.env["GMS_RT_OUTPUT"] = "json"
        snippet = """
gms-rt-devices-shell() {
  case "$2" in
    "getprop ro.build.fingerprint") echo "brand/model:/target:1.0/1:eng" ;;
    "cat /proc/cmdline") echo "console=ttyS0,115200 androidboot.vba=1" ;;
    *) return 7 ;;
  esac
}
gms-rt-devices-snapshot DIAGDEV
"""
        result = self.run_snippet(snippet)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["collected"], 2)
        self.assertEqual(payload["total"], 9)
        self.assertEqual(
            payload["fingerprint"], "brand/model:/target:1.0/1:eng"
        )
        self.assertEqual(
            payload["kernel_cmdline"], "console=ttyS0,115200 androidboot.vba=1"
        )
        self.assertIsNone(payload["focused_activity"])
        self.assertIsNone(payload["boot_props"])
        self.assertEqual(len(payload["errors"]), 7)
        failed = {item["probe"]: item for item in payload["errors"]}
        self.assertEqual(failed["dumpsys battery"]["exit_code"], 7)
        self.assertEqual(
            failed["dumpsys battery"]["error"], "command failed (exit 7)"
        )
        self.assertNotIn("getprop ro.build.fingerprint", failed)

    def test_snapshot_failure_reason_carries_stderr_excerpt(self):
        self.env["GMS_RT_OUTPUT"] = "json"
        snippet = """
gms-rt-devices-shell() {
  echo "error: device 'DIAGDEV' offline" >&2
  return 1
}
gms-rt-devices-snapshot DIAGDEV
"""
        result = self.run_snippet(snippet)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["collected"], 0)
        offline = [
            item
            for item in payload["errors"]
            if "offline" in item["error"]
        ]
        self.assertTrue(offline, payload["errors"])
        self.assertEqual(offline[0]["exit_code"], 1)

    # ------------------------------------------------------------------
    # Machine catalog: new command + output_shape
    # ------------------------------------------------------------------

    def test_catalog_lists_diag_as_agent_safe_with_output_shape(self):
        result = self.run_cli("gms-rt-system-commands")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        commands = {item["name"]: item for item in payload["commands"]}
        diag = commands["gms-rt-devices-diag"]
        self.assertEqual(diag["mode"], "read_only")
        self.assertTrue(diag["agent_safe_unattended"])
        self.assertFalse(diag["requires_explicit_authorization"])
        self.assertEqual(diag["output_shape"], "data-object")
        self.assertEqual(commands["gms-rt-devices-list"]["output_shape"], "data-array")
        self.assertEqual(commands["gms-rt-devices-console"]["output_shape"], "data-mixed")

    def test_catalog_is_available_without_controller_or_profile(self):
        env = dict(self.env)
        env.pop("GMS_REMOTE_TEST_SERVER", None)
        env.pop("GMS_RT_PROFILE", None)
        env.pop("GMS_AGENT_PROFILE", None)
        env["GMS_PORT"] = "65534"
        result = subprocess.run(
            [
                BASH,
                SCRIPT_ARG,
                "gms-rt-system-commands",
                "--json",
                "--non-interactive",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertTrue(payload["ok"])
        self.assertGreater(len(payload["data"]["commands"]), 0)

    # Profile resolution without a writable temporary directory.

    def test_profile_resolution_does_not_need_writable_tmpdir(self):
        self.env["TMPDIR"] = str(self.root / "no-such-tmpdir")
        result = self.run_snippet('printf "mode=%s\\n" "$_gms_profile_mode"')
        self.assertEqual(result.returncode, 0, result.stderr)
        # No profile store entries + explicit GMS_REMOTE_TEST_SERVER in the
        # sandbox => the resolver must answer "human", never the generic
        # resolution failure.
        self.assertEqual(result.stdout.strip(), "mode=human")
        self.assertNotIn("无法解析", result.stderr)
        self.assertNotIn("解析器", result.stderr)

    def test_approval_create_help_documents_human_session_path(self):
        # The dispatcher answers a sole --help with the catalog usage line;
        # the detailed human-session guidance lives in the command's own
        # -h branch, reached when --help appears among other arguments or
        # when the function is called directly (sourced mode).
        result = self.run_cli("gms-rt-approval-create", "--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Usage: gms-rt-approval-create", result.stdout)
        detailed = self.run_snippet("gms-rt-approval-create --help")
        self.assertEqual(detailed.returncode, 0, detailed.stderr)
        self.assertIn("Usage: gms-rt-approval-create", detailed.stdout)
        self.assertIn("export GMS_RT_HUMAN_SESSION=1", detailed.stdout)
        self.assertIn("prompts for login", detailed.stdout)
        catalog = self.run_cli("gms-rt-system-command-describe",
                               "gms-rt-approval-create")
        self.assertEqual(catalog.returncode, 0, catalog.stderr)
        self.assertIn("GMS_RT_HUMAN_SESSION", catalog.stdout)

    # ------------------------------------------------------------------
    # Discovery: shared filter matching, spelling aliases, completion
    # ------------------------------------------------------------------

    def _catalog_names(self, *args: str) -> list[str]:
        result = self.run_cli("gms-rt-system-commands", *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return [item["name"] for item in json.loads(result.stdout)["commands"]]

    def test_system_commands_filters_match_the_shared_inventory_rules(self):
        registry = json.loads(
            (SCRIPT.parent / "cli" / "command-registry.json").read_text(encoding="utf-8")
        )
        matching = cli_inventory.matching_commands
        cases = (
            ("--group", "devices", {"group": "devices"}),
            ("--group", "DEVICES", {"group": "devices"}),
            ("--group", "apk", {"group": "apk"}),
            ("--query", "artifact", {"query": "artifact"}),
            ("--query", "auth login", {"query": "auth login"}),
        )
        for option, value, filters in cases:
            with self.subTest(option=option, value=value):
                expected = [item["name"] for item in matching(registry, **filters)]
                self.assertEqual(self._catalog_names(option, value), expected)

    def test_system_commands_group_and_query_combine(self):
        both = self._catalog_names("--group", "devices", "--query", "wait")
        self.assertTrue(both)
        self.assertTrue(all(name.startswith("gms-rt-devices-") for name in both), both)
        self.assertIn("gms-rt-devices-wait", both)

    def test_system_commands_rejects_a_filter_without_a_value(self):
        result = self.run_cli("gms-rt-system-commands", "--group")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("--group requires a value", result.stderr)

    def test_system_commands_fail_closed_on_a_malformed_registry(self):
        # Work on a private copy: the shared worktree registry may belong to a
        # concurrent session and must never be rewritten by a test.
        runtime = self.root / "runtime"
        shutil.copytree(SCRIPT.parent, runtime)
        shutil.copy2(SCRIPT.parent.parent / "package.yaml", self.root / "package.yaml")
        registry = runtime / "cli" / "command-registry.json"
        payload = json.loads(registry.read_text(encoding="utf-8"))
        payload[0]["category"] = {"not": "text"}
        registry.write_text(json.dumps(payload), encoding="utf-8")
        result = subprocess.run(
            [BASH, str(runtime / "gms-remote-test.sh"),
             "gms-rt-system-commands", "--group", "devices"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self.env,
        )
        self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("filter failed", result.stderr)

    def test_command_describe_accepts_the_same_spellings_as_the_mcp_adapter(self):
        canonical = self.run_cli(
            "gms-rt-system-command-describe", "gms-rt-devices-list", "--json"
        )
        self.assertEqual(canonical.returncode, 0, canonical.stderr)
        expected = json.loads(canonical.stdout)["data"]
        for spelling in ("devices-list", "gms_rt_devices_list", "rt-devices-list",
                         "  DEVICES-LIST "):
            with self.subTest(spelling=spelling):
                result = self.run_cli(
                    "gms-rt-system-command-describe", spelling, "--json"
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout)["data"], expected)

    def test_command_describe_keeps_unknown_and_unsafe_names_out(self):
        unknown = self.run_cli("gms-rt-system-command-describe", "not-a-command")
        self.assertEqual(unknown.returncode, 2)
        self.assertIn("Unknown command: not-a-command", unknown.stderr)
        unsafe = self.run_cli("gms-rt-system-command-describe", "devices-list;id")
        self.assertEqual(unsafe.returncode, 2)
        self.assertIn("Invalid command name", unsafe.stderr)

    def test_help_emits_local_bash_completion_from_the_registry(self):
        registry = json.loads(
            (SCRIPT.parent / "cli" / "command-registry.json").read_text(encoding="utf-8")
        )
        result = self.run_cli("gms-rt-system-help", "--bash-completion")
        self.assertEqual(result.returncode, 0, result.stderr)
        registered = {item["name"] for item in registry}
        completed = {
            line.split()[-1]
            for line in result.stdout.splitlines()
            if line.startswith("complete -F _gms_rt_complete ")
        }
        self.assertEqual(completed, registered | {"gms-rt"})
        # One program source: the emitted script must resolve the registry at
        # completion time instead of embedding a second command list or a
        # typed input schema.
        self.assertIn("command-registry.json", result.stdout)
        self.assertNotIn("inputSchema", result.stdout)
        completion = self.root / "completion.sh"
        completion.write_text(result.stdout, encoding="utf-8")
        self.assertEqual(subprocess.run([BASH, "-n", str(completion)]).returncode, 0)

    def test_bash_completion_takes_at_most_one_shell_name(self):
        accepted = self.run_cli("gms-rt-system-help", "--bash-completion", "bash")
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertIn("complete -F _gms_rt_complete gms-rt", accepted.stdout)
        for extra in (["zsh"], ["bash", "extra"], ["extra", "bash"]):
            with self.subTest(arguments=extra):
                result = self.run_cli("gms-rt-system-help", "--bash-completion", *extra)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertIn("Usage: gms-rt-system-help --bash-completion [bash]",
                              result.stderr)

    def test_completion_option_words_come_from_the_runtime_option_table(self):
        # No second hand-written flag list: the emitted global words must equal
        # the machine contract, and the preview word must follow the registry's
        # local_request_preview declarations.
        registry = json.loads(
            (SCRIPT.parent / "cli" / "command-registry.json").read_text(encoding="utf-8")
        )
        capabilities = self.run_cli("gms-rt-system-capabilities", "--json")
        self.assertEqual(capabilities.returncode, 0, capabilities.stderr)
        declared = {
            token.split()[0]
            for token in json.loads(capabilities.stdout)["data"]["global_options"]
        }
        completion = self.run_cli("gms-rt-system-help", "--bash-completion")
        self.assertEqual(completion.returncode, 0, completion.stderr)
        emitted = dict(
            re.findall(
                r"^(_gms_rt_completion_[a-z_]+_words)='([^']*)'$", completion.stdout, re.M
            )
        )
        self.assertEqual(set(emitted["_gms_rt_completion_global_words"].split()), declared)
        self.assertEqual(emitted["_gms_rt_completion_preview_words"].split(), ["--dry-run"])
        self.assertTrue(any(entry.get("local_request_preview") for entry in registry))

    def test_help_option_list_matches_the_machine_contract(self):
        help_output = self.run_cli("gms-rt-system-help")
        self.assertEqual(help_output.returncode, 0, help_output.stderr)
        capabilities = self.run_cli("gms-rt-system-capabilities", "--json")
        declared = [
            token.split()[0]
            for token in json.loads(capabilities.stdout)["data"]["global_options"]
        ]
        documented: list[str] = []
        collecting = False
        for line in help_output.stdout.splitlines():
            if line.startswith("Global options:"):
                collecting = True
            elif collecting:
                if not line.strip():
                    break
                documented.append(line.split()[0])
        # Help additionally advertises the conditional per-command preview.
        self.assertEqual([token for token in documented if token != "--dry-run"], declared)

    def test_completion_offers_registry_options_for_the_selected_command(self):
        completion = self.root / "completion.sh"
        result = self.run_cli("gms-rt-system-help", "--bash-completion")
        self.assertEqual(result.returncode, 0, result.stderr)
        completion.write_text(result.stdout, encoding="utf-8")
        script = (
            'source "$1"\n'
            '_gms_rt_complete_probe() {\n'
            '    COMP_WORDS=("$@"); COMP_CWORD=$(( $# - 1 )); _gms_rt_complete\n'
            '    printf "%s\\n" "${COMPREPLY[@]}"\n'
            '}\n'
            '_gms_rt_complete_probe gms-rt gms-rt-devi\n'
            'echo ---\n'
            '_gms_rt_complete_probe gms-rt-system-commands --q\n'
            'echo ---\n'
            '_gms_rt_complete_probe gms-rt-knowledge-ask --d\n'
            'echo ---\n'
            '_gms_rt_complete_probe gms-rt-devices-list --d\n'
            'echo ---\n'
            '_gms_rt_complete_probe gms-rt gms-rt-system-commands --q\n'
            'echo ---\n'
            '_gms_rt_complete_probe gms-rt gms-rt-devices-list --d\n'
        )
        probe = subprocess.run(
            [BASH, "-c", script, "bash", str(completion)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self.env,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr)
        names, group_word, preview_word, plain_word, umbrella_group, umbrella_plain = (
            probe.stdout.split("---")
        )
        # The umbrella form offers the prefix-qualified spelling, which is the
        # only subcommand spelling the dispatcher accepts.
        self.assertIn("gms-rt-devices-list", names.split())
        self.assertNotIn("devices-list", names.split())
        self.assertEqual(set(group_word.split()), {"--query", "--quiet"})
        # --dry-run is advertised only where the registry declares a preview.
        self.assertEqual(preview_word.split(), ["--dry-run"])
        self.assertNotIn("--dry-run", plain_word.split())
        # `gms-rt <command> --opt` completes the same options as the link.
        self.assertEqual(umbrella_group.split(), group_word.split())
        self.assertEqual(umbrella_plain.split(), plain_word.split())

    def test_bash_completion_needs_no_controller(self):
        # A dead loopback Controller plus an unconfigured profile store: the
        # completion program must still be generated and must not probe them.
        env = dict(self.env)
        env["GMS_REMOTE_TEST_SERVER"] = "https://127.0.0.1:9"
        env.pop("GMS_RT_PROFILE", None)
        env.pop("GMS_AGENT_PROFILE", None)
        result = subprocess.run(
            [BASH, SCRIPT_ARG, "gms-rt-system-help", "--bash-completion"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("curl", result.stdout)
        script = self.root / "completion.sh"
        script.write_text(result.stdout, encoding="utf-8")
        probe = subprocess.run(
            [
                BASH,
                "-c",
                'source "$1"\n'
                'COMP_WORDS=(gms-rt-system-commands --g); COMP_CWORD=1; '
                '_gms_rt_complete; printf "%s\\n" "${COMPREPLY[@]}"\n',
                "bash",
                str(script),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertIn("--group", probe.stdout.split())

    # ------------------------------------------------------------------
    # Zsh completion shares the registry and the runtime option table
    # ------------------------------------------------------------------

    def _zsh(self) -> str:
        return shutil.which("zsh") or ""

    def test_zsh_completion_registers_one_pattern_and_no_command_list(self):
        zsh = self._zsh()
        if not zsh:
            self.skipTest("zsh is not installed")
        result = self.run_cli("gms-rt-system-help", "--zsh-completion")
        self.assertEqual(result.returncode, 0, result.stderr)
        script = self.root / "completion.zsh"
        script.write_text(result.stdout, encoding="utf-8")
        self.assertEqual(subprocess.run([zsh, "-n", str(script)]).returncode, 0)
        registrations = [
            line.strip() for line in result.stdout.splitlines()
            if line.strip().startswith("compdef")
        ]
        self.assertIn("compdef _gms_rt_complete gms-rt", registrations)
        self.assertIn("compdef -p _gms_rt_complete 'gms-rt-*'", registrations)
        # Zsh resolves gms-rt-* through that one pattern: no per-command names.
        self.assertEqual(len(registrations), 2, registrations)
        self.assertNotIn("complete -F", result.stdout)
        self.assertNotIn("inputSchema", result.stdout)

    def test_zsh_completion_reuses_the_runtime_option_table(self):
        zsh = self._zsh()
        if not zsh:
            self.skipTest("zsh is not installed")
        capabilities = self.run_cli("gms-rt-system-capabilities", "--json")
        declared = {
            token.split()[0]
            for token in json.loads(capabilities.stdout)["data"]["global_options"]
        }
        bash_completion = self.run_cli("gms-rt-system-help", "--bash-completion")
        zsh_completion = self.run_cli("gms-rt-system-help", "--zsh-completion")
        self.assertEqual(zsh_completion.returncode, 0, zsh_completion.stderr)

        def assignments(text: str) -> dict[str, list[str]]:
            return {
                key: value.split()
                for key, value in re.findall(
                    r"^(_gms_rt_completion_[a-z_]+_words)='([^']*)'$", text, re.M
                )
            }

        bash_words, zsh_words = assignments(bash_completion.stdout), assignments(
            zsh_completion.stdout
        )
        self.assertEqual(set(zsh_words), set(bash_words))
        self.assertEqual(zsh_words, bash_words)
        self.assertEqual(set(zsh_words["_gms_rt_completion_global_words"]), declared)

    def test_zsh_completion_takes_at_most_one_shell_name(self):
        zsh = self._zsh()
        if not zsh:
            self.skipTest("zsh is not installed")
        accepted = self.run_cli("gms-rt-system-help", "--zsh-completion", "zsh")
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertIn("compdef -p _gms_rt_complete", accepted.stdout)
        for extra in (["bash"], ["zsh", "extra"]):
            with self.subTest(arguments=extra):
                result = self.run_cli("gms-rt-system-help", "--zsh-completion", *extra)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertIn("Usage: gms-rt-system-help --zsh-completion [zsh]",
                              result.stderr)

    def test_zsh_completion_completes_through_zle(self):
        # Real ZLE completion driven through zpty: the pattern registration must
        # offer registry options, the preview flag only where declared, and a
        # value-taking option must offer profile names.
        zsh = self._zsh()
        if not zsh:
            self.skipTest("zsh is not installed")
        generated = self.run_cli("gms-rt-system-help", "--zsh-completion")
        self.assertEqual(generated.returncode, 0, generated.stderr)
        script = self.root / "completion.zsh"
        script.write_text(generated.stdout, encoding="utf-8")
        profiles = self.root / "config/gms-agent/profiles"
        profiles.mkdir(parents=True)
        for name in ("prod", "stage"):
            (profiles / f"{name}.toml").write_text("x", encoding="utf-8")
        zle = self.root / "zle.zsh"
        zle.write_text(
            "zmodload zsh/zpty\n"
            "zpty -b z zsh -f -i\n"
            f"zpty -w z 'autoload -Uz compinit; compinit -u -d {self.root}/dump'\n"
            f"zpty -w z 'source {script}'\n"
            "zpty -w z 'PS1=\"R> \"; RPROMPT=\"\"'\n"
            "sleep 1.5\n"
            "while zpty -r -t z c 2>/dev/null; do :; done\n"
            "probe() {\n"
            "  local typed=$1 want=$2 acc=\"\"\n"
            "  zpty -w -n z \"$typed\"$'\\t'\n"
            "  for i in {1..40}; do\n"
            "    if zpty -r -t z c 2>/dev/null; then acc+=$c; fi\n"
            "    acc=${acc//[$'\\a\\r']/}\n"
            "    [[ $acc == *$want* ]] && break\n"
            "    sleep 0.1\n"
            "  done\n"
            "  if [[ $acc == *$want* ]]; then print \"PASS $want\"\n"
            "  else print \"FAIL $want\" >&2; fi\n"
            "  zpty -w -n z $'\\u0003'\n"
            "  sleep 0.3\n"
            "  while zpty -r -t z c 2>/dev/null; do :; done\n"
            "}\n"
            "probe $'gms-rt-system-commands --quer' '--query'\n"
            "probe $'gms-rt gms-rt-devi' 'gms-rt-devices-'\n"
            "probe $'gms-rt-knowledge-ask --d' '--dry-run'\n"
            "probe $'gms-rt-devices-list --profile ' 'prod'\n"
            "probe $'gms-rt gms-rt-system-commands --quer' '--query'\n"
            "probe $'gms-rt gms-rt-devices-list --in' '--insecure'\n"
            "probe $'gms-rt gms-rt-knowledge-ask --d' '--dry-run'\n"
            "zpty -d z\n",
            encoding="utf-8",
        )
        completed = subprocess.run(
            [zsh, "-f", str(zle)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self.env,
            timeout=120,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(
            [line for line in completed.stdout.splitlines() if line.startswith("PASS")],
            [
                "PASS --query", "PASS gms-rt-devices-", "PASS --dry-run", "PASS prod",
                "PASS --query", "PASS --insecure", "PASS --dry-run",
            ],
            completed.stdout + completed.stderr,
        )


if __name__ == "__main__":
    unittest.main()
