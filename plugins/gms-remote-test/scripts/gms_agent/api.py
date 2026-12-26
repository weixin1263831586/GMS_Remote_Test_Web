"""Namespace modules for the gms_agent SDK.

Each module is a thin, typed façade over one Controller domain. They return
the raw API payload (the ``data`` field of the CLI envelope) and raise
:class:`~client.GmsApiError` with CLI-compatible exit codes on failure.
"""
from __future__ import annotations

from typing import Any
from urllib.parse import quote

from .client import GmsClient


def _path_segment(value: str) -> str:
    """Encode one server-ID path segment (job/task/snapshot/operation ids)."""
    return quote(value, safe="")


def _source_window_params(offset: int, limit: int | None, unit: str, expected_sha256: str) -> dict[str, Any]:
    params = {"offset": offset, "unit": unit}
    if limit is not None:
        params["limit"] = limit
    if expected_sha256:
        params["expected_sha256"] = expected_sha256
    return params


class DevicesApi:
    def __init__(self, client: GmsClient):
        self._client = client

    def list(self, force_refresh: bool = False) -> Any:
        query = "?force_refresh=true" if force_refresh else ""
        return self._client.request("GET", f"/devices/list{query}")["data"]

    def info(self, device: str) -> Any:
        return self._client.request("GET", "/devices/info", params={"device": device})["data"]

    def user_locked(self) -> Any:
        return self._client.request("GET", "/devices/user-locked")["data"]


class JobsApi:
    def __init__(self, client: GmsClient):
        self._client = client

    def list(self, limit: int = 100) -> Any:
        if not 1 <= limit <= 500:
            raise ValueError("limit must be 1-500")
        return self._client.request("GET", f"/cluster/jobs?limit={limit}")["data"]

    def status(self, job_id: str) -> Any:
        return self._client.request("GET", f"/cluster/jobs/{_path_segment(job_id)}")["data"]

    def events(self, job_id: str, after: int = -1, limit: int = 500) -> Any:
        if not 1 <= limit <= 2000:
            raise ValueError("limit must be 1-2000")
        return self._client.request(
            "GET", f"/cluster/jobs/{_path_segment(job_id)}/events?after={after}&limit={limit}"
        )["data"]


class TestsApi:
    def __init__(self, client: GmsClient):
        self._client = client

    def start(
        self,
        device: str,
        module: str | None = None,
        case: str | None = None,
        suite: str | None = None,
        test_type: str | None = None,
        retry: str | None = None,
        wait: bool = False,
        max_wait: int | None = None,
        worker_id: str | None = None,
    ) -> Any:
        body: dict[str, Any] = {
            "devices": [device] if device else [],
            "test_module": module or "",
            "test_case": case or "",
        }
        if suite:
            body["test_suite"] = suite
        if test_type:
            body["test_type"] = test_type
        if retry:
            body["retry_dir"] = retry
        if wait:
            body["wait"] = wait
        if max_wait is not None:
            body["max_wait"] = max_wait
        if worker_id:
            body["worker_id"] = worker_id
        return self._client.request("POST", "/test/start", body)["data"]

    def suites(self) -> Any:
        return self._client.request("GET", "/test/suites")["data"]

    def status(self, job_id: str) -> Any:
        return self._client.request("GET", "/test/status", params={"job_id": job_id})["data"]


class ReportsApi:
    def __init__(self, client: GmsClient):
        self._client = client

    def list(self) -> Any:
        return self._client.request("GET", "/reports/list")["data"]


class ApkApi:
    def __init__(self, client: GmsClient):
        self._client = client

    def tasks(self) -> Any:
        return self._client.request("GET", "/apk/tasks")["data"]

    def status(self, task_id: str) -> Any:
        return self._client.request("GET", f"/apk/status/{_path_segment(task_id)}")["data"]

    def manifest(self, task_id: str) -> Any:
        return self._client.request("GET", f"/apk/manifest/{_path_segment(task_id)}")["data"]

    def source_read(self, task_id: str, path: str, *, offset: int = 0, limit: int | None = None,
                    unit: str = "lines", expected_sha256: str = "") -> dict[str, Any]:
        params = _source_window_params(offset, limit, unit, expected_sha256)
        params["path"] = path
        return self._client.request(
            "GET", f"/apk/source-read/{_path_segment(task_id)}", params=params,
        )["data"]


class RedmineApi:
    def __init__(self, client: GmsClient):
        self._client = client

    def issue_fetch(self, issue: str, **params: Any) -> Any:
        return self._client.request(
            "POST", "/redmine-agent/issues/fetch", {"issue": issue, **params}
        )["data"]

    def issue(self, snapshot_id: str) -> Any:
        return self._client.request("GET", f"/redmine-agent/issues/{_path_segment(snapshot_id)}")["data"]

    def journals(self, snapshot_id: str, **params: Any) -> Any:
        return self._client.request(
            "GET",
            f"/redmine-agent/evidence/{_path_segment(snapshot_id)}/journals",
            params=params or None,
        )["data"]


