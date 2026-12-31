from __future__ import annotations

from uuid import NAMESPACE_URL, uuid5

from fastapi import APIRouter, Depends, Header, Query, Request

from features.auth import (
    CurrentUser,
    authentication_required,
    ensure_agent_device_allowed,
    ensure_agent_worker_allowed,
    get_authenticated_user,
    principal_actor_id,
    require_authenticated_user,
    require_permission_when_auth_required,
    require_resource_owner_when_auth_required,
)
from features.users import owner_id_from_request
from foundation.net.remote_execution import (
    begin_remote_execution,
    load_remote_execution,
    public_remote_execution,
    request_remote_stop,
)
from foundation.security.redaction import redact_sensitive_text
from foundation.task_runtime.job_env import filter_job_env
from foundation.web.assistant_tools import assistant_tool
from foundation.web.error_model import ApiError

from ..api import _authenticate, _require_cluster_enabled, service
from ..models import ClusterJobCreate, JobEventBatch
from ..state_machine import InvalidJobTransitionError
from .execution_spec import (
    build_argv_from_spec,
    build_default_argv,
    canonicalize_execution_spec,
)
from .requests import request_fingerprint


router = APIRouter()


def _request_owner_id(request: Request) -> str:
    """Resource-owner id for new Cluster Jobs (ADR 0010).

    Agent tokens create jobs owned by their enrolling ACCOUNT, never the
    synthetic ``agent:<token_id>``; token rotation then keeps the job
    visible and cancellable for the same account.
    """
    return owner_id_from_request(request)


def _request_owner_username(request: Request) -> str:
    user = get_authenticated_user(request)
    if user:
        return user.username
    if authentication_required():
        return require_authenticated_user(request).username
    return ""


def _require_job_access(request: Request, job: dict) -> None:
    # Agent principals must hold jobs.read even for single-job
    # reads; ownership filtering below stays unchanged.
    from features.auth import require_agent_scope

    user = get_authenticated_user(request)
    if user is not None:
        require_agent_scope("jobs.read")(request)
    if user is None:
        if authentication_required():
            require_authenticated_user(request)
        return
    # ADR 0010: ownership compares the resource-owner ACCOUNT, so an agent
    # token can access jobs owned by its enrolling account.
    if (
        user.role != "admin"
        and str(job.get("owner_id") or "") != user.resource_owner_id
    ):
        raise ApiError.not_found("job not found")


def _job_response(job: dict) -> dict:
    """Add a user-facing client identity while preserving access ownership."""
    from features.users import resolve_client_display_id

    item = dict(job or {})
    item["client_display_id"] = resolve_client_display_id(
        str(item.get("owner_id") or "")
    )
    return item


def _mask_serial(serial: str) -> str:
    """Mask a device serial for cross-owner monitoring.

    跨用户监控只需回答"谁在占哪个设备"，完整序列号属于设备敏感标识；
    保留前后缀便于口头比对（如 ``RK3576GMS****23``），中间折叠。
    """
    value = str(serial or "").strip()
    if not value:
        return ""
    if len(value) <= 6:
        return f"{value[:min(2, len(value) - 1)]}****"
    prefix_length = min(9, len(value) - 4)
    return f"{value[:prefix_length]}****{value[-2:]}"


def _job_monitor_response(job: dict) -> dict:
    """Return the non-sensitive fields needed for cross-owner active monitoring."""
    item = _job_response(job)
    return {
        "id": item.get("id", ""),
        "client_display_id": item.get("client_display_id", ""),
        "source_type": item.get("source_type", ""),
        "assigned_worker_id": item.get("assigned_worker_id", ""),
        "suite_key": item.get("suite_key", ""),
        "status": item.get("status", ""),
        "created_at": item.get("created_at", ""),
        "started_at": item.get("started_at", ""),
        "updated_at": item.get("updated_at", ""),
        "leases": [
            {
                "device_id": f"{lease.get('worker_id', '')}:{_mask_serial(str(lease.get('serial') or ''))}",
                "worker_id": lease.get("worker_id", ""),
                "serial": _mask_serial(str(lease.get("serial") or "")),
                "status": lease.get("status", ""),
            }
            for lease in item.get("leases") or []
        ],
        "monitor_only": True,
    }


