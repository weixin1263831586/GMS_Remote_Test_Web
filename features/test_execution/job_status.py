"""Read browser-safe status and logs from owner-scoped durable jobs."""

from __future__ import annotations

import re

from foundation.ports import cluster as cluster_port
from foundation.task_runtime.lifecycle import is_terminal
from foundation.web.error_model import ApiError


MODULE_LOG_PATTERNS = (
    re.compile(r"\b(?:CTS|VTS|GTS|STS|Tradefed|TradeFed|Compatibility Console|Invocation)\b"),
    re.compile(r"\b(?:ModuleListener|PrettyTestEventLogger|TestRunner|TestInvocation|ITestInvocationListener)\b"),
    re.compile(r"\b(?:testRunStarted|testRunEnded|testStarted|testEnded|testFailed|testIgnored|IGNORED|ASSUMPTION_FAILURE)\b"),
    re.compile(r"\b(?:PASSED|FAILED)\b"),
    re.compile(r"\[[0-9]+/[0-9]+\]\s+\S+\s+\S+#\S+"),
)


def _service():
    try:
        return cluster_port.get_cluster_service()
    except (RuntimeError, AttributeError):
        return None


def _owned_active_jobs(service, owner_id: str) -> list[dict]:
    if service is None or not owner_id:
        return []
    return [
        job for job in cluster_port.active_jobs(service, owner_id)
        if job.get("owner_id") == owner_id and job.get("status") in cluster_port.ACTIVE_JOB_STATUSES
    ]


def _owned_job(service, owner_id: str, job_id: str, worker_id: str = ""):
    job = cluster_port.job_record(service, job_id) if service is not None and owner_id else None
    if job and job.get("owner_id") == owner_id and (
        not worker_id or job.get("assigned_worker_id") == worker_id
    ):
        return job
    return None


def find_test_log_job(owner_id: str, job_id: str = ""):
    service = _service()
    if job_id:
        return _owned_job(service, owner_id, job_id)
    return next(iter(_owned_active_jobs(service, owner_id)), None)


def _public_jobs(jobs: list[dict]) -> list[dict]:
    return [
        {
            "id": job["id"],
            "status": job.get("status", ""),
            "worker_id": job.get("assigned_worker_id", ""),
            "attempt_id": job.get("current_attempt_id", ""),
            "automation_run_id": (job.get("request") or {}).get("automation_run_id", ""),
            "suite_key": job.get("suite_key", ""),
            "devices": [
                lease.get("device_id", "")
                for lease in (job.get("leases") or [])
                if lease.get("status") in {"active", "orphaned"}
            ],
            "created_at": job.get("created_at", ""),
            "updated_at": job.get("updated_at", ""),
        }
        for job in jobs
    ]


def _infer_log_source(message: str, source: object = None) -> str:
    if isinstance(source, str) and source in {"system", "module"}:
        return source
    return "module" if any(pattern.search(message) for pattern in MODULE_LOG_PATTERNS) else "system"


def read_test_status(
    owner_id: str, *, job_id: str = "", worker_id: str = "", include_logs: bool = True,
    offset: int = 0, limit: int = 1000, tail: bool = False,
) -> dict:
    service = _service()
    active = _owned_active_jobs(service, owner_id)
    requested_worker_id = worker_id
    if worker_id == "local":
        worker_id = cluster_port.get_local_worker_id()
    if job_id:
        job = _owned_job(service, owner_id, job_id, worker_id)
        if job is None:
            raise ApiError.not_found("Test job not found")
    else:
        job = next((item for item in active if not worker_id or item.get("assigned_worker_id") == worker_id), None)
    public_jobs = _public_jobs(active)
    terminal = bool(job and is_terminal("cluster_job", job.get("status", "")))
    count, events = cluster_port.job_log_snapshot(
        service, job["id"], offset=offset, limit=limit if include_logs else 0, tail=tail,
    ) if job else (0, [])
    result = {
        "running": bool(active),
        "devices": list(dict.fromkeys(
            device for active_job in public_jobs for device in active_job["devices"] if device
        )),
        "test_outcome": job.get("status", "") if terminal else "",
        "report_timestamp": f"cluster-{job['id']}" if job and job.get("status") == "completed" else "",
        "active_jobs": public_jobs,
        "log_count": count,
        "log_scope": {
            "kind": "job" if job else "local",
            "job_id": job["id"] if job else "",
            "worker_id": (job.get("assigned_worker_id") or "") if job else worker_id,
        },
    }
    if requested_worker_id:
        result["log_scope"].update(
            requested_worker_id=requested_worker_id,
            relevant=bool(job) or worker_id == cluster_port.get_local_worker_id(),
        )
    if include_logs:
        result["logs"] = [
            {
                "t": event["created_at"],
                "msg": event["message"],
                "type": event["level"],
                "source": _infer_log_source(
                    event["message"], "module" if event["source"] in {"stdout", "stderr"} else event["source"],
                ),
            }
            for event in events
        ]
    return result
