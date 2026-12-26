"""Small Jenkins REST client used by automation runs."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote, urljoin, urlparse

from requests.exceptions import ConnectionError, RequestException, SSLError, Timeout

from foundation.net.outbound import create_http_session, same_http_origin
from foundation.net.transport_policy import SERVICE_REST, transport_error_from_exception


class JenkinsClient:
    def __init__(self, config: dict[str, Any], session: Any | None = None):
        self.config = config or {}
        self.base_url = str(self.config.get("base_url") or "").rstrip("/") + "/"
        self._owns_session = session is None
        self.session = create_http_session() if session is None else session
        username = str(self.config.get("username") or "").strip()
        token = str(self.config.get("api_token") or self.config.get("token") or "").strip()
        if username and token:
            self.session.auth = (username, token)
        self.session.verify = bool(self.config.get("verify_ssl", True))

    def __enter__(self) -> JenkinsClient:
        return self

    def __exit__(self, *_exc) -> None:
        if self._owns_session:
            self.session.close()

    def _job_url(self, job_name: str, suffix: str = "") -> str:
        parts = [quote(part, safe="") for part in str(job_name or "").strip("/").split("/") if part]
        job_path = "/".join(f"job/{part}" for part in parts)
        return urljoin(self.base_url, f"{job_path}/{suffix.lstrip('/')}")

    def _crumb_headers(self) -> dict[str, str]:
        if self.config.get("crumb", True) is False:
            return {}
        try:
            response = self.session.get(urljoin(self.base_url, "crumbIssuer/api/json"), timeout=10)
            if response.status_code == 404:
                return {}
            response.raise_for_status()
            data = response.json()
            field = data.get("crumbRequestField")
            crumb = data.get("crumb")
            if field and crumb:
                return {field: crumb}
        except Exception:
            return {}
        return {}

    def trigger_build(self, job_name: str, parameters: dict[str, Any] | None = None) -> dict[str, Any]:
        parameters = parameters or {}
        suffix = "buildWithParameters" if parameters else "build"
        url = self._job_url(job_name, suffix)
        headers = self._crumb_headers()
        response = self.session.post(url, data=parameters, headers=headers, timeout=20, allow_redirects=False)
        response.raise_for_status()
        if not 200 <= response.status_code < 300:
            return {"success": False, "error": "Jenkins build submission returned no confirmed receipt"}
        try:
            queue_url, _ = self._queue_target(response.headers.get("Location", ""))
        except ValueError:
            return {"success": False, "error": "Jenkins build submission returned no valid queue receipt"}
        return {
            "success": True,
            "job": job_name,
            "queue_url": queue_url,
            "status_code": response.status_code,
        }

    def _queue_target(self, queue_url: str) -> tuple[str, str]:
        """Use the same queue authority and item-id contract for poll and cancel."""
        queue_url = urljoin(self.base_url, str(queue_url or "").strip())
        configured_path = urlparse(self.base_url).path.rstrip('/')
        parsed = urlparse(queue_url)
        match = re.fullmatch(re.escape(configured_path) + r'/queue/item/(\d+)/?', parsed.path)
        if (not parsed.hostname or not same_http_origin(self.base_url, queue_url)
                or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment or not match):
            raise ValueError("Jenkins queue URL is outside the configured queue endpoint")
        return queue_url, match.group(1)

    def _poll_json(self, url: str) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        """Read a build receipt without following redirects or replaying a mutation."""
        try:
            response = self.session.get(url, timeout=20, allow_redirects=False)
        except RequestException as exc:
            failure = transport_error_from_exception(exc, service="Jenkins")
            retryable = not isinstance(exc, SSLError) and (
                isinstance(exc, (Timeout, ConnectionError))
            )
            return None, {"success": False, "error": str(failure), "retry": retryable}
        status = response.status_code
        if 300 <= status < 400:
            return None, {"success": False, "error": "Jenkins status polling redirect is not allowed"}
        if not 200 <= status < 300:
            return None, {
                "success": False, "error": f"Jenkins status query failed (HTTP {status})",
                "retry": SERVICE_REST.is_retryable_status(status),
            }
        try:
            data = response.json()
        except ValueError:
            return None, {"success": False, "error": "Invalid Jenkins status response"}
        if not isinstance(data, dict):
            return None, {"success": False, "error": "Invalid Jenkins status response"}
        return data, {}

    def get_queue_item(self, queue_url: str) -> dict[str, Any]:
        try:
            queue_url, _ = self._queue_target(queue_url)
        except ValueError:
            return {"success": False, "error": "Invalid Jenkins queue URL or outside the configured queue endpoint"}
        # Jenkins Location is response data. Never send this session's API
        # credentials to another origin or follow redirects while polling it.
        data, error = self._poll_json(queue_url.rstrip('/') + '/api/json')
        if data is None:
            return error
        executable = data.get("executable") or {}
        return {
            "success": True,
            "cancelled": bool(data.get("cancelled")),
            "why": data.get("why") or "",
            "build_number": str(executable.get("number") or ""),
            "build_url": executable.get("url") or "",
            "raw": data,
        }

    def get_build(self, job_name: str, build_number: str | int) -> dict[str, Any]:
        if not str(build_number).isdigit():
            return {"success": False, "error": "Invalid Jenkins build number"}
        data, error = self._poll_json(self._job_url(job_name, f"{build_number}/api/json"))
        if data is None:
            return error
        if not isinstance(data.get("building"), bool) or (not data["building"] and not data.get("result")):
            return {"success": False, "error": "Jenkins build state is not confirmed", "retry": True}
        return {
            "success": True,
            "job": job_name,
            "build_number": str(build_number),
            "building": bool(data.get("building")),
            "result": data.get("result") or "",
            "url": data.get("url") or self._job_url(job_name, str(build_number)),
            "artifacts": data.get("artifacts") or [],
            "raw": data,
        }

    def cancel_queue_item(self, queue_url: str) -> dict[str, Any]:
        try:
            _, queue_id = self._queue_target(queue_url)
        except ValueError:
            return {"success": False, "error": "Invalid Jenkins queue URL"}
        response = self.session.post(
            urljoin(self.base_url, "queue/cancelItem"),
            data={"id": queue_id},
            headers=self._crumb_headers(),
            timeout=20,
        )
        response.raise_for_status()
        return {"success": True, "cancelled": True, "queue_id": queue_id}

    def cancel_build(
        self, job_name: str, build_number: str | int
    ) -> dict[str, Any]:
        if not str(build_number).isdigit():
            return {"success": False, "error": "Invalid Jenkins build number"}
        response = self.session.post(
            self._job_url(job_name, f"{build_number}/stop"),
            headers=self._crumb_headers(),
            timeout=20,
        )
        response.raise_for_status()
        return {
            "success": True,
            "cancelled": True,
            "build_number": str(build_number),
        }

    @staticmethod
    def select_artifact(build: dict[str, Any], artifact_pattern: str) -> dict[str, Any]:
        try:
            pattern = re.compile(artifact_pattern or r".*")
        except re.error as exc:
            return {"success": False, "error": f"Invalid artifact pattern: {exc}", "pattern": artifact_pattern}
        build_url = str(build.get("url") or "").rstrip("/") + "/"
        for artifact in build.get("artifacts") or []:
            relative_path = str(artifact.get("relativePath") or artifact.get("fileName") or "")
            if relative_path and pattern.search(relative_path):
                return {
                    "success": True,
                    "relative_path": relative_path,
                    "url": urljoin(build_url, f"artifact/{relative_path}"),
                    "artifact": artifact,
                }
        return {"success": False, "error": "No matching Jenkins artifact", "pattern": artifact_pattern}