class FirmwareApi:
    def __init__(self, client: GmsClient):
        self._client = client

    def burn_status(self, operation_id: str) -> Any:
        """Read one accepted asynchronous burn from the Controller task record.

        Mirrors ``gms-rt-burn-status <operation_id>`` and mirrors the same
        owner scope: another account's operation is a 404 here too.
        """
        return self._client.request(
            "GET", f"/burn/firmware/{_path_segment(operation_id)}"
        )["data"]


class SdkSourceApi:
    def __init__(self, client: GmsClient):
        self._client = client

    def revision(self, source: str, *, revision: str = "", repo_scope: str = "") -> dict[str, Any]:
        params = {"source": source, "revision": revision}
        if repo_scope:
            params["repo_scope"] = repo_scope
        return self._client.request("GET", "/sdk/revision", params=params)["data"]

    def read(self, result_id: str, *, offset: int = 0, limit: int | None = None,
             unit: str = "lines", expected_sha256: str = "") -> dict[str, Any]:
        params = _source_window_params(offset, limit, unit, expected_sha256)
        params["result_id"] = result_id
        return self._client.request("GET", "/sdk/read", params=params)["data"]


class BuildApi:
    """Remote Android firmware build servers, templates, discovery, and jobs."""

    def __init__(self, client: GmsClient):
        self._client = client

    def servers(self) -> Any:
        return self._client.request("GET", "/build/servers")["data"]

    def templates(self, enabled_only: bool = False) -> Any:
        params = {"enabled_only": "true"} if enabled_only else None
        return self._client.request("GET", "/build/templates", params=params)["data"]

    def discover_workspaces(self, server_id: str, *, base_dir: str = "") -> Any:
        body: dict[str, Any] = {"server_id": server_id}
        if base_dir:
            body["base_dir"] = base_dir
        return self._client.request("POST", "/build/discover/workspaces", body)["data"]

    def discover_lunch_options(
        self,
        server_id: str,
        workspace: str,
        *,
        force_refresh: bool = False,
    ) -> Any:
        body: dict[str, Any] = {
            "server_id": server_id,
            "workspace": workspace,
            "force_refresh": force_refresh,
        }
        return self._client.request("POST", "/build/discover/lunch-options", body)["data"]

    def jobs(self, *, status: str = "", limit: int = 50) -> Any:
        if not 1 <= limit <= 500:
            raise ValueError("limit must be 1-500")
        params: dict[str, Any] = {"limit": limit}
        if status:
            params["status"] = status
        return self._client.request("GET", "/build/jobs", params=params)["data"]

    def job(self, job_id: str) -> Any:
        return self._client.request("GET", f"/build/jobs/{_path_segment(job_id)}")["data"]

    def create_job(self, payload: dict[str, Any], *, start: bool = True) -> Any:
        params = {"start": "true" if start else "false"}
        return self._client.request("POST", "/build/jobs", payload, params=params)["data"]

    def poll_job(self, job_id: str) -> Any:
        return self._client.request("POST", f"/build/jobs/{_path_segment(job_id)}/poll")["data"]

    def log(self, job_id: str, *, lines: int = 200) -> Any:
        if not 1 <= lines <= 5000:
            raise ValueError("lines must be 1-5000")
        return self._client.request(
            "GET", f"/build/jobs/{_path_segment(job_id)}/log", params={"lines": lines}
        )["data"]

    def cancel_job(self, job_id: str) -> Any:
        return self._client.request("POST", f"/build/jobs/{_path_segment(job_id)}/cancel")["data"]


class KnowledgeApi:
    """Knowledge space search/QA and external Android internals/CDD search."""

    def __init__(self, client: GmsClient):
        self._client = client

    def search(self, query: str, *, space_id: str = "", limit: int = 10) -> Any:
        params: dict[str, Any] = {"q": query, "limit": limit}
        if space_id:
            params["space_id"] = space_id
        return self._client.request("GET", "/knowledge/search", params=params)["data"]

    def ask(self, question: str, *, space_id: str = "", include_external: bool = False) -> Any:
        body: dict[str, Any] = {
            "question": question,
            "include_external": include_external,
        }
        if space_id:
            body["space_id"] = space_id
        return self._client.request("POST", "/knowledge/ask", body)["data"]

    def android_internals_search(
        self,
        query: str,
        *,
        sources: list[str] | None = None,
        limit: int = 5,
        android_api_level: int | None = None,
        cdd_only: bool = False,
    ) -> Any:
        body: dict[str, Any] = {
            "query": query,
            "limit": limit,
            "cdd_only": cdd_only,
        }
        if sources:
            body["sources"] = sources
        if android_api_level is not None:
            body["android_api_level"] = android_api_level
        return self._client.request("POST", "/knowledge/external/search", body)["data"]


class AuthApi:
    def __init__(self, client: GmsClient):
        self._client = client

    def status(self) -> Any:
        return self._client.request("GET", "/auth/status")["data"]

    def agent_status(self) -> Any:
        return self._client.request("GET", "/auth/agent-status")["data"]
