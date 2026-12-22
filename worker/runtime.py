from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from foundation.database import ensure_schema, open_write_sqlite
from foundation.job_env import filter_job_env as _filter_job_env
from foundation.process_sync import hold_sync_lock
from foundation.processes import open_process_group, run_local_command
from foundation.runtime_env import env_get
from foundation.test_execution_options import PREPARATION_TEMPLATES, validate_execution_options

from .config import WorkerConfig


logger = logging.getLogger(__name__)

# job_id/attempt_id 直接拼进 work_dir 路径；半可信 Controller 的 "../"
# 会把 stdout/stderr/exit_code 写到 data_root 之外。
_PATH_SEGMENT_RE = re.compile(r"[A-Za-z0-9._-]{1,128}")


def _validated_job_path_segment(value: Any, field: str) -> str:
    text = str(value or "").strip()
    if (
        not _PATH_SEGMENT_RE.fullmatch(text)
        or text in {".", ".."}
    ):
        raise ValueError(f"invalid {field} in start_test payload: {value!r}")
    return text


class WorkerRuntime:
    def __init__(self, config: WorkerConfig):
        self.config = config
        self.config.data_root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.config.data_root / "worker.sqlite3"
        self._processes: dict[str, subprocess.Popen] = {}
        self._lock = threading.RLock()
        self._initialize_schema()

    _SCHEMA_VERSION = 1

    def _open_connection(self):
        conn = open_write_sqlite(self.db_path)
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                with hold_sync_lock(self.db_path.with_suffix(".schema.lock")):
                    conn.execute("PRAGMA journal_mode=WAL").fetchone()
        except BaseException:
            conn.close()
            raise
        return conn

    def _initialize_schema(self):
        with self._lock, closing(self._open_connection()) as conn:
            ensure_schema(conn, self.db_path, self._migrate_schema)

    @staticmethod
    def _migrate_schema(conn):
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""CREATE TABLE IF NOT EXISTS commands (
            id TEXT PRIMARY KEY, status TEXT NOT NULL, result_json TEXT NOT NULL,
            error TEXT NOT NULL, controller_synced INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS jobs (
            worker_job_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, attempt_id TEXT NOT NULL,
            pid INTEGER, pgid INTEGER, status TEXT NOT NULL, devices_json TEXT NOT NULL,
            work_dir TEXT NOT NULL, exit_code INTEGER, error TEXT NOT NULL,
            command_id TEXT NOT NULL DEFAULT '', trace_id TEXT NOT NULL DEFAULT '',
            operation_id TEXT NOT NULL DEFAULT '')""")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()}
        if "command_id" not in columns:
            conn.execute("ALTER TABLE jobs ADD COLUMN command_id TEXT NOT NULL DEFAULT ''")
        if "trace_id" not in columns:
            conn.execute("ALTER TABLE jobs ADD COLUMN trace_id TEXT NOT NULL DEFAULT ''")
        if "operation_id" not in columns:
            conn.execute("ALTER TABLE jobs ADD COLUMN operation_id TEXT NOT NULL DEFAULT ''")
        command_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(commands)").fetchall()
        }
        if "controller_synced" not in command_columns:
            conn.execute(
                "ALTER TABLE commands ADD COLUMN controller_synced INTEGER NOT NULL DEFAULT 0"
            )
        conn.execute("""CREATE TABLE IF NOT EXISTS device_fences (
            device_id TEXT PRIMARY KEY, generation INTEGER NOT NULL,
            lease_id TEXT NOT NULL, attempt_id TEXT NOT NULL,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS usbip_assignments (
            source_host TEXT NOT NULL, busid TEXT NOT NULL,
            adb_server_socket TEXT NOT NULL DEFAULT '',
            generation INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(source_host,busid))""")
        usbip_columns = {
            row[1] for row in conn.execute(
                "PRAGMA table_info(usbip_assignments)"
            ).fetchall()
        }
        if "generation" not in usbip_columns:
            conn.execute(
                "ALTER TABLE usbip_assignments "
                "ADD COLUMN generation INTEGER NOT NULL DEFAULT 0"
            )
        conn.execute(f"PRAGMA user_version = {WorkerRuntime._SCHEMA_VERSION}")

    def connect(self):
        conn = self._open_connection()
        try:
            ensure_schema(conn, self.db_path, self._migrate_schema)
        except Exception:
            conn.close()
            raise
        return conn

    def remember_usbip_assignments(
        self,
        source_host: str,
        busids: list[str],
        adb_server_socket: str = "",
        generation: int = 0,
    ) -> None:
        values = [
            (
                str(source_host).strip(), str(busid).strip(),
                str(adb_server_socket or ""), max(0, int(generation or 0)),
            )
            for busid in dict.fromkeys(busids or [])
            if str(source_host).strip() and str(busid).strip()
        ]
        if not values:
            return
        with self.connect() as conn:
            conn.executemany(
                """INSERT INTO usbip_assignments(
                       source_host,busid,adb_server_socket,generation
                   ) VALUES(?,?,?,?)
                   ON CONFLICT(source_host,busid) DO UPDATE SET
                       adb_server_socket=excluded.adb_server_socket,
                       generation=excluded.generation,
                       updated_at=CURRENT_TIMESTAMP""",
                values,
            )

    def forget_usbip_assignments(
        self,
        source_host: str,
        busids: list[str],
    ) -> None:
        values = [
            (str(source_host).strip(), str(busid).strip())
            for busid in dict.fromkeys(busids or [])
            if str(source_host).strip() and str(busid).strip()
        ]
        if not values:
            return
        with self.connect() as conn:
            conn.executemany(
                "DELETE FROM usbip_assignments WHERE source_host=? AND busid=?",
                values,
            )

    def usbip_assignments(self) -> list[dict[str, str]]:
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT source_host,busid,adb_server_socket,generation,updated_at
                   FROM usbip_assignments ORDER BY source_host,busid"""
            ).fetchall()
        return [dict(row) for row in rows]

    def previous_command(self, command_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM commands WHERE id=?", (command_id,)).fetchone()
        if not row:
            return None
        return {**dict(row), "result": self._command_result(row["result_json"])}

    def save_command(self, command_id: str, status: str, result=None, error: str = ""):
        with self.connect() as conn:
            conn.execute("""INSERT INTO commands(id,status,result_json,error) VALUES(?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET status=excluded.status,
                result_json=excluded.result_json,error=excluded.error,
                controller_synced=0,updated_at=CURRENT_TIMESTAMP""",
                (command_id, status, json.dumps(result or {}, separators=(",", ":")), error))

    @staticmethod
    def _command_result(serialized):
        try:
            return json.loads(serialized or "{}")
        except json.JSONDecodeError:
            return {}

    def mark_commands_synced(self, states: list[dict[str, Any]]) -> None:
        """A delayed response may acknowledge only the snapshot actually sent."""
        if not states:
            return
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for state in states:
                row = conn.execute(
                    "SELECT result_json FROM commands WHERE id=? AND status=? AND error=? AND controller_synced=0",
                    (state["id"], state["status"], state.get("error", "")),
                ).fetchone()
                if row and self._command_result(row["result_json"]) == (state.get("result") or {}):
                    conn.execute("UPDATE commands SET controller_synced=1 WHERE id=?", (state["id"],))

    def unsynced_commands(self, limit: int = 200) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT id,status,result_json,error FROM commands
                   WHERE controller_synced=0
                   ORDER BY updated_at,id LIMIT ?""",
                (max(1, min(int(limit or 200), 200)),),
            ).fetchall()
        return [
            {"id": row["id"], "status": row["status"], "result": self._command_result(row["result_json"]),
             "error": row["error"]}
            for row in rows
        ]

    def validate_fencing(self, command: dict[str, Any]) -> None:
        payload = command.get("payload") or {}
        tokens = payload.get("lease_tokens") or []
        command_type = str(command.get("command_type") or "")
        # 只读 device action（Device Info 等）不带独占 lease，跳过 fencing。
        if command_type == "device_action" and payload.get("read_only"):
            command_type = ""
        protected_types = {
            "start_test", "device_action", "flash_firmware", "flash_gsi",
            "device_export", "usbip_detach",
        }
        require_fencing = env_get(
            "GMS_WORKER_REQUIRE_DEVICE_FENCING", "true"
        ).strip().lower() in {"1", "true", "yes", "on"}
        requested_devices = {
            value if value.startswith(f"{self.config.worker_id}:")
            else f"{self.config.worker_id}:{value}"
            for item in payload.get("devices") or []
            if (value := str(item or "").strip())
        }
        if require_fencing and command_type in protected_types and requested_devices:
            if not tokens:
                raise ValueError(
                    f"{command_type} requires a valid device fencing token"
                )
            token_devices = {
                str(token.get("device_id") or "") for token in tokens
            }
            if token_devices != requested_devices:
                raise ValueError("device fencing tokens do not match requested devices")
        if not tokens:
            return
        revoked_attempts: set[str] = set()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for token in tokens:
                device_id = str(token.get("device_id") or "")
                lease_id = str(token.get("lease_id") or "")
                attempt_id = str(token.get("attempt_id") or "")
                generation = int(token.get("generation") or 0)
                if not device_id or not lease_id or not attempt_id or generation <= 0:
                    raise ValueError("invalid device fencing token")
                current = conn.execute(
                    "SELECT * FROM device_fences WHERE device_id=?", (device_id,)
                ).fetchone()
                if current and (
                    generation < int(current["generation"])
                    or (
                        generation == int(current["generation"])
                        and (
                            current["lease_id"] != lease_id
                            or current["attempt_id"] != attempt_id
                        )
                    )
                ):
                    raise ValueError(
                        f"stale fencing token for device {device_id}: "
                        f"generation {generation}, current generation "
                        f"{int(current['generation'])}"
                    )
                if current and generation > int(current["generation"]):
                    revoked_attempts.add(str(current["attempt_id"] or ""))
                conn.execute(
                    """INSERT INTO device_fences
                       (device_id,generation,lease_id,attempt_id,updated_at)
                       VALUES(?,?,?,?,CURRENT_TIMESTAMP)
                       ON CONFLICT(device_id) DO UPDATE SET
                           generation=excluded.generation,
                           lease_id=excluded.lease_id,
                           attempt_id=excluded.attempt_id,
                           updated_at=CURRENT_TIMESTAMP""",
                    (device_id, generation, lease_id, attempt_id),
                )
        for attempt_id in revoked_attempts:
            if attempt_id:
                self.revoke_attempt(
                    attempt_id,
                    "superseded by a newer device fencing generation",
                )

    def check_current_fencing(self, command: dict[str, Any]) -> None:
        """Check without renewing or resurrecting an old lease."""
        with self.connect() as conn:
            for token in (command.get("payload") or {}).get("lease_tokens") or []:
                row = conn.execute("SELECT * FROM device_fences WHERE device_id=?",
                                   (token["device_id"],)).fetchone()
                if (row is None or row["generation"] != token["generation"]
                        or row["lease_id"] != token["lease_id"]
                        or row["attempt_id"] != token["attempt_id"]):
                    raise ValueError("device fencing changed during AOA; reconcile required")

    def release_fencing(self, command: dict[str, Any]) -> int:
        """Release only fences owned by the command's exact lease tokens."""
        tokens = (command.get("payload") or {}).get("lease_tokens") or []
        removed = 0
        with self.connect() as conn:
            for token in tokens:
                try:
                    generation = int(token.get("generation") or 0)
                except (TypeError, ValueError):
                    continue
                cursor = conn.execute(
                    """DELETE FROM device_fences
                       WHERE device_id=? AND generation=?
                       AND lease_id=? AND attempt_id=?""",
                    (
                        str(token.get("device_id") or ""),
                        generation,
                        str(token.get("lease_id") or ""),
                        str(token.get("attempt_id") or ""),
                    ),
                )
                removed += cursor.rowcount
        return removed

    def release_attempt_fencing(self, attempt_id: str) -> int:
        if not attempt_id:
            return 0
        with self.connect() as conn:
            cursor = conn.execute(
                "DELETE FROM device_fences WHERE attempt_id=?",
                (attempt_id,),
            )
        return cursor.rowcount

    def prune_inactive_fences(self) -> int:
        """Remove stale fences while preserving every currently running job."""
        with self.connect() as conn:
            cursor = conn.execute(
                """DELETE FROM device_fences
                   WHERE attempt_id NOT IN (
                       SELECT attempt_id FROM jobs WHERE status IN ('running','stopping')
                   )"""
            )
        return cursor.rowcount

    def revoke_attempt(self, attempt_id: str, reason: str) -> list[str]:
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT worker_job_id,pid,pgid FROM jobs
                   WHERE attempt_id=? AND status='running'""",
                (attempt_id,),
            ).fetchall()
        revoked = []
        for row in rows:
            pgid = int(row["pgid"] or 0)
            pid = int(row["pid"] or 0)
            if pgid > 0:
                try:
                    os.killpg(pgid, signal.SIGINT)
                except ProcessLookupError:
                    pass
            # SIGINT 可能被忽略（tradefed 吞信号）；限期后升级 SIGKILL，
            # 否则取消命令会留下永久 running 的僵尸 attempt。
            if pid > 0:
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and self.pid_alive(pid):
                    time.sleep(0.1)
                if pgid > 0 and self.pid_alive(pid):
                    try:
                        os.killpg(pgid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            revoked.append(row["worker_job_id"])
        with self.connect() as conn:
            conn.execute(
                """UPDATE jobs SET status='cancelled',error=?
                   WHERE attempt_id=? AND status='running'""",
                (reason, attempt_id),
            )
        return revoked

    def fail_interrupted_commands(self) -> list[dict[str, Any]]:
        """Fail non-recoverable background commands left running by a restart.

        Managed Tradefed commands are recovered through the jobs table. A
        background thread cannot be resumed safely. Report the failed command
        with an unconfirmed exit so the Controller can retain its device claim.
        """
        error = (
            "Worker Agent restarted while the command was running; "
            "the operation was not resumed and device state must be verified"
        )
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """SELECT * FROM commands WHERE status='running'
                   AND id NOT IN (
                       SELECT command_id FROM jobs
                       WHERE status IN ('running','stopping') AND command_id!=''
                   )"""
            ).fetchall()
            interrupted = []
            for row in rows:
                previous = self._command_result(row["result_json"])
                result = {"success": False, "reconcile_required": True, "remote_confirmation": "unconfirmed"}
                if isinstance(previous, dict) and previous.get("execution_id"):
                    result["execution_id"] = previous["execution_id"]
                interrupted.append({"id": row["id"], "status": "failed", "result": result, "error": error})
            conn.executemany(
                """UPDATE commands SET status='failed',error=?,
                   result_json=?,
                   controller_synced=0,updated_at=CURRENT_TIMESTAMP
                   WHERE id=? AND status='running'""",
                [(error, json.dumps(item["result"]), item["id"]) for item in interrupted],
            )
        return interrupted

    def running_jobs(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM jobs WHERE status IN ('running','stopping')").fetchall()
        result = []
        now = time.time()
        for row in rows:
            work_dir = Path(row["work_dir"])
            log_mtimes = [path.stat().st_mtime for path in
                          (work_dir / "stdout.log", work_dir / "stderr.log") if path.exists()]
            log_age = int(max(0, now - max(log_mtimes))) if log_mtimes else None
            stall_seconds = int(env_get("GMS_TF_STALL_SECONDS", "3600"))
            warning = (f"Worker log has not changed for {log_age} seconds"
                       if log_age is not None and log_age >= stall_seconds else "")
            result.append({"worker_job_id": row["worker_job_id"], "job_id": row["job_id"],
                           "attempt_id": row["attempt_id"], "pid": row["pid"],
                           "status": row["status"], "devices": json.loads(row["devices_json"]),
                           "source": "managed", "log_path": str(work_dir / "stdout.log"),
                           "trace_id": row["trace_id"],
                           "operation_id": row["operation_id"],
                           "last_output_age_seconds": log_age, "warning": warning})
        return result

    def _ensure_test_script(self, executable: Path) -> None:
        """Keep the suite-root test launcher aligned with the Worker package.

        The script is installed to both ``INSTALL_ROOT/scripts/execution/`` and the
        suite root during deployment. Refresh it before every launch when the
        packaged source differs, so fixes do not depend on a manual recopy.
        """
        if executable.name != "run_GMS_Test_Auto.sh":
            return
        install_root = Path(env_get("GMS_PROJECT_ROOT") or Path(__file__).resolve().parent.parent)
        install_script = install_root / "scripts/execution" / "run_GMS_Test_Auto.sh"
        if not install_script.is_file():
            return
        temporary = executable.with_name(
            f".{executable.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        try:
            executable.parent.mkdir(parents=True, exist_ok=True)
            if (
                executable.is_file()
                and executable.read_bytes() == install_script.read_bytes()
            ):
                executable.chmod(0o755)
                return
            shutil.copy2(install_script, temporary)
            temporary.chmod(0o755)
            os.replace(temporary, executable)
        except OSError as exc:
            logger.warning(
                "Unable to refresh test launcher %s from %s: %s",
                executable,
                install_script,
                exc,
            )
        finally:
            temporary.unlink(missing_ok=True)

    def _validate_requested_module(self, argv: list[str]) -> None:
        """fail-fast：模块名不在套件 testcases/ 中时拒绝任务。

        run_GMS_Test_Auto.sh argv 形如 ``[script, test_type, module?,
        test_case?, ...]``；retry 模式（argv[2]=='retry'）与未指定模块时
        跳过校验。套件路径从 --test-suite 参数解析。
        """
        if len(argv) < 3 or argv[2].lower() == "retry":
            return
        suite_tools_path = ""
        filter_modules: list[str] = []
        for index, item in enumerate(argv):
            if item == "--test-suite" and index + 1 < len(argv):
                suite_tools_path = argv[index + 1]
            elif item == "--include-filter" and index + 1 < len(argv):
                mod_token = str(argv[index + 1]).strip().split()[0]
                if mod_token and mod_token not in filter_modules:
                    filter_modules.append(mod_token)
        if not suite_tools_path:
            return
        from .module_validation import validate_module_name

        modules_to_check: list[str] = []
        if not argv[2].startswith("--"):
            modules_to_check.append(argv[2])
        for mod_token in filter_modules:
            if mod_token not in modules_to_check:
                modules_to_check.append(mod_token)
        for module in modules_to_check:
            error = validate_module_name(module, suite_tools_path)
            if error:
                raise ValueError(error)

    def start_process(self, command: dict[str, Any]) -> dict[str, Any]:
        payload = command.get("payload", {})
        # execution_spec 是权威输入：Worker 用共享 builder 从 spec 重建 argv，
        # 而不是信任 Controller 下发的 argv（argv 是派生数据，仅作对账）。
        spec = payload.get("execution_spec")
        if isinstance(spec, dict) and spec.get("test_type"):
            from foundation.execution_spec import (
                ExecutionSpecError,
                build_argv_from_spec,
            )

            try:
                argv = build_argv_from_spec(spec)
            except ExecutionSpecError as exc:
                raise ValueError(
                    f"invalid execution_spec in start_test payload: {exc.detail}"
                ) from exc
            if payload.get("argv") != argv:
                logger.warning(
                    "[Worker] start_test argv differs from execution_spec; "
                    "using argv rebuilt from spec"
                )
        else:
            argv = payload.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(x, str) for x in argv):
            raise ValueError("start_test payload requires argv string list")
        executable = Path(argv[0]).resolve()
        allowed = any(root.exists() and executable.is_relative_to(root.resolve())
                      for root in self.config.suite_roots)
        if not allowed:
            raise ValueError("test executable is outside configured suite roots")
        self._ensure_test_script(executable)
        if not executable.is_file():
            configured = ", ".join(str(r) for r in self.config.suite_roots)
            raise ValueError(
                f"test executable not found: {executable}. "
                f"Ensure run_GMS_Test_Auto.sh is deployed to a suite root ({configured})."
            )
        # fail-fast：模块名错误时拒绝任务，避免占用设备租约走完
        # tradefed 初始化约 4 秒才失败。argv[1]=test_type, argv[2]=module。
        self._validate_requested_module(argv)
        worker_job_id = payload.get("worker_job_id") or f"wj-{command['id']}"
        job_segment = _validated_job_path_segment(
            command.get("job_id") or command["id"], "job_id"
        )
        attempt_segment = _validated_job_path_segment(
            command.get("attempt_id") or "1", "attempt_id"
        )
        work_dir = self.config.data_root / "jobs" / job_segment / attempt_segment
        work_dir.mkdir(parents=True, exist_ok=True)
        if isinstance(spec, dict) and spec.get('preparations'):

            bound = [str(item).removeprefix(self.config.worker_id + ':') for item in payload.get('devices') or []]
            if not spec.get('test_type') or bound != spec.get('devices'):
                raise ValueError('Preparation devices must match the fenced job devices')
            with (work_dir / 'stdout.log').open('a', encoding='utf-8') as preparation_log:
                prepare_test_devices(spec, preparation_log)
        env = os.environ.copy()
        # 与 Controller 共用白名单再过滤一次。正常流量已在入队前
        # 校验，这里防御伪造/回放的 command payload——BASH_ENV 等键一旦
        # 进入 Bash 包装即等同于任意代码执行。
        # 参见 docs/architecture/adr/0001-controller-worker-boundary.md。
        payload_env, dropped_env_keys = _filter_job_env(payload.get("env"))
        if dropped_env_keys:
            logger.warning(
                "[Worker] start_test dropped non-allowlisted env keys: %s",
                ", ".join(sorted(dropped_env_keys)),
            )
        env.update(payload_env)
        exit_code_path = work_dir / "exit_code"
        wrapper = '"$@"; rc=$?; printf "%s" "$rc" > "$GMS_EXIT_CODE_FILE"; exit "$rc"'
        env["GMS_EXIT_CODE_FILE"] = str(exit_code_path)
        # 子进程已复制描述符，父进程立即关闭自身副本。
        with (work_dir / "stdout.log").open("ab", buffering=0) as stdout_file, \
                (work_dir / "stderr.log").open("ab", buffering=0) as stderr_file:
            process = open_process_group(
                ["/bin/bash", "-c", wrapper, "gms-worker-job", *argv],
                cwd=payload.get("cwd") or str(executable.parent),
                env=env,
                stdout=stdout_file,
                stderr=stderr_file,
            )
        try:
            pgid = os.getpgid(process.pid)
            with self._lock:
                self._processes[worker_job_id] = process
            with self.connect() as conn:
                conn.execute("""INSERT OR REPLACE INTO jobs
                    (worker_job_id,job_id,attempt_id,pid,pgid,status,devices_json,
                     work_dir,exit_code,error,command_id,trace_id,operation_id)
                     VALUES(?,?,?,?,?,'running',?,?,NULL,'',?,?,?)""",
                    (worker_job_id, command.get("job_id", ""), command.get("attempt_id", ""),
                     process.pid, pgid, json.dumps(payload.get("devices", [])),
                     str(work_dir), command["id"], command.get("trace_id", ""),
                     command.get("operation_id", "")))
        except Exception:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                logger.error(
                    "[Worker] process %s did not exit after persistence failure",
                    process.pid,
                )
            with self._lock:
                self._processes.pop(worker_job_id, None)
            raise
        return {"worker_job_id": worker_job_id, "pid": process.pid, "work_dir": str(work_dir)}

    def preparation_failure_events(self, command: dict) -> list[dict]:
        from foundation.tradefed_progress import parse_progress_line

        job_id = _validated_job_path_segment(command.get('job_id') or command['id'], 'job_id')
        attempt = _validated_job_path_segment(command.get('attempt_id') or '1', 'attempt_id')
        path = self.config.data_root / 'jobs' / job_id / attempt / 'stdout.log'
        if not path.is_file():
            return []
        events = []
        with path.open(encoding='utf-8', errors='replace') as handle:
            for line in handle:
                progress = parse_progress_line(line)
                if progress and progress.get('kind') == 'preparation':
                    events.append({'sequence': len(events), 'event_type': 'module_progress', 'source': 'preparation',
                                   'message': line[:4096], 'payload': {'progress': progress}})
                if len(events) >= 200:
                    break
        return events

    def stop_process(self, worker_job_id: str) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE worker_job_id=?", (worker_job_id,)).fetchone()
        if not row:
            raise ValueError("worker job not found")
        if row["status"] != "running":
            return {"worker_job_id": worker_job_id, "status": row["status"]}
        with self._lock:
            process = self._processes.get(worker_job_id)
        pgid = int(row["pgid"])
        pid = int(row["pid"])
        grace_seconds = max(
            0.1, float(env_get("GMS_WORKER_STOP_GRACE_SECONDS", "10"))
        )
        kill_wait_seconds = max(
            0.1, float(env_get("GMS_WORKER_KILL_WAIT_SECONDS", "5"))
        )
        with self.connect() as conn:
            claimed = conn.execute(
                "UPDATE jobs SET status='stopping' WHERE worker_job_id=? AND status='running'",
                (worker_job_id,),
            ).rowcount
        if claimed == 0:
            return self._job_status_payload(worker_job_id)
        try:
            try:
                os.killpg(pgid, signal.SIGINT)
            except ProcessLookupError:
                pass
            if process is not None:
                try:
                    exit_code = process.wait(timeout=grace_seconds)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(pgid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    try:
                        exit_code = process.wait(timeout=kill_wait_seconds)
                    except subprocess.TimeoutExpired as exc:
                        raise RuntimeError("worker process did not stop after SIGKILL") from exc
            else:
                deadline = time.monotonic() + grace_seconds
                while self.pid_alive(pid) and time.monotonic() < deadline:
                    time.sleep(0.1)
                if self.pid_alive(pid):
                    try:
                        os.killpg(pgid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    deadline = time.monotonic() + kill_wait_seconds
                    while self.pid_alive(pid) and time.monotonic() < deadline:
                        time.sleep(0.1)
                    if self.pid_alive(pid):
                        raise RuntimeError("worker process did not stop after SIGKILL")
                exit_code = None
        except (OSError, RuntimeError):
            if not self._restore_running_after_failed_kill(worker_job_id):
                return self._job_status_payload(worker_job_id)
            raise
        with self.connect() as conn:
            cancelled = conn.execute(
                "UPDATE jobs SET status='cancelled',exit_code=? "
                "WHERE worker_job_id=? AND status='stopping'",
                (exit_code, worker_job_id),
            ).rowcount
        if cancelled == 0:
            return self._job_status_payload(worker_job_id)
        with self._lock:
            self._processes.pop(worker_job_id, None)
        return {"worker_job_id": worker_job_id, "status": "cancelled"}

    def _job_status_payload(self, worker_job_id: str) -> dict[str, Any]:
        with self.connect() as conn:
            current = conn.execute(
                "SELECT status FROM jobs WHERE worker_job_id=?",
                (worker_job_id,),
            ).fetchone()
        status = current["status"] if current else "unknown"
        return {"worker_job_id": worker_job_id, "status": status}

    def _restore_running_after_failed_kill(self, worker_job_id: str) -> bool:
        """Put a still-owned stopping row back to running. False if another path finalized it."""
        with self.connect() as conn:
            restored = conn.execute(
                "UPDATE jobs SET status='running' WHERE worker_job_id=? AND status='stopping'",
                (worker_job_id,),
            ).rowcount
        return restored != 0

    def _terminal_job_row(self, worker_job_id: str):
        with self.connect() as conn:
            return conn.execute(
                "SELECT status, exit_code, work_dir FROM jobs WHERE worker_job_id=?",
                (worker_job_id,),
            ).fetchone()

    def wait_process(self, worker_job_id: str) -> dict[str, Any]:
        with self._lock:
            process = self._processes.get(worker_job_id)
        if process is None:
            row = self._terminal_job_row(worker_job_id)
            if row is not None and row["status"] in {"cancelled", "completed", "failed"}:
                return {
                    "worker_job_id": worker_job_id,
                    "status": row["status"],
                    "exit_code": row["exit_code"],
                    "remote_exit_confirmed": row["exit_code"] is not None,
                    "work_dir": row["work_dir"] or "",
                }
            raise ValueError("worker process is not attached to this agent instance")
        exit_code = process.wait()
        with self.connect() as conn:
            conn.execute(
                """UPDATE jobs SET status=CASE WHEN status='stopping' THEN 'cancelled' ELSE ? END,
                   exit_code=? WHERE worker_job_id=? AND status IN ('running','stopping')""",
                ("completed" if exit_code == 0 else "failed", exit_code, worker_job_id),
            )
        with self._lock:
            self._processes.pop(worker_job_id, None)
        row = self._terminal_job_row(worker_job_id)
        if row is None:
            raise ValueError("worker job not found")
        return {
            "worker_job_id": worker_job_id, "status": row["status"],
            "exit_code": row["exit_code"], "work_dir": row["work_dir"] or "",
            "remote_exit_confirmed": row["exit_code"] is not None,
        }

    def process_poll(self, worker_job_id: str) -> int | None:
        with self._lock:
            process = self._processes.get(worker_job_id)
        if process is not None:
            return process.poll()
        row = self._terminal_job_row(worker_job_id)
        if row is not None and row["status"] in {"cancelled", "completed", "failed"}:
            code = row["exit_code"]
            return 0 if code is None else int(code)
        raise ValueError("worker process is not attached to this agent instance")

    @staticmethod
    def pid_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            # POSIX:权限拒绝说明进程存在(属于其他 uid,如 sudo 启动的
            # fastboot/upgrade_tool),只是当前用户无权发信号。误判为
            # "不存在"会让 recoverable_jobs 把活进程标记为 failed。
            return True

    def recoverable_jobs(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE status IN ('running','stopping')"
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            if self.pid_alive(int(item["pid"])) or (Path(item["work_dir"]) / "exit_code").exists():
                result.append(item)
            elif item["status"] == "stopping":
                with self.connect() as conn:
                    conn.execute(
                        "UPDATE jobs SET status='cancelled',error=? "
                        "WHERE worker_job_id=? AND status='stopping'",
                        ("process stopped while Worker Agent was restarting",
                         item["worker_job_id"]),
                    )
            else:
                with self.connect() as conn:
                    conn.execute("UPDATE jobs SET status='failed',error='process missing after agent restart' WHERE worker_job_id=?",
                                 (item["worker_job_id"],))
        return result

    def finish_recovered_job(self, worker_job_id: str) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE worker_job_id=?", (worker_job_id,)).fetchone()
        if not row:
            raise ValueError("worker job not found")
        exit_path = Path(row["work_dir"]) / "exit_code"
        try:
            exit_code = int(exit_path.read_text().strip())
        except (OSError, ValueError):
            exit_code = None
        if exit_code is None:
            status = "failed"
            error = "recovered process exit could not be confirmed"
        else:
            status = "cancelled" if row["status"] == "stopping" else ("completed" if exit_code == 0 else "failed")
            error = "recovered process failed" if status == "failed" else ""
        with self.connect() as conn:
            conn.execute("UPDATE jobs SET status=?,exit_code=?,error=? WHERE worker_job_id=?",
                         (status, exit_code, error, worker_job_id))
        return {"worker_job_id": worker_job_id, "status": status, "exit_code": exit_code,
                "remote_exit_confirmed": exit_code is not None, "error": error,
                "work_dir": row["work_dir"], "command_id": row["command_id"],
                "job_id": row["job_id"], "attempt_id": row["attempt_id"]}


def prepare_test_devices(spec: dict, log, *, run=run_local_command, clock=time.monotonic) -> None:
    from foundation.device_action_spec import wake_screen_result

    devices = list(spec.get('devices') or [])
    options = validate_execution_options(spec, device_count=len(devices))
    started = clock()
    extra_budget = sum(
        int(PREPARATION_TEMPLATES[action].get('timeout_seconds') or 0) * max(1, len(devices))
        for action in options['preparations']
        if PREPARATION_TEMPLATES[action].get('timeout_seconds')
    )
    budget = 20 + extra_budget
    for action in options['preparations']:
        template = PREPARATION_TEMPLATES[action]
        cmd_cap = int(template.get('timeout_seconds') or 5)
        for serial in devices:
            log.write('[GMS_PREP] ' + json.dumps({'action': action, 'device': serial, 'state': 'running'}) + '\n')
            log.flush()
            for command in template['commands']:
                remaining = budget - (clock() - started)
                if remaining <= 0:
                    log.write('[GMS_PREP] ' + json.dumps({'action': action, 'device': serial, 'state': 'failed'}) + '\n')
                    log.flush()
                    raise ValueError(f'Device preparation exceeded its {budget} second budget')
                result = run(['adb', '-s', serial, *command], timeout=max(1, min(cmd_cap, int(remaining))))
                if action == 'wake_screen':
                    outcome = wake_screen_result(
                        serial, result.ok, (result.stdout or result.stderr or '').strip()
                    )
                    if not outcome['success']:
                        log.write('[GMS_PREP] ' + json.dumps({'action': action, 'device': serial, 'state': 'failed'}) + '\n')
                        log.flush()
                        raise ValueError(
                            f"Device preparation wake_screen failed for {serial} "
                            f"(screen={outcome['screen']}, keyguard={outcome['keyguard']})"
                        )
                elif not result.ok:
                    log.write('[GMS_PREP] ' + json.dumps({'action': action, 'device': serial, 'state': 'failed'}) + '\n')
                    log.flush()
                    raise ValueError(f'Device preparation {action} failed for {serial}')
            log.write('[GMS_PREP] ' + json.dumps({'action': action, 'device': serial, 'state': 'completed'}) + '\n')
            log.flush()
