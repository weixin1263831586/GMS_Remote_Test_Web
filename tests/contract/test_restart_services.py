"""Execute restart control flow with isolated files and mocked OS operations."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]


def run_restart(
    tmp_path, layout, service_case, *, legacy_unit=False, clean_cache=False,
    fresh_certificate=False, server_hostname=None, outdated_services=False,
    proxy_installed=False,
):
    project = tmp_path / "project"
    project.mkdir()
    # Exercise the actual environment/path loaders, without importing deployment
    # config, connecting to hosts, or touching the running service's files.
    for relative in (
        "bootstrap/env_loader.py", "foundation/config/paths.py",
        "foundation/config/runtime_settings.py", "foundation/config/private.py", "foundation/config/runtime_env.py",
        "scripts/deployment/update_systemd_tls.py", "scripts/deployment/python_runtime.sh",
    ):
        target = project / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / relative, target)
    for package in ("foundation", "bootstrap"):
        (project / package / "__init__.py").touch()
    if proxy_installed:
        (project / "proxy-config").touch()
        (project / "scripts/deployment/install_vpn_proxy_control.sh").write_text(
            'printf "install-proxy %s %s\\n" "$1" "$2" >> "$RESTART_CALLS"\n'
            '[[ "$RESTART_CASE" != proxy_install_fails ]]\n',
            encoding="utf-8",
        )
    for relative in ("features/__pycache__/fixture.pyc", "features/loose.pyo",
                     "data/pycache/keep.pyc", ".venv/lib/keep.pyc", "tools/vendor/keep.pyc"):
        target = project / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"cache fixture")
    vnc_module = project / "features/system/host/vnc.py"
    vnc_module.parent.mkdir(parents=True)
    (project / "features/__init__.py").touch()
    (project / "features/system/__init__.py").touch()
    vnc_module.write_text(
        """
class _VNCManager:
    def _start_local_vnc(self, *, force_restart):
        assert force_restart is False
        return {"success": True, "message": "VNC fixture ready"}


