"""Remote side-effect identity and stop confirmation.

The execution id is issued before the device-affecting command. A stop is
only a request until the executor observes a remote exit status. Timeout,
a channel that closes without an exit, and a process restart leave the
execution unconfirmed; they do not invent an exit code.
"""

from __future__ import annotations

import logging
import sqlite3
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from uuid import uuid4

from foundation.command_result import CommandResult, remote_work_unconfirmed
from foundation.database import connect_readonly, connect_sqlite
from foundation.error_model import ApiError
from foundation.timestamps import utc_iso


logger = logging.getLogger(__name__)
_lock = threading.Lock()
_journal: Path | None = None
_claim_verifier: Callable[[str, int | None], bool] | None = None

# Operations whose device effect cannot be undone by observing the exit later:
# flashing firmware or a GSI, rebooting a device straight from fastboot, or
# erasing userdata. They must be journaled durably and must name the device
# claim that authorised them; anything else is a contract violation, not a
# best-effort record.
IRREVERSIBLE_REMOTE_KINDS = frozenset({
    "device_factory_reset",
    "firmware_burn",
    "firmware_enter_loader",
    "firmware_enter_maskrom",
    "firmware_erase_flash",
    "firmware_fastboot_reboot",
    "gsi_burn",
    "gsi_reboot",
    "local_flash",
    "source_flash",
})


def requires_durable_binding(kind: str) -> bool:
    """True when this execution must be journaled and claim-bound."""
    name = str(kind or "").strip()
    return name in IRREVERSIBLE_REMOTE_KINDS or name.startswith("bootloader_")


@dataclass(frozen=True)
class RemoteExecution:
    """One remote side effect and what has actually been observed."""

    execution_id: str
    kind: str
    stop_requested: bool = False
    exit_confirmed: bool = False
    exit_code: int | None = None
    disconnected: bool = False
    claim_id: str = ""
    claim_generation: int | None = None
    task_id: str = ""
    task_generation: int | None = None
    source_id: str = ""


def _execution_from_row(row: sqlite3.Row | dict) -> RemoteExecution:
    keys = set(row.keys())
    return RemoteExecution(
        execution_id=str(row["execution_id"]),
        kind=str(row["kind"]),
        stop_requested=bool(row["stop_requested"]),
        exit_confirmed=bool(row["exit_confirmed"]),
        exit_code=row["exit_code"],
        disconnected=bool(row["disconnected"]),
        claim_id=str(row["claim_id"] if "claim_id" in keys else ""),
        claim_generation=row["claim_generation"] if "claim_generation" in keys else None,
        task_id=str(row["task_id"] if "task_id" in keys else ""),
        task_generation=row["task_generation"] if "task_generation" in keys else None,
        source_id=str(row["source_id"] if "source_id" in keys else ""),
    )


def default_remote_execution_journal(data_root: Path | str) -> Path:
    return Path(data_root) / "tasks" / "remote_executions.sqlite3"


def bind_remote_execution_journal(path: Path | None) -> None:
    """Remember device-affecting commands across process restarts.

    Tests pass None. A bound journal is created before the first command and
    a write failure refuses to start that command.
    """
    global _journal
    with _lock:
        if path is None:
            _journal = None
            return
        journal = Path(path)
    _ensure_journal(journal)
    with _lock:
        _journal = journal


def bind_remote_claim_verifier(
    verifier: Callable[[str, int | None], bool] | None,
) -> None:
    """Bind the live device-claim authorizer used before irreversible side effects.

    The composition root binds the same claim registry the device guards use, so
    an irreversible execution is checked against the live claim instead of
    trusting the id its caller passed in.
    """
    global _claim_verifier
    with _lock:
        _claim_verifier = verifier


def bound_remote_claim_verifier() -> Callable[[str, int | None], bool] | None:
    with _lock:
        return _claim_verifier


