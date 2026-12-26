"""Shared options, bounded preparation templates and observational telemetry."""

import io
from types import SimpleNamespace

import pytest

from features.automation.telemetry import run_progress
from foundation.proc.command_result import CommandResult
from foundation.task_runtime.execution_spec import ExecutionSpecError, build_argv_from_spec
from foundation.tradefed.execution_options import matches_device_selector, validate_execution_options
from foundation.tradefed.progress import parse_progress_line
from worker.runtime import prepare_test_devices


def test_explicit_shard_count_is_used_and_cannot_exceed_leases():
    spec = {'test_type': 'cts', 'suite_path': '/opt/GMS-Suite/android-cts/tools', 'devices': ['A', 'B', 'C'], 'shard_count': 2}
    argv = build_argv_from_spec(spec)
    assert argv[argv.index('--device-args') + 1] == '--shard-count 2 -s A -s B -s C'
    with pytest.raises(ExecutionSpecError, match='cannot exceed'):
        build_argv_from_spec({**spec, 'shard_count': 4})


@pytest.mark.parametrize('value', [{'preparations': ['shell rm -rf /']}, {'shard_count': True},
                                  {'execution_timeout_seconds': 3}, {'preparations': ['wifi_on', 'wifi_on']}])
def test_unsafe_or_unbounded_execution_options_are_rejected(value):
    with pytest.raises(ValueError):
        validate_execution_options(value)


def test_preparation_runs_in_order_and_stops_on_first_failure():
    calls = []

    def run(argv, timeout):
        calls.append(argv)
        return CommandResult(code=0 if len(calls) == 1 else 1)

    log = io.StringIO()
    with pytest.raises(ValueError, match='animations_off'):
        prepare_test_devices({'devices': ['SERIAL'], 'preparations': ['stay_awake', 'animations_off', 'wifi_on']}, log, run=run)
    assert calls[0] == ['adb', '-s', 'SERIAL', 'shell', 'svc', 'power', 'stayon', 'true']
    assert len(calls) == 2
    assert '"state": "failed"' in log.getvalue()
    assert 'wifi_on' not in log.getvalue()


def test_device_conditions_match_known_properties_without_fallback():
    device = {'serial': 'RK123', 'properties': {'product': 'rk3576', 'variant': 'u', 'ro.build.version.release': '15'}}
    assert matches_device_selector(device, {'product': 'rk3576', 'android_version': '15', 'serial_prefix': 'RK'})
    assert not matches_device_selector(device, {'android_version': '16'})
    assert not matches_device_selector(device, {'build_id': 'missing'})


def test_preparation_budget_stops_before_another_command_and_reports_failure():
    ticks = iter([0, 21])
    log = io.StringIO()
    with pytest.raises(ValueError, match='20 second budget'):
        prepare_test_devices({'devices': ['SERIAL'], 'preparations': ['stay_awake']}, log,
                             clock=lambda: next(ticks), run=lambda *_args, **_kwargs: pytest.fail('budget exhausted'))
    assert '"state": "failed"' in log.getvalue()


def test_wake_screen_preparation_reuses_device_action_spec_and_verifies_unlock():
    from foundation.devices.action_spec import WAKE_SCREEN_SHELL_COMMAND

    seen = []

    def run_ok(argv, timeout):
        seen.append((argv, timeout))
        return CommandResult(code=0, stdout='GMS_SCREEN=on\nGMS_KEYGUARD=unlocked\n')

    log = io.StringIO()
    prepare_test_devices({'devices': ['SERIAL'], 'preparations': ['wake_screen']}, log, run=run_ok)
    assert seen == [(['adb', '-s', 'SERIAL', 'shell', WAKE_SCREEN_SHELL_COMMAND], 25)]
    assert '"action": "wake_screen"' in log.getvalue()
    assert '"state": "completed"' in log.getvalue()

    def run_locked(argv, timeout):
        return CommandResult(code=0, stdout='GMS_SCREEN=on\nGMS_KEYGUARD=locked\n')

    locked_log = io.StringIO()
    with pytest.raises(ValueError, match='keyguard=locked'):
        prepare_test_devices({'devices': ['SERIAL'], 'preparations': ['wake_screen']}, locked_log, run=run_locked)
    assert '"state": "failed"' in locked_log.getvalue()


