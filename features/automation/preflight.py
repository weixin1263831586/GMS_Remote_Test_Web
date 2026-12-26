"""Durable ATS preflight task lifecycle and signed preflight receipt reuse.

One bounded shared executor runs the single preflight execution core for both
the sync-compatible endpoint and the durable task endpoint. Cancellation is
durable: an in-process ``threading.Event`` only accelerates same-process
wakeup, while the authoritative judgement reads the task's persisted phase in
the ``TaskRegistry`` so a cancel issued by another process aborts locks, SSH
probes and receipt publication here too.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import threading
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

from features.auth import AutomationCapabilityError, sign_scoped_payload, verify_scoped_payload
from features.automation.build_inputs import resolve_run_patch_identity
from foundation import config as _config
from foundation.observability.timestamps import try_parse_utc, utc_iso, utc_now
from foundation.storage.database import sqlite_transaction
from foundation.storage.sqlite_store import SqliteStore
from foundation.task_runtime.lifecycle import TaskPhase
from foundation.task_runtime.progress import TaskStageReporter, task_stage_snapshot
from foundation.task_runtime.registry import (
    LEASE_TTL,
    TaskExecution,
    TaskRecord,
    TaskRegistry,
    TaskRegistryError,
    default_registry_path,
)
from foundation.task_runtime.tasks import TaskLeaseScope
from foundation.web.error_model import ApiError


PREFLIGHT_STAGES = {
    "validation": "任务参数及权限",
    "recovery": "AOA / GSI / Wi-Fi",
    "build": "集群及编译配置",
    "artifact": "已有固件来源",
    "worker_suite": "Worker / 测试套件",
    "device": "设备库存及锁定",
    "target_recovery": "目标设备 AOA 恢复兼容性",
    "patch": "Gerrit 补丁兼容性",
    "receipt": "生成可信预检回执",
}

PREFLIGHT_RECEIPT_TTL_SECONDS = 900
_RECEIPT_PURPOSE = "automation_preflight_receipt_v1"

# Default concurrency cap per coordinator instance. Keeping the executor scoped
# to each coordinator (with lazy startup and explicit lifespan shutdown) prevents
# unrelated instances or test runs from starving a single 4-thread global pool.
_DEFAULT_PREFLIGHT_MAX_WORKERS = 8

_SCHEMA = """
CREATE TABLE IF NOT EXISTS preflight_receipts (
    receipt_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    elevated INTEGER NOT NULL,
    plan_digest TEXT NOT NULL,
    has_runtime_password INTEGER NOT NULL,
    patch_resolution_json TEXT,
    data_json TEXT NOT NULL,
    signature TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_preflight_receipts_owner
    ON preflight_receipts (owner_id, expires_at);

CREATE TABLE IF NOT EXISTS preflight_task_results (
    task_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    receipt_id TEXT NOT NULL,
    data_json TEXT NOT NULL,
    error TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
"""


class _PreflightDbStore(SqliteStore):
    _REQUIRED_TABLES = frozenset({"preflight_receipts", "preflight_task_results"})
    _TIMEOUT = 30.0

    def _apply_schema(self, conn) -> None:
        conn.executescript(_SCHEMA)


_PREFLIGHT_STORE_LOCK = threading.Lock()
_PREFLIGHT_STORES: dict[str, _PreflightDbStore] = {}


def _get_preflight_store(path: Path) -> _PreflightDbStore:
    key = str(path.resolve())
    with _PREFLIGHT_STORE_LOCK:
        store = _PREFLIGHT_STORES.get(key)
        if store is None:
            store = _PreflightDbStore(path)
            _PREFLIGHT_STORES[key] = store
        return store


def _sanitized_plan(plan: Any) -> Any:
    if not isinstance(plan, dict):
        return plan
    cloned = copy.deepcopy(plan)
    build = cloned.get("build")
    if isinstance(build, dict):
        build.pop("server_password", None)
    return cloned


def canonical_preflight_plan_digest(req: dict[str, Any]) -> str:
    payload = {
        "test_plan": _sanitized_plan(req.get("test_plan") or {}),
        "devices": req.get("devices") or [],
        "artifact_path": str(req.get("artifact_path") or ""),
        "retry_of_run_id": str(req.get("retry_of_run_id") or ""),
    }
    encoded = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _has_runtime_password(req: dict[str, Any]) -> bool:
    if str(req.get("build_server_password") or "").strip():
        return True
    plan = req.get("test_plan")
    if isinstance(plan, dict) and isinstance(plan.get("build"), dict):
        return bool(str(plan["build"].get("server_password") or "").strip())
    return False


class PreflightReceiptError(ValueError):
    """Raised when a caller presents an invalid, mismatched, or expired receipt."""


class PreflightCancelledError(ValueError):
    """Raised when the durable preflight task observed a cancellation."""


def _is_task_cancelled(
    registry: TaskRegistry,
    task_id: str,
    *,
    owner_id: str,
    local_flag: threading.Event | None = None,
) -> bool:
    """Authoritative cancellation judgement for one preflight task.

    The in-process ``threading.Event`` is only a same-process fast path; the
    durable ``TaskRegistry`` phase (``stopping``/``cancelled``) is what makes a
    cancel issued by an independent process observable here before locks are
    taken, SSH probes run, or the receipt is published.
    """
    if local_flag is not None and local_flag.is_set():
        return True
    record = registry.get(task_id, owner_id=owner_id)
    return record is not None and record.phase in {TaskPhase.STOPPING, TaskPhase.CANCELLED}


@dataclass(frozen=True)
class _PreflightAttempt:
    """One registered execution handed to the shared pool by both endpoints."""

    service: Any
    req: dict[str, Any]
    principal: Any
    elevated: bool
    refresh: bool
    registry: TaskRegistry
    task_id: str
    execution: TaskExecution
    reg_owner: str
    owner: str
    actor: str


class PreflightCoordinator:
    """Tracks durable ``automation_preflight`` tasks and signed preflight receipts."""

    def __init__(
        self,
        *,
        data_root: Path | None = None,
        max_workers: int = _DEFAULT_PREFLIGHT_MAX_WORKERS,
    ) -> None:
        self._data_root = Path(data_root) if data_root is not None else None
        self._max_workers = max(1, int(max_workers))
        self._lock = threading.Lock()
        self._cancel_flags: dict[str, threading.Event] = {}
        self._executor: ThreadPoolExecutor | None = None

    def _get_executor(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=self._max_workers,
                    thread_name_prefix="ats-preflight",
                )
            return self._executor

    def shutdown(self, *, wait: bool = False, cancel_futures: bool = False) -> None:
        with self._lock:
            executor = self._executor
            self._executor = None
        if executor is not None:
            executor.shutdown(wait=wait, cancel_futures=cancel_futures)

    def _root(self) -> Path:
        return self._data_root if self._data_root is not None else Path(_config.settings.data_root)

    def _registry(self) -> TaskRegistry:
        return TaskRegistry(default_registry_path(self._root()))

    @staticmethod
    def _principal_ids(principal: Any, *, owner_override: str = "") -> tuple[str, str, str, str]:
        owner = str(owner_override or getattr(principal, "resource_owner_id", "") or "")
        actor = str(getattr(principal, "id", "") or owner)
        reg_owner = owner or "anonymous"
        reg_actor = actor or reg_owner
        return owner, actor, reg_owner, reg_actor

    @contextmanager
    def _open_db(self):
        path = self._root() / "automation" / "preflight.sqlite3"
        conn = _get_preflight_store(path)._connect()
        try:
            yield conn
        finally:
            conn.close()

    def _cancel_flag(self, task_id: str) -> threading.Event:
        with self._lock:
            flag = self._cancel_flags.get(task_id)
            if flag is None:
                flag = threading.Event()
                self._cancel_flags[task_id] = flag
            return flag

    def _peek_cancel_flag(self, task_id: str) -> threading.Event | None:
        with self._lock:
            return self._cancel_flags.get(task_id)

    @staticmethod
    def _receipt_payload(
        *,
        receipt_id: str,
        owner_id: str,
        actor_id: str,
        elevated: bool,
        plan_digest: str,
        has_runtime_password: bool,
        patch_resolution_json: str,
        expires_at: str,
    ) -> str:
        return json.dumps(
            {
                "receipt_id": receipt_id,
                "owner_id": owner_id,
                "actor_id": actor_id,
                "elevated": bool(elevated),
                "plan_digest": plan_digest,
                "has_runtime_password": bool(has_runtime_password),
                "patch_resolution": patch_resolution_json,
                "expires_at": expires_at,
            },
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )

    def issue_receipt(
        self,
        req: dict[str, Any],
        *,
        owner_id: str,
        actor_id: str,
        elevated: bool,
        patch_resolution: dict[str, Any] | None,
        data: dict[str, Any],
        ttl_seconds: int = PREFLIGHT_RECEIPT_TTL_SECONDS,
    ) -> tuple[str, str]:
        receipt_id = f"pfr-{uuid.uuid4().hex[:16]}"
        plan_digest = canonical_preflight_plan_digest(req)
        has_pw = _has_runtime_password(req)
        now = utc_now()
        expires_at = utc_iso(now + timedelta(seconds=max(60, int(ttl_seconds))))
        patch_json = (
            json.dumps(patch_resolution, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
            if patch_resolution is not None
            else ""
        )
        data_json = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        payload = self._receipt_payload(
            receipt_id=receipt_id,
            owner_id=owner_id,
            actor_id=actor_id,
            elevated=bool(elevated),
            plan_digest=plan_digest,
            has_runtime_password=has_pw,
            patch_resolution_json=patch_json,
            expires_at=expires_at,
        )
        sig = sign_scoped_payload(_RECEIPT_PURPOSE, payload)
        with self._open_db() as conn, sqlite_transaction(conn):
            conn.execute(
                """
                INSERT INTO preflight_receipts
                    (receipt_id, owner_id, actor_id, elevated, plan_digest, has_runtime_password,
                     patch_resolution_json, data_json, signature, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt_id,
                    owner_id,
                    actor_id,
                    1 if elevated else 0,
                    plan_digest,
                    1 if has_pw else 0,
                    patch_json,
                    data_json,
                    sig,
                    utc_iso(now),
                    expires_at,
                ),
            )
            conn.execute(
                "DELETE FROM preflight_receipts WHERE expires_at <= ?",
                (utc_iso(now),),
            )
        return receipt_id, expires_at

    def delete_receipt(self, receipt_id: str) -> None:
        """Remove a receipt that must never become reusable after a lost race."""
        with self._open_db() as conn, sqlite_transaction(conn):
            conn.execute(
                "DELETE FROM preflight_receipts WHERE receipt_id = ?",
                (str(receipt_id or ""),),
            )

    def verify_receipt_patch_resolution(
        self,
        receipt_id: str,
        req: dict[str, Any],
        *,
        owner_id: str,
        actor_id: str,
        elevated: bool,
    ) -> dict[str, Any] | None:
        """Verify signature, owner, actor, plan digest, privilege and expiry."""
        rid = str(receipt_id or "").strip()
        if not rid:
            raise PreflightReceiptError("预检凭据无效")
        if _has_runtime_password(req):
            raise PreflightReceiptError("运行时密码构建的预检凭据不可跳过校验，请重新预检")
        with self._open_db() as conn:
            row = conn.execute(
                """
                SELECT owner_id, actor_id, elevated, plan_digest, has_runtime_password,
                       patch_resolution_json, signature, expires_at
                FROM preflight_receipts
                WHERE receipt_id = ?
                """,
                (rid,),
            ).fetchone()
        if row is None:
            raise PreflightReceiptError("预检凭据不存在或已失效，请重新预检")
        (
            row_owner,
            row_actor,
            row_elevated,
            row_digest,
            row_has_pw,
            patch_json,
            signature,
            expires_raw,
        ) = row
        if row_owner != owner_id:
            raise PreflightReceiptError("预检凭据归属账号不匹配，请重新预检")
        if str(row_actor or "") != str(actor_id or ""):
            raise PreflightReceiptError("预检凭据属于其他操作者，请重新预检")
        if row_has_pw:
            raise PreflightReceiptError("含临时密码的预检凭据不可复用，请重新预检")
        if bool(row_elevated) and not elevated:
            raise PreflightReceiptError("管理员提权会话已失效，请重新预检")
        expires_at = try_parse_utc(expires_raw)
        if expires_at is None or expires_at <= utc_now():
            raise PreflightReceiptError("预检凭据已过期，请重新预检")
        payload = self._receipt_payload(
            receipt_id=rid,
            owner_id=row_owner,
            actor_id=row_actor,
            elevated=bool(row_elevated),
            plan_digest=row_digest,
            has_runtime_password=bool(row_has_pw),
            patch_resolution_json=str(patch_json or ""),
            expires_at=expires_raw,
        )
        if not verify_scoped_payload(_RECEIPT_PURPOSE, payload, signature):
            raise PreflightReceiptError("预检凭据签名校验失败，请重新预检")
        if row_digest != canonical_preflight_plan_digest(req):
            raise PreflightReceiptError("流水线配置已变化，请重新预检")
        if not patch_json:
            return None
        parsed = json.loads(patch_json)
        return parsed if isinstance(parsed, dict) else None

    @staticmethod
    def _enrich_patch_data(data: dict[str, Any], resolution: dict[str, Any] | None) -> dict[str, Any]:
        if resolution is not None:
            patches = resolution["patches"]
            data["gerrit_patch"] = patches[0] if len(patches) == 1 else patches
            data["project_identity"] = resolution["project_identity"]
            data["patch_compatibility"] = resolution["compatibility"]
            data["patch_resolution"] = resolution
        return data

    def _finish_cancelled_or_failed(
        self,
        registry: TaskRegistry,
        task_id: str,
        *,
        reg_owner: str,
        execution: TaskExecution | None,
        cancelled: bool,
        error: str,
        error_info: dict[str, Any] | None = None,
    ) -> None:
        if cancelled:
            try:
                registry.confirm_stopped(
                    task_id,
                    owner_id=reg_owner,
                    execution=execution,
                    outcome="cancelled",
                )
                return
            except TaskRegistryError:
                pass
        with suppress(TaskRegistryError):
            registry.update(
                task_id,
                status="cancelled" if cancelled else "failed",
                error=error,
                result={"error_info": error_info} if error_info and not cancelled else None,
                detail={"error": error},
                owner_id=reg_owner,
                execution=execution,
            )

    # ------------------------------------------------------------- execution

    def _start_preflight_task(
        self,
        service: Any,
        req: dict[str, Any],
        *,
        principal: Any,
        elevated: bool,
        refresh: bool,
        dedup: bool,
    ) -> tuple[TaskRecord, Future | None]:
        """Register one durable task and schedule the single execution core.

        ``dedup`` coalesces identical open requests onto the same record (the
        async endpoint's contract); unique keys always create a fresh task so
        the sync endpoint keeps its own result and original error surface.
        """
        owner, actor, reg_owner, reg_actor = self._principal_ids(principal)
        digest = canonical_preflight_plan_digest(req)
        if dedup:
            # TaskRegistry scopes idempotency by owner, but also requires the
            # original actor to match. Different actors must not coalesce.
            dedup_key = f"preflight:{reg_actor}:{digest}:{int(bool(elevated))}"
        else:
            dedup_key = f"preflight-once:{uuid.uuid4().hex}"
        task_id = f"pf-{uuid.uuid4().hex[:16]}"
        registry = self._registry()
        record, created = registry.register(
            "automation_preflight",
            task_id=task_id,
            owner_id=reg_owner,
            actor_id=reg_actor,
            key=dedup_key,
            payload={"plan_digest": digest},
        )
        if not created:
            if not record.terminal:
                # An identical task is already open; new callers subscribe to it
                # by polling instead of starting a competing execution.
                return record, None
            # Previous terminal run for this exact request finished; issue a fresh unique task key.
            record, _ = registry.register(
                "automation_preflight",
                task_id=task_id,
                owner_id=reg_owner,
                actor_id=reg_actor,
                key=f"{dedup_key}:{uuid.uuid4().hex[:8]}",
                payload={"plan_digest": digest},
            )
        attempt = _PreflightAttempt(
            service=service,
            req=req,
            principal=principal,
            elevated=elevated,
            refresh=refresh,
            registry=registry,
            task_id=record.task_id,
            execution=record.execution,
            reg_owner=reg_owner,
            owner=owner,
            actor=actor,
        )
        future = self._get_executor().submit(self._run_preflight_task, attempt)
        return record, future

    def _run_preflight_task(self, attempt: _PreflightAttempt) -> dict[str, Any]:
        """Pool-side wrapper around the shared core.

        Every outcome is recorded durably before the exception propagates, so
        the sync endpoint keeps the original typed error surface for its HTTP
        status mapping while the task record stays authoritative.
        """
        registry, task_id = attempt.registry, attempt.task_id
        try:
            return self._execute_preflight_core(attempt)
        except BaseException as exc:
            api_error = exc.to_api_error() if isinstance(exc, AutomationCapabilityError) else exc
            error_info = api_error.task_failure() if isinstance(api_error, ApiError) else None
            message = str(api_error)
            self._store_task_result(task_id, attempt.reg_owner, "", {}, error=message)
            self._finish_cancelled_or_failed(
                registry,
                task_id,
                reg_owner=attempt.reg_owner,
                execution=attempt.execution,
                cancelled=_is_task_cancelled(
                    registry, task_id, owner_id=attempt.reg_owner,
                    local_flag=self._peek_cancel_flag(task_id),
                ),
                error=message,
                error_info=error_info,
            )
            raise
        finally:
            with self._lock:
                self._cancel_flags.pop(task_id, None)

    def _ensure_execution_authority(self, attempt: _PreflightAttempt, flag: threading.Event) -> None:
        """Gate every side effect on durable cancellation and a live execution generation.

        A refused renewal fails the task closed instead of letting a disowned
        execution commit. Long SSH probes use the shared lease heartbeat.
        """
        if _is_task_cancelled(
            attempt.registry, attempt.task_id, owner_id=attempt.reg_owner, local_flag=flag,
        ):
            raise PreflightCancelledError("预检已取消")
        if not attempt.registry.refresh_lease(
            attempt.task_id, owner_id=attempt.reg_owner, execution=attempt.execution,
        ):
            raise TaskRegistryError(
                f"preflight task {attempt.task_id} execution authority is gone"
            )

    async def _resolve_patch_under_lease(
        self, attempt: _PreflightAttempt, flag: threading.Event,
    ) -> dict[str, Any] | None:
        registry = attempt.registry
        async with TaskLeaseScope(
            lambda: registry.refresh_lease(
                attempt.task_id, owner_id=attempt.reg_owner, execution=attempt.execution,
            ),
            interval=LEASE_TTL.total_seconds() / 3,
        ) as lease:
            return await resolve_run_patch_identity(
                attempt.req,
                attempt.owner,
                refresh=attempt.refresh,
                cancel_check=lambda: lease.lost or _is_task_cancelled(
                    registry, attempt.task_id, owner_id=attempt.reg_owner, local_flag=flag,
                ),
            )

    def _execute_preflight_core(self, attempt: _PreflightAttempt) -> dict[str, Any]:
        """The single preflight pipeline shared by both endpoint styles.

        Order: validate → service probe → patch identity resolution → enrich →
        publish gate. Cancellation is checked around each externally visible
        step, and the receipt is only allowed to survive when the terminal
        registry write still belongs to this execution generation.
        """
        registry = attempt.registry
        flag = self._cancel_flag(attempt.task_id)
        reporter = TaskStageReporter(
            registry, attempt.task_id, attempt.reg_owner, attempt.execution,
            PREFLIGHT_STAGES, lambda: self._ensure_execution_authority(attempt, flag),
        )
        reporter.enter("validation")
        data = attempt.service.preflight(
            attempt.req, principal=attempt.principal, elevated=attempt.elevated,
            report_stage=reporter.enter,
            check_execution=reporter.check,
        )
        build = (attempt.req.get("test_plan") or {}).get("build") or {}
        reporter.enter("patch", skipped="gerrit_patch" not in build)
        resolution = asyncio.run(self._resolve_patch_under_lease(attempt, flag))
        reporter.enter("receipt")
        self._enrich_patch_data(data, resolution)
        receipt_id, expires_at = self.issue_receipt(
            attempt.req,
            owner_id=attempt.owner,
            actor_id=attempt.actor,
            elevated=attempt.elevated,
            patch_resolution=resolution,
            data=data,
        )
        try:
            # Double gate before publication: a cancel or a lost generation
            # between issuing and committing must never leave a reusable
            # receipt behind.
            self._ensure_execution_authority(attempt, flag)
            data["preflight_task_id"] = attempt.task_id
            data["preflight_receipt_id"] = receipt_id
            data["preflight_receipt_expires_at"] = expires_at
            self._store_task_result(attempt.task_id, attempt.reg_owner, receipt_id, data)
            registry.update(
                attempt.task_id,
                status="completed",
                progress=100,
                result={"receipt_id": receipt_id, "ready": bool(data.get("ready"))},
                detail={"receipt_id": receipt_id},
                owner_id=attempt.reg_owner,
                execution=attempt.execution,
            )
        except BaseException:
            self._rollback_published_receipt(receipt_id, attempt.task_id, attempt.reg_owner)
            raise
        return data

    def _rollback_published_receipt(self, receipt_id: str, task_id: str, reg_owner: str) -> None:
        """Delete a receipt whose terminal write was rejected as late or cancelled."""
        with suppress(Exception):
            self.delete_receipt(receipt_id)
        with suppress(Exception):
            self._delete_task_result(task_id, reg_owner)

    async def run_sync_preflight(
        self,
        service: Any,
        req: dict[str, Any],
        *,
        principal: Any,
        elevated: bool,
        refresh: bool = False,
    ) -> dict[str, Any]:
        """Sync-compatible endpoint on the same durable task path.

        A unique task record is created and executed by the shared core; the
        original typed exceptions cross back so ``/runs/preflight`` keeps its
        status-code contract (409 for cancelled/failed, Gerrit/capability
        errors as before).
        """
        _record, future = self._start_preflight_task(
            service, req, principal=principal, elevated=elevated,
            refresh=refresh, dedup=False,
        )
        if future is None:  # pragma: no cover - unique keys always register fresh
            raise TaskRegistryError("sync preflight task registration unexpectedly coalesced")
        return await asyncio.wrap_future(future)

    def submit_preflight_task(
        self,
        service: Any,
        req: dict[str, Any],
        *,
        principal: Any,
        elevated: bool,
        refresh: bool = False,
    ) -> dict[str, Any]:
        _owner, _actor, reg_owner, _reg_actor = self._principal_ids(principal)
        record, _future = self._start_preflight_task(
            service, req, principal=principal, elevated=elevated,
            refresh=refresh, dedup=not refresh and not _has_runtime_password(req),
        )
        return self.get_preflight_task(record.task_id, owner_id=reg_owner) or self._serialize_task(
            record, owner_id=reg_owner,
        )

    # ------------------------------------------------------------------ store

    def _store_task_result(
        self, task_id: str, owner_id: str, receipt_id: str, data: dict[str, Any], error: str = "",
    ) -> None:
        with self._open_db() as conn, sqlite_transaction(conn):
            conn.execute(
                """
                INSERT INTO preflight_task_results
                    (task_id, owner_id, receipt_id, data_json, error, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    receipt_id = excluded.receipt_id,
                    data_json = excluded.data_json,
                    error = excluded.error,
                    updated_at = excluded.updated_at
                """,
                (
                    task_id,
                    owner_id,
                    receipt_id,
                    json.dumps(data, ensure_ascii=False, separators=(",", ":")),
                    str(error or ""),
                    utc_iso(utc_now()),
                ),
            )

    def _delete_task_result(self, task_id: str, owner_id: str) -> None:
        with self._open_db() as conn, sqlite_transaction(conn):
            conn.execute(
                "DELETE FROM preflight_task_results WHERE task_id = ? AND owner_id = ?",
                (task_id, owner_id),
            )

    # -------------------------------------------------------------- lifecycle

    def get_preflight_task(self, task_id: str, *, owner_id: str) -> dict[str, Any] | None:
        reg_owner = owner_id or "anonymous"
        registry = self._registry()
        registry.reconcile_interrupted(kind="automation_preflight")
        record = registry.get(task_id, owner_id=reg_owner)
        if record is None or record.kind != "automation_preflight":
            return None
        return self._serialize_task(record, owner_id=reg_owner)

    def cancel_preflight_task(self, task_id: str, *, owner_id: str) -> dict[str, Any] | None:
        reg_owner = owner_id or "anonymous"
        registry = self._registry()
        record = registry.get(task_id, owner_id=reg_owner)
        if record is None or record.kind != "automation_preflight":
            return None
        if record.terminal:
            return self._serialize_task(record, owner_id=reg_owner)
        # Persist the cancellation first. Never create a process-local flag
        # for an already finished task or a task owned by another process.
        try:
            updated = registry.cancel(task_id, owner_id=reg_owner)
        except TaskRegistryError:
            updated = registry.get(task_id, owner_id=reg_owner)
            if updated is None or not updated.terminal:
                raise
        flag = self._peek_cancel_flag(task_id)
        if flag is not None and updated.phase in {TaskPhase.STOPPING, TaskPhase.CANCELLED}:
            flag.set()
        return self._serialize_task(updated, owner_id=reg_owner)

    def _serialize_task(self, record: TaskRecord, *, owner_id: str) -> dict[str, Any]:
        payload = record.as_dict()
        events = self._registry().events(record.task_id, owner_id=owner_id)
        payload.update(task_stage_snapshot(record, events, PREFLIGHT_STAGES))
        with self._open_db() as conn:
            row = conn.execute(
                "SELECT receipt_id, data_json, error FROM preflight_task_results WHERE task_id = ? AND owner_id = ?",
                (record.task_id, owner_id),
            ).fetchone()
        if row is not None:
            receipt_id, data_json, err = row
            # Result storage precedes the fenced terminal registry write.
            # Do not expose an issued receipt until that write succeeds.
            payload["receipt_id"] = receipt_id if record.phase is TaskPhase.SUCCEEDED else ""
            payload["error"] = err or payload.get("error", "")
            if record.phase is TaskPhase.SUCCEEDED:
                try:
                    parsed = json.loads(data_json) if data_json else None
                except (TypeError, ValueError):
                    parsed = None
                if isinstance(parsed, dict) and parsed:
                    payload["result"] = parsed
        return payload


preflight_coordinator = PreflightCoordinator()