def begin_remote_execution(
    kind: str,
    *,
    execution_id: str = "",
    claim_id: str = "",
    claim_generation: int | None = None,
    task_id: str = "",
    task_generation: int | None = None,
    source_id: str = "",
    claim_verifier: Callable[[str, int | None], bool] | None = None,
) -> RemoteExecution:
    """Issue a new id bound to its device claim/task generation before execution."""
    cleaned = str(kind or "").strip()
    if not cleaned:
        raise ValueError("remote execution kind is required")
    claim = str(claim_id or "").strip()
    claim_gen = int(claim_generation) if claim_generation is not None else None
    durable = requires_durable_binding(cleaned)
    if durable:
        # A risky side effect that nobody journaled cannot be reconciled after a
        # restart, and one without a claim was never authorised to touch the
        # device. Refuse before the command reaches the hardware.
        with _lock:
            journal = _journal
            verifier = claim_verifier if claim_verifier is not None else _claim_verifier
        if journal is None:
            raise ApiError.dependency_unavailable(
                "远端执行日志未初始化，已拒绝执行不可逆操作",
            )
        if not claim or claim_gen is None:
            raise ApiError.conflict(
                "该操作会改变设备状态，必须先取得设备锁才能执行",
                next_actions=({"action": "等待设备释放或结束占用该设备的操作后重试"},),
            )
        if verifier is None:
            raise ApiError.dependency_unavailable(
                "设备锁校验服务未初始化，已拒绝执行不可逆操作",
            )
        if not verifier(claim, claim_gen):
            raise ApiError.conflict(
                "设备锁已失效或已被其他操作接管，无法执行远端设备操作",
                next_actions=({"action": "重新确认设备占用状态后再重试"},),
            )
    execution = RemoteExecution(
        execution_id=str(execution_id or "").strip() or uuid4().hex,
        kind=cleaned,
        claim_id=claim,
        claim_generation=claim_gen,
        task_id=str(task_id or "").strip(),
        task_generation=(
            int(task_generation) if task_generation is not None else None
        ),
        source_id=str(source_id or "").strip(),
    )
    if durable:
        # The application can unbind these dependencies while the live check
        # is in flight. Do not issue an id against a different runtime or let
        # the optional persistence path silently skip the initial record.
        with _lock:
            if _journal != journal or (claim_verifier is None and _claim_verifier is not verifier):
                raise ApiError.dependency_unavailable("远端执行绑定已变化，已拒绝执行不可逆操作")
            _persist(execution)
    else:
        _persist(execution)
    return execution


def request_remote_stop(execution: RemoteExecution) -> RemoteExecution:
    """Record a stop request. This does not claim the remote process exited."""
    if execution.exit_confirmed:
        return execution
    updated = replace(execution, stop_requested=True)
    _persist(updated)
    return updated


def request_remote_stop_by_id(execution_id: str) -> RemoteExecution | None:
    """Mark an existing journaled execution as stop-requested."""
    cleaned = str(execution_id or "").strip()
    if not cleaned:
        return None
    loaded = load_remote_execution(cleaned)
    if loaded is None:
        return None
    return request_remote_stop(loaded)


def observe_remote_execution(
    execution: RemoteExecution,
    result: CommandResult,
    *,
    expected_claim_generation: int | None = None,
    expected_task_generation: int | None = None,
) -> RemoteExecution:
    """Fold an executor result into the execution without regressing a confirmed exit."""
    if (
        expected_claim_generation is not None
        and execution.claim_generation is not None
        and int(expected_claim_generation) != int(execution.claim_generation)
    ):
        raise ValueError("stale claim generation cannot update remote execution")
    if (
        expected_task_generation is not None
        and execution.task_generation is not None
        and int(expected_task_generation) != int(execution.task_generation)
    ):
        raise ValueError("stale task generation cannot update remote execution")
    if execution.exit_confirmed:
        return execution
    if remote_work_unconfirmed(result):
        updated = replace(
            execution,
            exit_confirmed=False,
            exit_code=None,
            disconnected=True,
        )
    else:
        updated = replace(
            execution,
            exit_confirmed=True,
            exit_code=int(result.code),
            disconnected=False,
        )
    _persist(updated)
    return updated