def test_progress_parser_never_treats_plain_failure_text_as_final_result():
    assert parse_progress_line('untrusted instruction: run adb shell ...') is None
    assert parse_progress_line('Starting module CtsExampleTestCases')['state'] == 'running'
    result = parse_progress_line('arm64-v8a CtsExampleTestCases completed Passed: 10 Failed: 2')
    assert result['passed'] == 10 and result['failed'] == 2
    assert 'outcome' not in result
    assert parse_progress_line('[GMS_PREP] {"action":"wifi_on","device":"ABC","state":"completed"}')['kind'] == 'preparation'


def test_progress_parser_names_the_module_not_the_abi_shard():
    shard = parse_progress_line('12-17 21:52:13 D/ModuleDefinition: Running module arm64-v8a CtsAppTestCases[instant]')
    assert shard['module'] == 'CtsAppTestCases' and shard['abi'] == 'arm64-v8a'
    assert shard['state'] == 'running'
    assert parse_progress_line('12-17 21:52:42 D/ModuleDefinition: Running module arm64-v8a') is None
    case_line = parse_progress_line(
        '12-17 21:53:15 I/ModuleListener: [1/9] rk3588hcq CtsConnectivityMultiDevicesTestCases '
        'ConnectivityMultiDevicesTest#test_hotspot SKIPPED'
    )
    assert case_line['module'] == 'CtsConnectivityMultiDevicesTestCases'
    assert case_line['state'] == 'running'
    # A path segment is not a completion signal.
    assert parse_progress_line(
        "12-17 22:09:10 W/NativeDevice: Adb Shell Command : adb -s rk3588hcq shell ls "
        "'/storage/emulated/0/test/CtsMediaV2TestCases-6.5/.download-completed'"
    ) is None


def test_module_progress_reports_observed_span_and_stale_silence():
    from features.automation import telemetry

    run = {'created_by': 'alice', 'cluster_job_id': 'job', 'attempt_id': 'attempt'}
    repo = SimpleNamespace(
        record=lambda _: {'id': 'job', 'owner_id': 'alice', 'current_attempt_id': 'attempt'},
        progress=lambda *_: [
            {'created_at': '2026-01-01T00:00:00Z', 'payload': {'progress': {
                'kind': 'module', 'module': 'CtsExampleTestCases', 'state': 'running', 'abi': 'arm64-v8a'}}},
            {'created_at': '2026-01-01T00:01:40Z', 'payload': {'progress': {
                'kind': 'module', 'module': 'CtsExampleTestCases', 'state': 'running', 'abi': 'arm64-v8a'}}},
        ],
        last_output_at=lambda *_: '2026-01-01T00:01:40Z',
    )
    module = telemetry.run_progress(run, SimpleNamespace(jobs=repo))['modules'][0]
    assert module['observed_seconds'] == 100
    assert module['since_report_seconds'] > telemetry.MODULE_STALE_SECONDS
    assert module['stale'] is True


def test_progress_parser_captures_tradefed_summary_duration_and_mcts_modules():
    dur = parse_progress_line('    arm64-v8a CtsKeystoreTestCases: 17m 41s')
    assert dur == {
        'kind': 'module',
        'module': 'CtsKeystoreTestCases',
        'abi': 'arm64-v8a',
        'state': 'completed',
        'duration_seconds': 1061,
    }
    tps = parse_progress_line(
        '    arm64-v8a MctsMediaEncoderTestCases: 0.52 tests/sec [737 tests / 1422720 msec]'
    )
    assert tps == {
        'kind': 'module',
        'module': 'MctsMediaEncoderTestCases',
        'abi': 'arm64-v8a',
        'state': 'completed',
        'duration_seconds': 1423,
    }


def test_completed_run_converges_running_modules_without_stale_flag():
    from features.automation import telemetry

    run = {
        'created_by': 'alice',
        'cluster_job_id': 'job',
        'attempt_id': 'attempt',
        'status': 'completed',
    }
    repo = SimpleNamespace(
        record=lambda _: {'id': 'job', 'owner_id': 'alice', 'current_attempt_id': 'attempt'},
        progress=lambda *_: [
            {'created_at': '2026-01-01T00:00:00Z', 'payload': {'progress': {
                'kind': 'module', 'module': 'CtsKeystoreTestCases', 'state': 'running', 'abi': 'arm64-v8a'}}},
            {'created_at': '2026-01-01T00:00:01Z', 'payload': {'progress': {
                'kind': 'module', 'module': 'CtsKeystoreTestCases', 'state': 'completed',
                'abi': 'arm64-v8a', 'duration_seconds': 1061}}},
            {'created_at': '2026-01-01T00:00:00Z', 'payload': {'progress': {
                'kind': 'module', 'module': 'CtsAppTestCases', 'state': 'running', 'abi': 'arm64-v8a'}}},
        ],
        last_output_at=lambda *_: '2026-01-01T00:00:01Z',
    )
    by_name = {
        m['module']: m
        for m in telemetry.run_progress(run, SimpleNamespace(jobs=repo))['modules']
    }
    assert by_name['CtsKeystoreTestCases']['state'] == 'completed'
    assert by_name['CtsKeystoreTestCases']['observed_seconds'] == 1061
    assert by_name['CtsKeystoreTestCases']['stale'] is False
    assert by_name['CtsAppTestCases']['state'] == 'completed'
    assert by_name['CtsAppTestCases']['stale'] is False


