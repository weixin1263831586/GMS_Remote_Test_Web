"""Firmware artifact retrieval and lease-fenced transfer progress.

Jenkins requests remain on the configured origin; progress reports contain
only bounded transfer counters and cannot outlive the owning run lease.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import ssl
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO
from urllib.error import HTTPError
from urllib.parse import unquote, urljoin, urlparse
from urllib.request import Request

from features.automation.models import RUN_STATUS_ARTIFACT_FETCHING, RUN_STATUS_FLASHING
from foundation.outbound import (
    open_outbound,
    resolve_outbound_target,
    same_http_origin,
    url_hostname,
)


if TYPE_CHECKING:
    from features.automation.repository import AutomationStore


_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_MAX_REDIRECTS = 5
_CHUNK_BYTES = 4 * 1024 * 1024


def hash_stream_and_rewind(
    source: BinaryIO, *, check: Callable[[], None] | None = None,
) -> str:
    """Hash the exact open file handle that will be sent to the Worker.

    The source is rewound before MultipartEncoder reads it. The Worker must
    independently verify its received bytes against this digest; a file path
    alone is not trusted provenance, especially for manually selected images.
    """
    digest = hashlib.sha256()
    next_check = 0.0
    while chunk := source.read(4 * 1024 * 1024):
        if check and time.monotonic() >= next_check:
            check()
            next_check = time.monotonic() + 1
        digest.update(chunk)
    if check:
        check()
    source.seek(0)
    return digest.hexdigest()


def validate_jenkins_artifact_url(url: str, configured_url: str):
    """Validate initial and redirected artifact requests against one policy."""
    parsed = urlparse(url)
    configured = urlparse(configured_url)
    if (
        not parsed.hostname or not configured.hostname
        or parsed.username is not None or parsed.password is not None
        or configured.username is not None or configured.password is not None
        or not same_http_origin(configured_url, url)
    ):
        raise ValueError("Jenkins artifact URL is outside its configured origin")
    base_path = unquote(configured.path).rstrip("/")
    path = unquote(parsed.path)
    if (
        "\\" in path or any(part in {".", ".."} for part in path.split("/"))
        or (base_path and not (path == base_path or path.startswith(base_path + "/")))
    ):
        raise ValueError("Jenkins artifact URL is outside the configured Jenkins path")
    return parsed


class PinnedArtifactStream:
    """Streaming response view over a DNS-pinned urllib connection.

    The transfer stays on ``foundation.outbound`` so a Jenkins artifact cannot
    be fetched through a second, unpinned HTTP stack. The surface matches what
    the artifact stager already consumes: status, headers, chunk iteration and
    an explicit close.
    """

    def __init__(self, response):
        self._response = response
        self.status_code = int(getattr(response, "status", 0) or 0)
        self.headers = response.headers

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise ValueError(f"Jenkins artifact request failed with HTTP {self.status_code}")

    def iter_content(self, chunk_size: int = _CHUNK_BYTES):
        while True:
            chunk = self._response.read(chunk_size)
            if not chunk:
                return
            yield chunk

    def close(self) -> None:
        self._response.close()


def _authorization_header(auth) -> dict[str, str]:
    if not auth:
        return {}
    username, secret = auth
    token = base64.b64encode(f"{username}:{secret}".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}"}


def _tls_context(verify: bool) -> ssl.SSLContext:
    context = ssl.create_default_context()
    if not verify:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


def open_jenkins_artifact(
    url: str,
    *,
    configured_url: str,
    auth,
    verify: bool,
    timeout: tuple[int, int] = (20, 3600),
):
    """GET ``url`` without leaving the configured Jenkins origin.

    Each hop is revalidated and resolved, then fetched from the DNS-pinned
    outbound transport: redirects are never followed by the HTTP stack itself,
    and credentials only reach the configured Jenkins host. The returned
    stream is still open; the caller closes it.
    """

    # The configured Jenkins host is authorized at any port and may resolve to
    # a private address: it is an explicitly configured destination, not a
    # public URL.
    configured_host = url_hostname(configured_url)
    allowed_private_hosts = {configured_host} if configured_host else set()
    connect_timeout, read_timeout = timeout
    context = _tls_context(verify)
    headers = {"Accept": "*/*", "Connection": "close", **_authorization_header(auth)}

    current = url
    for _hop in range(_MAX_REDIRECTS + 1):
        validate_jenkins_artifact_url(current, configured_url)
        target = resolve_outbound_target(current, allowed_private_hosts=allowed_private_hosts)
        request = Request(target.url, headers=headers, method="GET")
        try:
            response = open_outbound(
                request,
                target,
                timeout=read_timeout,
                connect_timeout=connect_timeout,
                context=context,
            )
        except HTTPError as exc:
            # The pinned opener refuses to follow redirects itself, so urllib
            # reports every non-2xx (including 3xx) as an HTTPError.
            if exc.code not in _REDIRECT_STATUSES:
                with exc:
                    raise ValueError(
                        f"Jenkins artifact request failed with HTTP {exc.code}"
                    ) from exc
            location = str(exc.headers.get("Location") or "") if exc.headers is not None else ""
            exc.close()
        else:
            status = int(getattr(response, "status", 0) or 0)
            location = str(response.headers.get("Location") or "")
            if status not in _REDIRECT_STATUSES:
                return PinnedArtifactStream(response)
            response.close()
        if not location:
            raise ValueError("Jenkins artifact redirect is missing a location")
        current = urljoin(current, location)
    raise ValueError("Jenkins artifact redirect limit exceeded")


def _normalize_progress(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    try:
        total = int(value["total_bytes"])
        downloaded = int(value["downloaded_bytes"])
        speed = float(value.get("bytes_per_second", 0))
        elapsed = float(value.get("elapsed_seconds", 0))
    except (KeyError, TypeError, ValueError, OverflowError):
        return {}
    if total <= 0 or not 0 <= downloaded <= total or not all(
        math.isfinite(number) and number >= 0 for number in (speed, elapsed)
    ):
        return {}
    return {
        "total_bytes": total, "downloaded_bytes": downloaded,
        "percent": round(downloaded * 100 / total, 1),
        "bytes_per_second": round(speed, 1), "elapsed_seconds": round(elapsed, 1),
    }


def _result_progress(run: dict[str, Any], key: str) -> dict[str, Any]:
    try:
        result = json.loads(run.get("result_json") or "{}")
    except (TypeError, ValueError):
        return {}
    return _normalize_progress(result.get(key)) if isinstance(result, dict) else {}


def artifact_download_progress(run: dict[str, Any]) -> dict[str, Any]:
    """Expose transfer counters only; never include artifact paths or credentials."""
    return _result_progress(run, "artifact_download")


def flash_staging_progress(run: dict[str, Any]) -> dict[str, Any]:
    """Expose Controller-side firmware staging counters only."""
    return _result_progress(run, "flash_staging_progress")


def _transfer_progress_callback(
    store: AutomationStore,
    run_id: str,
    lease_owner: str,
    *,
    result_key: str,
    expected_status: str,
) -> Callable[[dict[str, Any]], None]:
    last_checked: float | None = None
    last_reported: float | None = None

    def report(value: dict[str, Any]) -> None:
        nonlocal last_checked, last_reported
        progress = _normalize_progress(value)
        if not progress:
            return
        now = time.monotonic()
        complete = progress["downloaded_bytes"] == progress["total_bytes"]
        if last_checked is not None and now - last_checked < 0.5 and not complete:
            return
        last_checked = now
        current = store.get_run(run_id)
        if (not current or current["status"] != expected_status
                or current.get("lease_owner") != lease_owner):
            raise RuntimeError("Firmware download stopped: run cancelled or claim lost")
        # Throttle writes, never the cancellation/ownership check.
        if last_reported is not None and now - last_reported < 2 and not complete:
            return
        try:
            result = json.loads(current.get("result_json") or "{}")
        except (TypeError, ValueError):
            result = {}
        if not isinstance(result, dict):
            result = {}
        result[result_key] = progress
        _, applied = store.update_run_if_status(
            run_id, expected_status, expected_lease_owner=lease_owner,
            result_json=json.dumps(result, ensure_ascii=False, separators=(",", ":")),
        )
        if not applied:
            raise RuntimeError("Firmware download stopped: run cancelled or claim lost")
        last_reported = now

    return report


def artifact_progress_callback(
    store: AutomationStore, run_id: str, lease_owner: str,
) -> Callable[[dict[str, Any]], None]:
    return _transfer_progress_callback(
        store, run_id, lease_owner,
        result_key="artifact_download", expected_status=RUN_STATUS_ARTIFACT_FETCHING,
    )


def flash_staging_progress_callback(
    store: AutomationStore, run_id: str, lease_owner: str,
) -> Callable[[dict[str, Any]], None]:
    return _transfer_progress_callback(
        store, run_id, lease_owner,
        result_key="flash_staging_progress", expected_status=RUN_STATUS_FLASHING,
    )


def controller_artifact_roots() -> list[Path]:
    """Controller-local roots a firmware artifact may be served from."""
    from foundation.files import controller_artifact_roots as shared_roots

    return shared_roots()


def validated_controller_artifact(value: str) -> Path:
    """Resolve a firmware file only from configured Controller-side roots."""
    from features.automation.build_artifact_transfer import _artifact_limit_bytes

    path = Path(value).expanduser().resolve()
    roots = controller_artifact_roots()
    if not path.is_file():
        raise ValueError(f"Firmware artifact is missing: {path}")
    if not any(path == root or path.is_relative_to(root) for root in roots):
        allowed = ", ".join(str(root) for root in roots)
        raise ValueError(
            f"Firmware artifact is outside the configured Controller roots: {path} (allowed: {allowed})"
        )
    size = path.stat().st_size
    if size <= 0:
        raise ValueError("Firmware artifact is empty")
    if size > _artifact_limit_bytes():
        raise ValueError("Firmware artifact exceeds the ATS size limit")
    return path