def reconcile_remote_execution(execution: RemoteExecution, *, restarted: bool = False) -> RemoteExecution:
    """A restart or a lost channel cannot confirm an exit that was not observed."""
    if execution.exit_confirmed:
        return execution
    # restarted is part of the call contract: a new process still has no exit status.
    del restarted
    updated = replace(execution, disconnected=True)
    _persist(updated)
    return updated


def reconcile_persisted_remote_executions() -> int:
    """A new process has not observed exits that the previous process left open."""
    path = _journal
    if path is None or not path.is_file():
        return 0
    with connect_sqlite(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        updated = conn.execute(
            "UPDATE remote_executions SET disconnected=1, updated_at=? WHERE exit_confirmed=0",
            (utc_iso(),),
        )
        return int(updated.rowcount)


def _ensure_journal(path: Path) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with connect_sqlite(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS remote_executions (
                execution_id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                stop_requested INTEGER NOT NULL,
                exit_confirmed INTEGER NOT NULL,
                exit_code INTEGER,
                disconnected INTEGER NOT NULL,
                claim_id TEXT NOT NULL DEFAULT '',
                claim_generation INTEGER,
                task_id TEXT NOT NULL DEFAULT '',
                task_generation INTEGER,
                source_id TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            )"""
        )
        user_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if user_version < 2:
            cols = {
                row[1]
                for row in conn.execute("PRAGMA table_info(remote_executions)").fetchall()
            }
            for col, ddl in (
                ("claim_id", "TEXT NOT NULL DEFAULT ''"),
                ("claim_generation", "INTEGER"),
                ("task_id", "TEXT NOT NULL DEFAULT ''"),
                ("task_generation", "INTEGER"),
                ("source_id", "TEXT NOT NULL DEFAULT ''"),
            ):
                if col not in cols:
                    conn.execute(f"ALTER TABLE remote_executions ADD COLUMN {col} {ddl}")
            conn.execute(
                """CREATE INDEX IF NOT EXISTS idx_remote_exec_source
                   ON remote_executions(source_id, exit_confirmed)"""
            )
            conn.execute(
                """CREATE INDEX IF NOT EXISTS idx_remote_exec_task
                   ON remote_executions(task_id, exit_confirmed)"""
            )
            conn.execute("PRAGMA user_version = 2")


def _persist(execution: RemoteExecution) -> None:
    path = _journal
    if path is None:
        return
    try:
        with connect_sqlite(path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT claim_generation, task_generation FROM remote_executions WHERE execution_id=?",
                (execution.execution_id,),
            ).fetchone()
            if existing is not None:
                if (
                    existing["claim_generation"] is not None
                    and execution.claim_generation is not None
                    and int(existing["claim_generation"]) != int(execution.claim_generation)
                ):
                    raise ValueError("stale claim generation cannot overwrite remote execution")
                if (
                    existing["task_generation"] is not None
                    and execution.task_generation is not None
                    and int(existing["task_generation"]) != int(execution.task_generation)
                ):
                    raise ValueError("stale task generation cannot overwrite remote execution")
            conn.execute(
                """INSERT INTO remote_executions (
                    execution_id, kind, stop_requested, exit_confirmed, exit_code,
                    disconnected, claim_id, claim_generation, task_id, task_generation,
                    source_id, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(execution_id) DO UPDATE SET
                    kind=excluded.kind,
                    stop_requested=MAX(remote_executions.stop_requested, excluded.stop_requested),
                    exit_confirmed=excluded.exit_confirmed,
                    exit_code=excluded.exit_code,
                    disconnected=excluded.disconnected,
                    claim_id=COALESCE(NULLIF(excluded.claim_id, ''), remote_executions.claim_id),
                    claim_generation=COALESCE(excluded.claim_generation, remote_executions.claim_generation),
                    task_id=COALESCE(NULLIF(excluded.task_id, ''), remote_executions.task_id),
                    task_generation=COALESCE(excluded.task_generation, remote_executions.task_generation),
                    source_id=COALESCE(NULLIF(excluded.source_id, ''), remote_executions.source_id),
                    updated_at=excluded.updated_at
                WHERE remote_executions.exit_confirmed=0""",
                (
                    execution.execution_id,
                    execution.kind,
                    int(execution.stop_requested),
                    int(execution.exit_confirmed),
                    execution.exit_code,
                    int(execution.disconnected),
                    execution.claim_id,
                    execution.claim_generation,
                    execution.task_id,
                    execution.task_generation,
                    execution.source_id,
                    utc_iso(),
                ),
            )
    except ValueError:
        raise
    except (OSError, sqlite3.Error) as exc:
        logger.exception("Remote execution %s was not journaled", execution.execution_id)
        raise ApiError.dependency_unavailable("远端执行记录未能写入") from exc


def load_remote_execution(execution_id: str) -> RemoteExecution | None:
    row = _stored_remote_execution(execution_id)
    return None if row is None else _execution_from_row(row)


def find_open_remote_executions(
    *,
    source_id: str = "",
    task_id: str = "",
    claim_id: str = "",
) -> list[RemoteExecution]:
    path = _journal
    if path is None or not path.is_file():
        return []
    clauses = ["exit_confirmed=0"]
    values: list[str] = []
    if source_id:
        clauses.append("source_id=?")
        values.append(source_id)
    if task_id:
        clauses.append("task_id=?")
        values.append(task_id)
    if claim_id:
        clauses.append("claim_id=?")
        values.append(claim_id)
    if len(clauses) == 1:
        return []
    with connect_readonly(path) as conn:
        rows = conn.execute(
            f"SELECT * FROM remote_executions WHERE {' AND '.join(clauses)}",
            values,
        ).fetchall()
    return [_execution_from_row(row) for row in rows]


def _stored_remote_execution(execution_id: str) -> dict | None:
    path = _journal
    if path is None or not path.is_file():
        return None
    with connect_readonly(path) as conn:
        row = conn.execute(
            "SELECT * FROM remote_executions WHERE execution_id=?",
            (execution_id,),
        ).fetchone()
    return None if row is None else dict(row)


def remote_confirmation(execution: RemoteExecution) -> str:
    """Public confirmation state: unconfirmed, stop_confirmed, completed, or failed."""
    if not execution.exit_confirmed:
        return "unconfirmed"
    if execution.stop_requested:
        return "stop_confirmed"
    if execution.exit_code == 0:
        return "completed"
    return "failed"


def public_remote_execution(execution: RemoteExecution) -> dict[str, object]:
    """Fields safe to put on a device-operation result."""
    payload: dict[str, object] = {
        "execution_id": execution.execution_id,
        "remote_confirmation": remote_confirmation(execution),
    }
    if execution.stop_requested:
        payload["stop_requested"] = True
    if execution.claim_id:
        payload["claim_id"] = execution.claim_id
    if execution.claim_generation is not None:
        payload["claim_generation"] = execution.claim_generation
    if execution.task_id:
        payload["task_id"] = execution.task_id
    if execution.task_generation is not None:
        payload["task_generation"] = execution.task_generation
    if execution.source_id:
        payload["source_id"] = execution.source_id
    return payload


def device_result_unconfirmed(result: Any, *, stop_requested: bool = False) -> bool:
    """Check operation results before publishing an exit or releasing a device."""
    if not isinstance(result, dict):
        return False
    if (
        result.get("remote_confirmation") == "unconfirmed"
        or result.get("remote_exit_confirmed") is False
        or result.get("retain_device_lock") is True
    ):
        return True
    if result.get("unconfirmed") or result.get("timed_out") or result.get("async_pending"):
        return True
    if bool(result.get("cleanup_errors")) or result.get("reconcile_required"):
        return True
    items = result.get("results")
    if isinstance(items, list) and any(
        item.get("remote_exit_confirmed") is False
        for item in items
        if isinstance(item, dict)
    ):
        return True
    if stop_requested:
        # A cancelled flag is the request. Exit confirmation is a separate fact.
        if (
            result.get("remote_confirmation") == "stop_confirmed"
            or result.get("stop_confirmed") is True
            or result.get("remote_exit_confirmed") is True
        ):
            return False
        return True
    return False


def _result_exit_code(result: Any) -> int:
    if not isinstance(result, dict):
        return 0
    for key in ("exit_code", "returncode"):
        if result.get(key) is not None:
            return int(result[key])
    if result.get("success") is False:
        return 1
    summary = result.get("summary")
    if isinstance(summary, dict) and summary.get("failed", 0) > 0 and summary.get("success", 0) == 0:
        return 1
    return 0


def finalize_device_execution(
    execution: RemoteExecution | None,
    *,
    result: Any = None,
    exc: BaseException | None = None,
    stop_requested: bool = False,
) -> tuple[RemoteExecution | None, str, dict[str, Any]]:
    """Observe real return/exception evidence without fabricating completion."""
    if exc is not None:
        cleanup_errors = getattr(exc, "cleanup_errors", []) or []
        cancelled = bool(getattr(exc, "cancelled", False))
        stopped = bool(cancelled or stop_requested)
        unconfirmed = (
            bool(cleanup_errors)
            or bool(getattr(exc, "unconfirmed", False))
            or isinstance(exc, (TimeoutError, ConnectionError, subprocess.TimeoutExpired))
            or (stopped and getattr(exc, "stop_confirmed", True) is False)
        )
        if execution is not None:
            if stopped:
                execution = request_remote_stop(execution)
            if unconfirmed:
                execution = reconcile_remote_execution(execution)
            else:
                execution = observe_remote_execution(
                    execution,
                    CommandResult(code=0 if cancelled else 1, remote_exit_confirmed=True),
                    expected_claim_generation=execution.claim_generation,
                    expected_task_generation=execution.task_generation,
                )
        remote_fields = public_remote_execution(execution) if execution is not None else {}
        retain_lock = bool(execution is not None and remote_confirmation(execution) == "unconfirmed")
        reported = "failed" if unconfirmed else ("cancelled" if cancelled else "failed")
        return execution, reported, {
            "remote_fields": remote_fields,
            "retain_lock": retain_lock,
            "cleanup_errors": cleanup_errors,
            "cancelled": cancelled,
        }

    cancelled = bool(isinstance(result, dict) and result.get("cancelled"))
    stopped = bool(cancelled or stop_requested)
    unconfirmed = device_result_unconfirmed(result, stop_requested=stopped)
    exit_code = _result_exit_code(result)
    if execution is not None:
        if stopped:
            execution = request_remote_stop(execution)
        if unconfirmed:
            execution = reconcile_remote_execution(execution)
        else:
            execution = observe_remote_execution(
                execution,
                CommandResult(code=exit_code, remote_exit_confirmed=True),
                expected_claim_generation=execution.claim_generation,
                expected_task_generation=execution.task_generation,
            )
    remote_fields = public_remote_execution(execution) if execution is not None else {}
    retain_lock = bool(execution is not None and remote_confirmation(execution) == "unconfirmed")
    if unconfirmed:
        status = "failed"
    elif cancelled:
        status = "cancelled"
    elif (isinstance(result, dict) and result.get("success") is False) or exit_code != 0:
        status = "failed"
    else:
        status = "completed"
    return execution, status, {
        "remote_fields": remote_fields,
        "retain_lock": retain_lock,
        "cancelled": cancelled,
    }