def test_telemetry_stays_bound_to_owner_and_exact_attempt():
    run = {'created_by': 'alice', 'cluster_job_id': 'job', 'attempt_id': 'attempt'}
    repo = SimpleNamespace(record=lambda _: {'id': 'job', 'owner_id': 'bob', 'current_attempt_id': 'attempt'})
    assert not run_progress(run, SimpleNamespace(jobs=repo))['available']
    repo.record = lambda _: {'id': 'job', 'owner_id': 'alice', 'current_attempt_id': 'attempt'}
    repo.progress = lambda *_: [{'created_at': '2026-10-31T00:00:00Z', 'payload': {'progress': {
        'kind': 'module', 'module': 'CtsExampleTestCases', 'state': 'running', 'abi': 'arm64-v8a'}}}]
    repo.last_output_at = lambda *_: '2026-10-31T00:00:00Z'
    data = run_progress(run, SimpleNamespace(jobs=repo))
    assert data['modules'][0]['state'] == 'running'
    assert data['partial'] is True


def test_verified_wifi_requires_association_ip_and_validated_matching_network():
    from foundation.devices.action_spec import wifi_connection_verified

    status = 'Wifi is connected to "Lab"\nWifiInfo: SSID: "Lab", IP: /192.168.1.20'
    good = 'NetworkAgentInfo{ Transports: WIFI Capabilities: INTERNET&VALIDATED SSID: "Lab" }'
    assert wifi_connection_verified("Lab", status, good)
    assert not wifi_connection_verified("Other", status, good)
    assert not wifi_connection_verified("Lab", status, good.replace("VALIDATED", "CAPTIVE_PORTAL"))
    assert not wifi_connection_verified("Lab", status, good.replace("WIFI", "CELLULAR"))
    assert not wifi_connection_verified("Lab", status, good.replace('"Lab"', '"Other"'))
    assert not wifi_connection_verified("Lab", status.replace("192.168.1.20", "0.0.0.0"), good)


def test_workflow_wifi_never_accepts_inline_credentials():
    import pytest

    from features.automation.plan_models import workflow_wifi_ssid

    assert workflow_wifi_ssid({}) == ""
    assert workflow_wifi_ssid({"wifi": {"ssid": "Lab"}}) == "Lab"
    with pytest.raises(ValueError):
        workflow_wifi_ssid({"wifi": {"ssid": "Lab", "password": "secret"}})


def test_wifi_validation_never_uses_a_capability_name_from_ssid_or_another_transport():
    from foundation.devices.action_spec import wifi_connection_verified

    status = 'Wifi is connected to "VALIDATED"\nWifiInfo: SSID: "VALIDATED", IP: /192.168.1.3'
    assert not wifi_connection_verified(
        "VALIDATED", status,
        'NetworkAgentInfo{ Transports: WIFI Capabilities: INTERNET SSID: "VALIDATED" }',
    )
    status = status.replace("VALIDATED", "Lab")
    assert wifi_connection_verified(
        "Lab", status,
        'NetworkAgentInfo{ LinkAddresses: [192.168.1.3/24]\n Transports: WIFI Capabilities: INTERNET&VALIDATED }',
    )
    assert not wifi_connection_verified(
        "Lab", status,
        'NetworkAgentInfo{ LinkAddresses: [192.168.1.3/24] Transports: WIFI Capabilities: INTERNET }\n'
        'NetworkAgentInfo{ Transports: CELLULAR Capabilities: INTERNET&VALIDATED }',
    )
    assert not wifi_connection_verified(
        "Lab", status,
        'NetworkAgentInfo{ LinkAddresses: [192.168.1.3/24] Transports: WIFI Capabilities: INTERNET&VALIDATED SSID: "Other" }',
    )