@router.post("/jobs")
def create_job(
    body: ClusterJobCreate,
    request: Request,
    _actor: CurrentUser | None = Depends(
        require_permission_when_auth_required("tests.execute")
    ),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    repository = service().repository
    owner_id = _request_owner_id(request)
    fingerprint = request_fingerprint(body.model_dump(exclude={"owner_id"}))
    try:
        with repository.job_request_guard(owner_id, idempotency_key):
            if idempotency_key is not None:
                existing = repository.find_job_request(owner_id, idempotency_key, fingerprint)
                if existing is not None:
                    return _replay_job_request(request, existing)
            return _create_job(body, request, {
                "_idempotency_key": idempotency_key, "_request_hash": fingerprint,
            })
    except ApiError as exc:
        return exc.to_response()


def _replay_job_request(request: Request, job: dict) -> dict:
    ensure_agent_worker_allowed(request, job["assigned_worker_id"])
    data = job.get("request") or {}
    for device_id in data.get("devices") or []:
        ensure_agent_device_allowed(request, device_id)
        prefix = f"{job['assigned_worker_id']}:"
        if device_id.startswith(prefix):
            ensure_agent_device_allowed(request, device_id[len(prefix):])
    repository = service().repository
    command = repository.replay_job_command(job)
    return {
        "success": True, "job": _job_response(repository.get_job(job["id"]) or job),
        "command": command,
    }


def _resolve_job_placement(data: dict) -> None:
    from features.devices import test_transport_requirement

    spec = data.get("execution_spec") or {}
    requested_path = str(spec.get("suite_path") or data.get("suite_path") or "")
    if spec and data.get("suite_path") and data["suite_path"] != requested_path:
        raise ApiError.conflict("execution_spec suite_path does not match the job suite_path")
    requested_devices = data["devices"] or spec.get("devices") or []
    # Derive transport requirements before assigning a Worker. The placeholder
    # is used only to classify the spec; actual argv is rebuilt after binding.
    planned_argv = build_argv_from_spec({**spec, "devices": ["selected-device"]}) if spec else []
    policy = test_transport_requirement(planned_argv, data.get("env") or {})
    try:
        data["worker_id"], selected = service().select_worker(
            data["suite_key"], data["device_count"], require_agent=True,
            requested_devices=requested_devices,
            worker_id=None if data["worker_id"] == "auto" else data["worker_id"],
            suite_path=requested_path,
            allowed_transports=set(policy["allowed_transports"]),
        )
    except ValueError as exc:
        raise ApiError.conflict(
            str(exc), next_actions=[{"action": "Check Worker admission, suite and device transport"}],
        ) from exc
    # Preserve explicit serial/qualified-ID ACL semantics; automatic choices
    # are persisted as concrete inventory IDs for subsequent receipt replays.
    data["devices"] = requested_devices or selected


def _create_job(body: ClusterJobCreate, request: Request, receipt: dict):
    # argv 是服务端从 execution_spec 派生的数据，不是浏览器可提交的输入；
    # 接受 raw argv 会让 ExecutionSpec 校验（test_type/suite/设备绑定）被绕过。
    if body.argv:
        raise ApiError.malformed_request(
            "raw argv is not accepted from browsers; supply execution_spec",
            next_actions=({"action": "Submit structured execution_spec instead of raw argv"},),
        )
    local_worker_id = service().config.local_worker_id
    _require_cluster_enabled(
        remote=body.worker_id not in {"auto", local_worker_id}
    )
    if (
        body.worker_id == local_worker_id
        and not service().has_command_agent(local_worker_id)
    ):
        raise ApiError.dependency_unavailable("local Worker Agent is offline")
    data = {**body.model_dump(), **receipt}
    data["trace_id"] = str(getattr(request.state, "trace_id", "") or "")
    # job env 到达 Worker 后会进入 Bash 启动环境，未列入白名单的键
    # （BASH_ENV/ENV/SHELLOPTS/解释器搜索路径等）可扩大 Worker OS 执行能力，
    # 必须在入队前拒绝，而不是等到 Worker 端静默丢弃。
    allowed_env, rejected_env_keys = filter_job_env(data.get("env"))
    if rejected_env_keys:
        raise ApiError.malformed_request(
            "env contains keys outside the job allowlist: "
            + ", ".join(sorted(rejected_env_keys)),
            next_actions=({"action": "Remove disallowed environment variables from env"},),
        )
    data["env"] = allowed_env
    # 所有者必须取自认证账户，不接受浏览器传入值。
    data["owner_id"] = _request_owner_id(request)
    # The acting principal is authenticated by the route, never inferred from the owner.
    data["actor_id"] = principal_actor_id(request)
    data["owner_username"] = _request_owner_username(request)
    _resolve_job_placement(data)
    # Agent Token 的 Worker/设备 ACL 在最终身份解析完成后统一授权，
    # 覆盖显式 worker、auto 调度与默认 Worker 三条路径。
    from features.auth import ensure_agent_device_allowed, ensure_agent_worker_allowed

    ensure_agent_worker_allowed(request, data["worker_id"])
    worker_prefix = f"{data['worker_id']}:"
    for device_id in data["devices"]:
        ensure_agent_device_allowed(request, device_id)
        serial = str(device_id or "")
        # 设备既可能按裸序列号、也可能按 "worker:serial" 提交；两种形态
        # 都要落在 ACL 内，避免换一种写法绕过设备白名单。
        if serial.startswith(worker_prefix):
            ensure_agent_device_allowed(request, serial[len(worker_prefix):])
    spec = data.get("execution_spec")
    if spec and spec.get("test_type"):
        requested_path = str(spec.get("suite_path") or "")
        if data.get("suite_path") and data["suite_path"] != requested_path:
            raise ApiError.conflict(
                "execution_spec suite_path does not match the job suite_path",
            )
        suites = [
            item
            for item in service().repository.list_suites(data["worker_id"])
            if item["tools_path"] == requested_path and item["available"]
        ]
        if data.get("suite_key"):
            suites = [
                item for item in suites if item["suite_key"] == data["suite_key"]
            ]
        if not suites:
            raise ApiError.conflict(
                "suite is not available on worker",
                next_actions=({"action": "Refresh Worker suites or choose an available suite"},),
            )
        selected_suite = suites[0]
        data["suite_path"] = selected_suite["tools_path"]
        data["suite_key"] = selected_suite["suite_key"]
        data["execution_spec"] = canonicalize_execution_spec(
            spec,
            suite_path=data["suite_path"],
            suite_type=selected_suite["suite_type"],
            devices=data["devices"],
            worker_id=data["worker_id"],
        )
        data["argv"] = build_argv_from_spec(data["execution_spec"])
        if (data['execution_spec'].get('preparations') or data['execution_spec'].get('shard_count')) and not (
            (service().repository.get_worker(data['worker_id']) or {}).get('capabilities') or {}
        ).get('execution_options_v1'):
            raise ApiError.conflict('Update the Worker Agent before using preparations or explicit sharding')
    else:
        (
            data["argv"],
            data["suite_path"],
            data["suite_key"],
        ) = build_default_argv(
            suite_path=data["suite_path"],
            suite_key=data["suite_key"],
            worker_id=data["worker_id"],
            local_worker_id=local_worker_id,
            available_suites=service().repository.list_suites(data["worker_id"]),
        )
    from features.devices import incompatible_test_devices

    inventory = {
        str(item.get("serial") or ""): item
        for item in service().repository.list_devices(data["worker_id"])
    }
    selected_inventory = []
    for device_id in data["devices"]:
        serial = str(device_id or "")
        prefix = f"{data['worker_id']}:"
        if serial.startswith(prefix):
            serial = serial[len(prefix):]
        if serial in inventory:
            selected_inventory.append(inventory[serial])
    incompatible, policy = incompatible_test_devices(
        selected_inventory,
        data["argv"],
        data.get("env") or {},
    )
    if incompatible:
        raise ApiError.conflict(
            f"所选测试需要真实USB/Fastboot通道，不能使用ADB Proxy设备: "
            f"{', '.join(incompatible)}；请改用USB/IP或在设备来源Worker本地执行。"
            f"原因：{policy['reason']}",
            next_actions=({"action": "Switch the selected devices to USB/IP or schedule on the source Worker"},),
        )
    try:
        job = service().repository.create_job_with_leases(data)
        request.state.device_lease_tokens = [
            {
                "lease_id": lease["id"],
                "device_id": lease["device_id"],
                "generation": lease["generation"],
                "attempt_id": lease["attempt_id"],
                "owner_id": data["owner_id"],
            }
            for lease in job.get("leases") or []
            if lease.get("status") == "active"
        ]
        # On command dispatch failure, fail the job and release its claims for retry.
        try:
            command = service().repository.dispatch_job_start_command(
                job,
                argv=data["argv"],
                execution_spec=data.get("execution_spec"),
                env=data["env"],
                devices=data["devices"],
            )
        except Exception as dispatch_exc:
            compensated = service().repository.compensate_failed_dispatch(
                job["id"], dispatch_exc, attempt_id=job["current_attempt_id"]
            )
            raise ApiError.dependency_unavailable(
                "任务派发失败，任务已置为失败" if compensated else
                "任务已创建，派发结果待确认；设备锁已保留，请查看原任务状态",
                details={"job_id": job["id"], "dispatch_uncertain": not compensated},
                next_actions=[{"action": "查看原任务状态；重试提交时沿用原 Idempotency-Key",
                               "path": f"/api/cluster/jobs/{job['id']}"}],
            ) from dispatch_exc
        return {
            "success": True,
            "job": _job_response(service().repository.get_job(job["id"]) or {}),
            "command": command,
        }
    except ValueError as exc:
        raise ApiError.conflict(str(exc)) from exc


@router.get("/jobs")
def list_jobs(
    request: Request,
    limit: int = Query(default=100, ge=1, le=500),
    include_active: bool = Query(default=False),
):
    # Enforce the jobs.read scope for agent principals (human
    # roles carry jobs.read via ROLE_PERMISSIONS; dev-mode anonymous passes).
    from features.auth import require_agent_scope

    user = get_authenticated_user(request)
    if user is not None:
        require_agent_scope("jobs.read")(request)
    elif authentication_required():
        user = require_authenticated_user(request)
    # ADR 0010: list filtering uses the resource-owner ACCOUNT partition.
    owner_id = user.resource_owner_id if user and user.role != "admin" else ""
    can_monitor_cross_owner = bool(
        user and user.role in {"device_operator", "admin"}
    )
    jobs = service().repository.list_jobs(
        limit,
        owner_id=owner_id,
        include_active=include_active and can_monitor_cross_owner,
    )
    return {
        "success": True,
        "jobs": [
            (
                _job_monitor_response(item)
                if owner_id and str(item.get("owner_id") or "") != owner_id
                else _job_response(item)
            )
            for item in jobs
        ],
    }


@router.get("/jobs/{job_id}")
def get_job(job_id: str, request: Request):
    job = service().repository.get_job(job_id)
    if not job:
        raise ApiError.not_found("job not found")
    _require_job_access(request, job)
    return {"success": True, "job": _job_response(job)}


@router.delete("/jobs/{job_id}")
def delete_job(job_id: str, request: Request):
    job = service().repository.get_job(job_id)
    if not job:
        raise ApiError.not_found("job not found")
    _require_job_access(request, job)
    # History deletion is a mutation, not a jobs.read capability.
    if get_authenticated_user(request) is not None:
        from features.auth import require_agent_scope

        require_agent_scope("tests.cancel")(request)
    if job["status"] not in {"completed", "failed", "cancelled"}:
        raise ApiError.conflict(
            "only completed history can be deleted",
            next_actions=({"action": "Cancel or wait for the job to reach a terminal state before deleting"},),
        )
    if not service().repository.delete_job(job_id):
        raise ApiError.conflict("job could not be deleted")
    return {"success": True, "deleted": job_id}


@router.post("/jobs/{job_id}/events")
def add_job_events(
    job_id: str,
    body: JobEventBatch,
    worker_id: str = Header(alias="X-GMS-Worker-ID"),
    authorization: str | None = Header(default=None),
    worker_session: str = Header(default="", alias="X-GMS-Worker-Session"),
    worker_generation: int = Header(default=0, alias="X-GMS-Worker-Generation"),
):
    _authenticate(worker_id, authorization)
    from ..commands_api import _require_worker_session

    _require_worker_session(worker_id, worker_session, worker_generation)
    job = service().repository.get_job(job_id)
    if (
        not job
        or job["assigned_worker_id"] != worker_id
        or job["current_attempt_id"] != body.attempt_id
    ):
        raise ApiError.not_found("job attempt not found for worker")
    inserted = service().repository.add_events(
        job_id,
        body.attempt_id,
        [item.model_dump() for item in body.events],
        expected_generation=worker_generation,
        worker_id=worker_id,
    )
    return {"success": True, "inserted": inserted}


@router.get("/jobs/{job_id}/events")
def list_job_events(
    job_id: str,
    request: Request,
    after: int = Query(default=-1),
    limit: int = Query(default=500, ge=0, le=2000),
):
    job = service().repository.get_job(job_id)
    if not job:
        raise ApiError.not_found("job not found")
    _require_job_access(request, job)
    return {
        "success": True,
        "events": service().repository.list_events(job_id, after, limit),
    }


@router.get("/jobs/{job_id}/logs/slice")
@assistant_tool(
    name="cluster_job_logs_slice",
    category="cluster",
    description="分页或按关键字切片检索运行中或已结束集群任务（Tradefed/Mobly）的实时日志",
    keywords=["集群日志切片", "任务日志检索", "实时日志分页", "job logs slice", "Mobly日志"],
    response_type="detail",
    executor_module="features.cluster.jobs.api",
)
def slice_job_logs(
    job_id: str,
    request: Request,
    offset: int = Query(default=0, ge=0, description="匹配日志行起始偏移量"),
    limit: int = Query(default=120, ge=1, le=200, description="单页返回最大行数（上限 200）"),
    query: str = Query(default="", max_length=256, description="可选关键字过滤（忽略大小写）"),
    tail: bool = Query(default=False, description="是否从末尾截取最近匹配行"),
):
    job = service().repository.get_job(job_id)
    if not job:
        raise ApiError.not_found("job not found")
    _require_job_access(request, job)
    sliced = service().repository.slice_job_logs(
        job_id,
        offset=offset,
        limit=limit,
        query=query,
        tail=tail,
    )
    sliced["entries"] = [
        {
            **item,
            "message": redact_sensitive_text(str(item.get("message") or ""))[:400],
        }
        for item in sliced.get("entries") or ()
    ]
    return {"success": True, **sliced}


def _require_job_cancel_access(request: Request, job: dict) -> None:
    require_resource_owner_when_auth_required(
        request,
        job.get("owner_id"),
        not_found_detail="job not found",
    )


@router.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: str, request: Request):
    repository = service().repository
    job = repository.get_job(job_id)
    if not job:
        raise ApiError.not_found("job not found")
    _require_job_cancel_access(request, job)
    require_permission_when_auth_required("tests.cancel")(request)
    request.state.device_lease_tokens = [
        {
            "lease_id": lease["id"],
            "device_id": lease["device_id"],
            "generation": lease["generation"],
            "attempt_id": lease["attempt_id"],
            "owner_id": job["owner_id"],
        }
        for lease in job.get("leases") or []
        if lease.get("status") in {"active", "orphaned"}
    ]
    if job["status"] in {"completed", "failed", "cancelled"}:
        return {"success": True, "job": job, "already_terminal": True}
    operation_id = f"{job['current_attempt_id']}:stop_test"
    while previous := repository.get_command_by_operation(job["assigned_worker_id"], operation_id):
        if previous["status"] not in {"failed", "cancelled"}:
            break
        operation_id = f"{job['current_attempt_id']}:stop_test:{previous['id']}"
    if previous:
        command = previous
    else:
        attempt = job.get("attempt") or {}
        tokens = request.state.device_lease_tokens
        primary_lease = tokens[0] if tokens else {}
        # The command and its receipt share the attempt's idempotency key.
        execution_id = uuid5(NAMESPACE_URL, f"gms-cluster-stop:{job_id}:{operation_id}").hex
        receipt = load_remote_execution(execution_id)
        if receipt is None:
            receipt = begin_remote_execution(
                "cluster_job_stop", execution_id=execution_id,
                claim_id=str(primary_lease.get("lease_id") or ""),
                claim_generation=primary_lease.get("generation"),
                task_id=job_id,
                task_generation=attempt.get("attempt_number"),
                source_id=f"job:{job_id}",
            )
        request_remote_stop(receipt)
        command = repository.create_command({
            "worker_id": job["assigned_worker_id"],
            "command_type": "stop_test",
            "actor_id": principal_actor_id(request),
            "job_id": job_id,
            "attempt_id": job["current_attempt_id"],
            "operation_id": operation_id,
            "payload": {
                "worker_job_id": attempt.get("worker_job_id") or f"wj-{job_id}",
                "trace_id": job.get("trace_id", ""),
                "remote_execution_id": execution_id,
                "stop_requested": True,
                "lease_tokens": [{k: v for k, v in token.items() if k != "owner_id"} for token in tokens],
            },
        })
    execution_id = str((command.get("payload") or {}).get("remote_execution_id") or "")
    receipt = load_remote_execution(execution_id) if execution_id else None
    stop_fields = public_remote_execution(receipt) if receipt is not None else {
        "stop_requested": True, "remote_confirmation": "unconfirmed",
        **({"execution_id": execution_id} if execution_id else {}),
    }
    # 与终态判定（上方 already_terminal 检查）存在竞态：Worker 可能恰在
    # 此间隙把任务转入 completed/failed。transition_job 会按状态机拒绝
    # 该过渡；此时返回刷新后的终态任务（幂等取消语义）而不是 500。
    try:
        repository.transition_job(
            job_id,
            "stopping",
            source="api",
            message="Cancellation requested",
            operation_id=command.get("operation_id", command["id"]),
            worker_id=job["assigned_worker_id"],
            payload={"command_id": command["id"], **stop_fields},
        )
    except InvalidJobTransitionError:
        refreshed = repository.get_job(job_id)
        terminal = {"completed", "failed", "cancelled"}
        if refreshed is None or refreshed["status"] not in terminal:
            raise
        return {"success": True, "job": refreshed, "already_terminal": True}
    return {
        "success": True,
        "job": repository.get_job(job_id),
        "command": command,
        **stop_fields,
    }