vnc_manager = _VNCManager()
""".lstrip(),
        encoding="utf-8",
    )
    certificate_dir = project / "configs/secrets/certs"
    certificate_dir.mkdir(parents=True)
    if not fresh_certificate:
        for name in ("gms-local.crt", "gms-local.key"):
            (certificate_dir / name).write_text("fixture certificate", encoding="utf-8")
    if layout != "process_only":
        relative = "configs/local/environment.json"
        environment_file = project / relative
        environment_file.parent.mkdir(parents=True, exist_ok=True)
        environment_file.write_text(
            "{invalid" if service_case == "invalid_environment" else json.dumps({"RESTART_FIXTURE": "loaded"}),
            encoding="utf-8",
        )
    if layout == "structured":
        (project / "configs/secrets/environment.json").write_text(
            json.dumps({"RESTART_SECRET_FIXTURE": "private-fixture"}), encoding="utf-8",
        )

    harness = r'''
# 忠实模拟 systemctl_admin 的 sudo 探测语义：`sudo -n true` 是凭据探测
# （不执行 systemctl），`sudo -n CMD` 去掉 -n 后执行目标命令。不能简化
# 成 `"$@"` 直通：那会把 `-n true` 当成命令 `-n`（127），迫使脚本走
# --no-ask-password 兜底，破坏契约断言的调用序列。
sudo() {
    case "$1" in
        --)
            shift
            [[ "$RESTART_CASE" == unit_update_fails ]] && return 1
            "$@"
            ;;
        -n) shift; if [[ "$1" == "true" ]]; then return 0; fi; "$@" ;;
        -v) return 0 ;;
        *) "$@" ;;
    esac
}
systemctl() {
    printf '%s\n' "$*" >> "$RESTART_CALLS"
    case "$*" in
        'daemon-reload') [[ "$RESTART_CASE" != unit_reload_fails ]] ;;
        '--user daemon-reload') [[ "$RESTART_CASE" != user_reload_fails ]] ;;
        'show gms-web-app.service --property=NeedDaemonReload --value')
            [[ "$RESTART_CASE" == reload_pending ]] && echo yes || echo no
            ;;
        'show gms-web-app.service --property=ExecStart --value')
            printf '{ path=%s ; argv[]=%s -m bootstrap.server ; }\n' "$RESTART_SERVICE_PYTHON" "$RESTART_SERVICE_PYTHON"
            ;;
        'show gms-web-app.service --property=User --value') id -un ;;
        'show gms-web-app.service --property=WorkingDirectory --value') printf '%s\n' "$GMS_WEB_APP_DIR" ;;
        'show gms-web-app.service --property=ActiveState,SubState,Result,NRestarts')
            if [[ "$RESTART_CASE" == web_crash ]]; then
                printf 'Result=exit-code\nActiveState=activating\nSubState=auto-restart\n'
            else
                printf 'Result=success\nActiveState=active\nSubState=running\n'
            fi
            if [[ "$RESTART_CASE" == web_restart_loop ]]; then
                printf 'NRestarts=%s\n' "$(grep -c '^health-probe$' "$RESTART_CALLS")"
            fi
            ;;
        'show gms-redmine-daily-brief-worker.service --property=LoadState --value')
            [[ "$RESTART_CASE" == missing ]] && echo not-found || echo loaded
            ;;
        *'stop gms-redmine-daily-brief-worker.service')
            [[ "$RESTART_CASE" != brief_stop_fails ]] ;;
        *'restart gms-redmine-daily-brief-worker.service')
            [[ "$RESTART_CASE" != brief_restart_fails ]] ;;
        *'is-active --quiet gms-redmine-daily-brief-worker.service')
            [[ "$RESTART_CASE" != brief_inactive ]] ;;
        '--user restart gms-worker-agent')
            [[ "$RESTART_CASE" != device_restart_fails ]] ;;
        *'restart gms-web-app.service')
            [[ "$RESTART_CASE" != web_restart_fails ]] ;;
    esac
}
lsof() { return 1; }
fuser() { echo 'unexpected process termination' >&2; return 1; }
sleep() { printf 'sleep %s\n' "$*" >> "$RESTART_CALLS"; SECONDS=$((SECONDS + 1)); }
curl() {
    if [[ "${*: -1}" == */api/system/health/ready ]]; then
        printf 'readiness-probe\n' >> "$RESTART_CALLS"
        [[ "$RESTART_CASE" != readiness_fails ]]
        return
    fi
    printf 'health-probe\n' >> "$RESTART_CALLS"
    case "$RESTART_CASE" in
        health_fails|web_crash|web_restart_loop) return 1 ;;
    esac
    if [[ "$RESTART_CASE" == health_retry && "${HEALTH_PROBES:-0}" == 0 ]]; then
        HEALTH_PROBES=1
        return 1
    fi
    return 0
}
timeout() { return 0; }
nohup() { return 0; }
script=$1
layout=$2
shift 2
source <(sed -e 's|^SYSTEMD_UNIT_DIR=.*|SYSTEMD_UNIT_DIR="${GMS_WEB_APP_DIR}/systemd"|' \
    -e 's|^VPN_PROXY_CONFIG=.*|VPN_PROXY_CONFIG="${GMS_WEB_APP_DIR}/proxy-config"|' \
    -e 's|^VPN_PROXY_RUNTIME_DIR=.*|VPN_PROXY_RUNTIME_DIR="${GMS_WEB_APP_DIR}/run"|' "$script") "$@"
[[ "${RESTART_FIXTURE}" == loaded ]]
if [[ "$layout" == structured ]]; then
    [[ "${RESTART_SECRET_FIXTURE}" == private-fixture ]]
fi
'''
    environment = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "GMS_WEB_APP_DIR": str(project),
        "GMS_PYTHON_BIN": sys.executable,
        "PYTHONPATH": str(project),
        "RESTART_CASE": service_case,
        "RESTART_CALLS": str(tmp_path / "service-calls"),
    }
    if service_case == "dependency_missing":
        venv = project / "service environment" / ".venv"
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
        service_python = venv / "bin" / "python"
    elif service_case == "venv_missing":
        service_python = project / "missing environment" / ".venv" / "bin" / "python"
    elif service_case == "incorrect_interpreter":
        service_python = Path("/usr/bin/true")
    elif service_case in ("pdf_runtime_missing", "pdf_runtime_ready"):
        # Exit 3 mirrors the Python < 3.11 gate in foundation.documents.parser.py.
        service_python = project / "service environment" / "bin" / "python3"
        service_python.parent.mkdir(parents=True)
        service_python.write_text(
            '#!/bin/bash\n'
            'if [[ "$1" == -c ]]; then\n'
            '    [[ "$RESTART_CASE" == pdf_runtime_ready ]] || exit 3\n'
            '    exit 0\n'
            'fi\n'
            '[[ "$1" == - ]] || exit 1\n'
            'printf "gms-controller-python-ok\\n"\n',
            encoding="utf-8",
        )
        service_python.chmod(0o755)
    else:
        service_python = project / "service environment" / "bin" / "python3"
        service_python.parent.mkdir(parents=True)
        service_python.write_text(
            '#!/bin/bash\n[[ "$1" == - ]] || exit 1\n'
            'printf "python-probe\\n" >> "$RESTART_CALLS"\n'
            'printf "gms-controller-python-ok\\n"\n',
            encoding="utf-8",
        )
        service_python.chmod(0o755)
    environment["RESTART_SERVICE_PYTHON"] = str(service_python)
    if service_case == "pdf_runtime_isolated":
        decoder = project / ".venv-pdf/bin/python"
        decoder.parent.mkdir(parents=True)
        decoder.write_text('#!/bin/bash\n[[ "$1" == -c ]] && exit 0\nexit 1\n', encoding="utf-8")
        decoder.chmod(0o755)
    if service_case == "incorrect_management_interpreter":
        environment["GMS_PYTHON_BIN"] = "/usr/bin/true"
    system_units = project / "systemd"
    system_units.mkdir()
    unit = system_units / "gms-web-app.service"
    if legacy_unit:
        unit.write_text(
            f"[Service]\nWorkingDirectory={project}\n"
            f"ExecStart=/usr/bin/python3 -m uvicorn app:app --port 5001 "
            f"--ssl-keyfile {project}/configs/certs/gms-local.key "
            f"--ssl-certfile {project}/configs/certs/gms-local.crt\n"
            "Restart=always\n",
            encoding="utf-8",
        )
    else:
        unit.touch()
    user_unit = Path(environment["HOME"]) / ".config/systemd/user/gms-worker-agent.service"
    user_unit.parent.mkdir(parents=True)
    user_unit.touch()
    if outdated_services:
        commands = {
            system_units / "gms-web-app-local-worker.service": '"/custom venv/python" -u -m old.worker --flag',
            system_units / "gms-redmine-daily-brief.service":
                "/custom/python -m features.redmine.daily_brief_cli run-nightly",
            system_units / "gms-redmine-daily-brief-delta.service":
                "/custom/python -m features.redmine.daily_brief_cli run-delta",
            system_units / "gms-web-app-local-software.service":
                f'"{project}/scripts/configure_local_worker_software.sh" "{project}" /custom/home',
            system_units / "gms-web-app-backup.service": f"{project}/scripts/run_production_backup.sh",
            user_unit: "/usr/bin/python3 -m old.worker",
        }
        for path, command in commands.items():
            path.write_text(f"[Service]\nExecStart={command}\nEnvironment=KEEP=value\n", encoding="utf-8")
    if service_case == "worker_runtime_missing":
        (project / "separate-worker").mkdir()
        user_unit.write_text(
            f"[Service]\nWorkingDirectory={project}/separate-worker\n"
            "ExecStart=/usr/bin/python3 -m old.worker\n",
            encoding="utf-8",
        )
    environment.pop("GMS_SKIP_RUNTIME_ENV", None)
    environment.pop("ENV_FILE", None)
    environment.pop("GMS_PDF_PYTHON", None)
    environment.pop("RESTART_FIXTURE", None)
    environment.pop("RESTART_SECRET_FIXTURE", None)
    if layout == "process_only":
        environment["RESTART_FIXTURE"] = "loaded"
    if server_hostname:
        environment["GMS_SERVER_HOSTNAME"] = server_hostname
    result = subprocess.run(
        ["bash", "-c", harness, "restart-test", str(ROOT / "restart_services.sh"), layout,
         *(["--clean-cache"] if clean_cache else [])],
        env=environment, cwd=project, capture_output=True, text=True, timeout=15,
    )
    calls_path = Path(environment["RESTART_CALLS"])
    calls = calls_path.read_text().splitlines() if calls_path.exists() else []
    return result, calls, project


@pytest.mark.parametrize("service_case", ["success", "proxy_install_fails"])
def test_restart_provisions_existing_vpn_proxy_control_before_service_stop(tmp_path, service_case):
    result, calls, _project = run_restart(tmp_path, "structured", service_case, proxy_installed=True)
    install_call = next(i for i, call in enumerate(calls) if call.startswith("install-proxy "))
    assert calls[install_call].endswith(" gms-web-app")
    if service_case == "proxy_install_fails":
        assert result.returncode != 0
        assert "尚未停止任何服务" in result.stderr
        assert not any(call.startswith("stop ") for call in calls)
    else:
        assert result.returncode == 0
        assert install_call < calls.index("stop gms-web-app.service")


@pytest.mark.parametrize("layout", ["structured", "process_only"])
@pytest.mark.parametrize("service_case", ["success", "missing", "brief_stop_fails", "brief_restart_fails", "brief_inactive", "device_restart_fails", "web_restart_fails"])
def test_restart_reports_actual_worker_outcome(tmp_path, layout, service_case):
    result, calls, _project = run_restart(tmp_path, layout, service_case)
    if service_case not in ("success", "missing"):
        assert result.returncode != 0
        assert "服务管理完成" not in result.stdout
        if service_case.startswith("brief_"):
            assert "✓ 晨报 Worker 已重启" not in result.stdout
        if service_case == "device_restart_fails":
            assert "✓ Worker Agent 已重启" not in result.stdout
        return
    assert result.returncode == 0, result.stderr
    assert "[3/6]" in result.stdout
    assert "[5/6] 确认本机 VNC" in result.stdout
    assert "VNC fixture ready" in result.stdout
    assert "服务管理完成" in result.stdout
    assert "unbound variable" not in result.stderr
    assert "private-fixture" not in result.stdout + result.stderr
    if service_case == "success":
        assert calls.index("python-probe") < calls.index("stop gms-redmine-daily-brief-worker.service")
        assert calls.index('stop gms-redmine-daily-brief-worker.service') < calls.index('stop gms-web-app.service')
        assert calls.index('restart gms-web-app.service') < calls.index('restart gms-redmine-daily-brief-worker.service')
        assert 'is-active --quiet gms-redmine-daily-brief-worker.service' in calls
        assert "✓ 晨报 Worker 已重启" in result.stdout
    else:
        assert "晨报 Worker 未安装" in result.stdout
        assert not any('restart gms-redmine-daily-brief-worker.service' in call for call in calls)
    assert '--user is-active --quiet gms-worker-agent' in calls


def test_restart_updates_installed_tls_paths_before_stopping_services(tmp_path):
    result, calls, project = run_restart(tmp_path, "structured", "success", legacy_unit=True)
    assert result.returncode == 0, result.stderr
    unit = project / "systemd/gms-web-app.service"
    updated = unit.read_text()
    assert f"--ssl-keyfile {project}/configs/secrets/certs/gms-local.key" in updated
    assert f"--ssl-certfile {project}/configs/secrets/certs/gms-local.crt" in updated
    assert "--port 5001" in updated
    assert "Restart=always" in updated
    assert "KillMode=process" in updated
    assert "-m bootstrap.server app:app" in updated
    backups = list(unit.parent.glob("gms-web-app.service.pre-canonical-tls-*"))
    assert len(backups) == 1
    assert f"{project}/configs/certs/gms-local.key" in backups[0].read_text()
    assert calls.index("daemon-reload") < calls.index("stop gms-redmine-daily-brief-worker.service")
    assert not (project / "configs/certs").is_symlink()
    assert not (project / "configs/config.json").is_symlink()


def test_installer_and_updater_enforce_controller_kill_mode_process(tmp_path):
    installer = (ROOT / "install.sh").read_text(encoding="utf-8")
    assert "KillMode=process" in installer.split("install_systemd_service()", 1)[1].split("install_local_worker_service()", 1)[0]

    unit = tmp_path / "gms-web-app.service"
    original = (
        "[Service]\n"
        "ExecStart=/usr/bin/python3 -m bootstrap.server app:app --port 5001\n"
        "Restart=always\n"
    )
    unit.write_text(original, encoding="utf-8")
    command = [
        sys.executable, str(ROOT / "scripts/deployment/update_systemd_tls.py"),
        "--project-root", str(tmp_path), "--unit", str(unit),
        "--entrypoint", "controller", "--ensure-kill-mode-process",
    ]
    assert subprocess.run(command, capture_output=True, timeout=10).returncode == 3
    assert subprocess.run([*command, "--apply"], capture_output=True, timeout=10).returncode == 0
    assert "Restart=always\nKillMode=process\n" in unit.read_text(encoding="utf-8")
    # Idempotent on repeated check.
    assert subprocess.run(command, capture_output=True, timeout=10).returncode == 0


@pytest.mark.parametrize("service_case", ["unit_update_fails", "unit_reload_fails"])
def test_tls_update_failure_keeps_services_running(tmp_path, service_case):
    result, calls, _project = run_restart(tmp_path, "structured", service_case, legacy_unit=True)
    assert result.returncode != 0
    assert not any(call.startswith(("stop ", "restart ")) for call in calls)
    assert "服务管理完成" not in result.stdout


@pytest.mark.parametrize(("service_case", "diagnostics"), [
    ("dependency_missing", ("uvicorn: No module named", "fastapi: No module named", "-m pip install -r")),
    ("venv_missing", ("Python 解释器不存在", "python3 -m venv", "-m pip install -r")),
    ("incorrect_interpreter", ("不是受支持的 Python", "ExecStart")),
])
def test_invalid_systemd_python_keeps_services_running(tmp_path, service_case, diagnostics):
    result, calls, _project = run_restart(tmp_path, "structured", service_case)
    assert result.returncode != 0
    assert "Web Python 启动检查失败" in result.stderr
    for diagnostic in diagnostics:
        assert diagnostic in result.stderr
    assert not any(call.startswith(("stop ", "restart ")) for call in calls)


def test_invalid_explicit_management_python_does_not_fall_back(tmp_path):
    result, calls, _project = run_restart(tmp_path, "structured", "incorrect_management_interpreter")
    assert result.returncode != 0
    assert "管理脚本需要 Python 3.10+" in result.stderr
    assert not calls


def test_restart_updates_managed_entrypoints_before_stopping_services(tmp_path):
    result, calls, project = run_restart(tmp_path, "structured", "success", outdated_services=True)
    assert result.returncode == 0, result.stderr
    system_units = project / "systemd"
    expected = {
        system_units / "gms-web-app-local-worker.service": '"/custom venv/python" -u -m worker.app --flag',
        system_units / "gms-redmine-daily-brief.service": "/custom/python -m features.redmine.daily_brief.cli run-nightly",
        system_units / "gms-redmine-daily-brief-delta.service": "/custom/python -m features.redmine.daily_brief.cli run-delta",
        system_units / "gms-web-app-local-software.service":
            f'"{project}/scripts/deployment/worker/configure_worker_software.sh" "{project}" /custom/home',
        system_units / "gms-web-app-backup.service": f"{project}/scripts/backup/run_production_backup.sh",
        tmp_path / "home/.config/systemd/user/gms-worker-agent.service": "/usr/bin/python3 -m worker.app",
    }
    for path, command in expected.items():
        assert path.read_text() == f"[Service]\nExecStart={command}\nEnvironment=KEEP=value\n"
        assert len(list(path.parent.glob(f"{path.name}.pre-canonical-entrypoint-*"))) == 1
    assert calls.count("daemon-reload") == calls.count("--user daemon-reload") == 1
    assert calls.index("daemon-reload") < calls.index("stop gms-web-app.service")
    assert calls.index("--user daemon-reload") < calls.index("stop gms-web-app.service")
    assert calls.index("health-probe") < calls.index("restart gms-web-app-local-worker.service")
    assert calls.index("restart gms-web-app-local-worker.service") < calls.index("readiness-probe")
    assert calls.count("is-active --quiet gms-web-app-local-worker.service") == 2


def test_user_daemon_reload_failure_keeps_services_running(tmp_path):
    result, calls, _ = run_restart(tmp_path, "structured", "user_reload_fails", outdated_services=True)
    assert result.returncode != 0
    assert "--user daemon-reload" in calls
    assert not any(call.startswith(("stop ", "restart ", "--user restart ")) for call in calls)


def test_restart_keeps_services_running_if_managed_worker_runtime_is_missing(tmp_path):
    result, calls, _ = run_restart(tmp_path, "structured", "worker_runtime_missing")
    assert result.returncode != 0
    assert "工作目录缺少 worker.app" in result.stderr
    assert not any(call.startswith(("stop ", "restart ", "--user restart ")) for call in calls)


def test_restart_reloads_units_after_an_interrupted_update(tmp_path):
    result, calls, _ = run_restart(tmp_path, "structured", "reload_pending")
    assert result.returncode == 0, result.stderr
    assert calls.index("daemon-reload") < calls.index("stop gms-web-app.service")


def test_systemd_path_update_is_dry_run_and_repeatable(tmp_path):
    project = tmp_path / "project with spaces"
    unit = tmp_path / "web.service"
    original = (
        "[Service]\n"
        f'ExecStart=/usr/bin/python3 --ssl-keyfile "{project}/configs/certs/gms-local.key" '
        f'--ssl-certfile "{project}/configs/certs/gms-local.crt"\n'
        "Environment=KEEP_THIS=unchanged\n"
    )
    unit.write_text(original, encoding="utf-8")
    unit.chmod(0o640)
    command = [
        sys.executable, str(ROOT / "scripts/deployment/update_systemd_tls.py"),
        "--project-root", str(project), "--unit", str(unit),
    ]
    dry_run = subprocess.run(command, capture_output=True, text=True, timeout=10)
    assert dry_run.returncode == 3
    assert unit.read_text() == original
    assert list(tmp_path.glob("web.service.pre-canonical-tls-*")) == []
    applied = subprocess.run([*command, "--apply"], capture_output=True, text=True, timeout=10)
    assert applied.returncode == 0, applied.stderr
    assert unit.read_text() == original.replace("/configs/certs/", "/configs/secrets/certs/")
    assert unit.stat().st_mode & 0o777 == 0o640
    repeated = subprocess.run([*command, "--apply"], capture_output=True, text=True, timeout=10)
    assert repeated.returncode == 0, repeated.stderr
    backups = list(tmp_path.glob("web.service.pre-canonical-tls-*"))
    assert len(backups) == 1
    assert backups[0].read_text() == original


@pytest.mark.parametrize("clean_cache", [False, True])
def test_restart_retains_caches_unless_explicitly_requested(tmp_path, clean_cache):
    result, calls, project = run_restart(tmp_path, "structured", "success", clean_cache=clean_cache)
    assert result.returncode == 0, result.stderr
    assert (project / "features/__pycache__/fixture.pyc").exists() is not clean_cache
    assert (project / "features/loose.pyo").exists() is not clean_cache
    for relative in ("data/pycache/keep.pyc", ".venv/lib/keep.pyc", "tools/vendor/keep.pyc"):
        assert (project / relative).read_bytes() == b"cache fixture"
    assert "sleep 3" not in calls
    assert "sleep 1" not in calls  # Healthy service is probed immediately.
    assert "总耗时:" in result.stdout
    assert "daemon-reload" not in calls  # Current unit needs no reload.


def test_restart_health_retry_sleeps_only_after_failure(tmp_path):
    result, calls, _project = run_restart(tmp_path, "structured", "health_retry")
    assert result.returncode == 0, result.stderr
    start = calls.index("health-probe")
    assert calls[start:start + 4] == [
        "health-probe", "show gms-web-app.service --property=ActiveState,SubState,Result,NRestarts", "sleep 1", "health-probe",
    ]


def test_restart_exits_health_loop_after_web_process_crashes(tmp_path):
    result, calls, _project = run_restart(tmp_path, "structured", "web_crash")
    assert result.returncode != 0
    assert "Web 启动进程已退出（activating/auto-restart，exit-code）" in result.stderr
    assert "journalctl -u gms-web-app.service" in result.stderr
    assert calls.count("health-probe") == 1
    assert "sleep 1" not in calls


def test_restart_exits_when_systemd_restarts_between_health_probes(tmp_path):
    result, calls, _project = run_restart(tmp_path, "structured", "web_restart_loop")
    assert result.returncode != 0
    assert "Web 启动期间发生自动重启" in result.stderr
    assert calls.count("health-probe") == 2
    assert calls.count("sleep 1") == 1


def test_restart_health_timeout_does_not_report_success(tmp_path):
    result, calls, _project = run_restart(tmp_path, "structured", "health_fails")
    assert result.returncode != 0
    assert "健康检查失败" in result.stdout
    assert "服务管理完成" not in result.stdout
    assert 1 < calls.count("health-probe") <= 60
    assert "restart gms-redmine-daily-brief-worker.service" not in calls


def test_restart_reports_unready_dependencies_when_web_is_live(tmp_path):
    result, calls, _ = run_restart(tmp_path, "structured", "readiness_fails")
    assert result.returncode != 0
    assert "必需依赖尚未就绪" in result.stderr
    assert "服务管理完成" not in result.stdout
    assert calls.count("health-probe") == 1
    assert 1 < calls.count("readiness-probe") <= 60


def test_systemd_protocol_update_preserves_explicit_options(tmp_path):
    unit = tmp_path / "web.service"
    original = ("[Service]\nExecStart=/usr/bin/python3 -m uvicorn app:app --http h11 "
                "--port 5001 --timeout-keep-alive 120\nRestart=always\n")
    unit.write_text(original)
    command = [sys.executable, str(ROOT / "scripts/deployment/update_systemd_tls.py"),
               "--project-root", str(tmp_path), "--unit", str(unit)]
    assert subprocess.run(command, capture_output=True, timeout=10).returncode == 3
    assert unit.read_text() == original
    applied = subprocess.run([*command, "--apply"], capture_output=True, text=True, timeout=10)
    assert applied.returncode == 0, applied.stderr
    assert unit.read_text() == original.replace("-m uvicorn", "-m bootstrap.server")
    assert subprocess.run(command, capture_output=True, timeout=10).returncode == 0


@pytest.mark.parametrize(
    ("hostname", "expected_san"),
    [("ats-worker-244", "DNS:ats-worker-244"),
     ("172.16.14.233", "IP Address:172.16.14.233")],
)
def test_restart_first_boot_certificate_uses_correct_san_type(tmp_path, hostname, expected_san):
    if shutil.which("openssl") is None:
        pytest.skip("openssl is required for certificate integration test")
    result, _calls, project = run_restart(
        tmp_path, "structured", "success",
        fresh_certificate=True, server_hostname=hostname,
    )
    assert result.returncode == 0, result.stderr
    certificate = project / "configs/secrets/certs/gms-local.crt"
    assert certificate.is_file()
    san = subprocess.run(
        ["openssl", "x509", "-in", str(certificate), "-noout", "-ext", "subjectAltName"],
        check=True, capture_output=True, text=True, timeout=10,
    ).stdout
    assert expected_san in san


def test_restart_invalid_environment_keeps_running_services_untouched(tmp_path):
    result, calls, _project = run_restart(tmp_path, "structured", "invalid_environment")
    assert result.returncode != 0
    assert "运行环境配置读取失败" in result.stderr
    assert calls == []
    assert "服务管理完成" not in result.stdout


@pytest.mark.parametrize(
    ("service_case", "warns"),
    [("pdf_runtime_missing", True), ("pdf_runtime_ready", False), ("pdf_runtime_isolated", False)],
)
def test_restart_reports_missing_pdf_runtime_without_blocking(tmp_path, service_case, warns):
    result, calls, _project = run_restart(tmp_path, "structured", service_case)
    assert result.returncode == 0, result.stderr
    assert "unbound variable" not in result.stderr
    assert ("PDF 解析环境未就绪" in result.stdout) is warns
    if warns:
        assert "知识空间 PDF 上传/版本更新将返回 503" in result.stdout
        assert "--install-pdf-runtime" in result.stdout
    assert "服务管理完成" in result.stdout
    assert "restart gms-web-app.service" in calls
