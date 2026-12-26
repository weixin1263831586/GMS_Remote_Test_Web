"""One transport policy per kind of peer, instead of a timeout per call site.

The factories already centralized *construction* (``create_http_session``,
``create_async_http_session``, ``pinned_http_session``, ``open_outbound``), but
every call site re-decided the execution policy: a bare timeout, no retry, no
shared exception type, and error classification written by hand where it was
written at all. Two LAN reads and a model API call should not need the same
judgment call each time.

A ``TransportPolicy`` names those decisions once per kind of peer. Call sites
pass a preset (``policy=TransportPolicy.DEVICE_LAN``) and get:

* connect/read/total budgets with one meaning across sync and async paths;
* a retry count that is only ever honoured for an idempotent request;
* a redirect decision (never for pinned origins — following one would leave
  the authorized origin);
* one exception type, ``TransportError``, that already knows which
  ``ApiError`` to raise: timeout -> 504, connect/refused -> 503, remote 5xx ->
  502. That is the AGENTS.md split, applied by the transport instead of by each
  feature.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:  # Worker imports this without the web dependencies.
    from foundation.web.error_model import ApiError


@dataclass(frozen=True)
class TransportPolicy:
    """Execution policy for one kind of peer."""

    name: str
    connect_timeout: float
    read_timeout: float | None
    total_budget: float | None
    retries: int
    retry_statuses: frozenset[int]
    allow_redirects: bool
    pool: str  # "scoped" | "shared" | "none"
    max_response_bytes: int | None = None

    def __post_init__(self) -> None:
        if self.connect_timeout <= 0:
            raise ValueError(f"{self.name}: connect timeout must be positive")
        if self.pool not in {"scoped", "shared", "none"}:
            raise ValueError(f"{self.name}: unknown pool policy {self.pool!r}")
        if self.retries < 0:
            raise ValueError(f"{self.name}: retries cannot be negative")

    @property
    def timeout(self) -> float:
        """Total budget when declared, else the read timeout (one meaning everywhere)."""
        if self.total_budget is not None:
            return self.total_budget
        return self.read_timeout if self.read_timeout is not None else self.connect_timeout

    def retries_for(self, method: str) -> int:
        """Retries apply to idempotent requests only; never to a mutation."""
        return self.retries if method.upper() in {"GET", "HEAD", "OPTIONS"} else 0

    def is_retryable_status(self, status: int) -> bool:
        return status in self.retry_statuses


# LAN device / Worker command channel on the trusted network.
DEVICE_LAN = TransportPolicy(
    name="device_lan", connect_timeout=5, read_timeout=30, total_budget=60, retries=2,
    retry_statuses=frozenset({429, 502, 503, 504}), allow_redirects=False, pool="none",
)
# Artifact / report transfer: long read, bounded only by the caller's deadline.
ARTIFACT_TRANSFER = TransportPolicy(
    name="artifact_transfer", connect_timeout=10, read_timeout=120, total_budget=None, retries=1,
    retry_statuses=frozenset({429, 502, 503, 504}), allow_redirects=False, pool="scoped",
)
# Public web (release notes, vendors, wiki pages): manual redirects stay with
# the caller because following one leaves the pinned origin.
PUBLIC_WEB = TransportPolicy(
    name="public_web", connect_timeout=10, read_timeout=30, total_budget=45, retries=1,
    retry_statuses=frozenset({429, 502, 503, 504}), allow_redirects=False, pool="scoped",
    max_response_bytes=8 * 1024 * 1024,
)
# Configured REST service (Redmine, Gerrit, assistant proxy).
SERVICE_REST = TransportPolicy(
    name="service_rest", connect_timeout=10, read_timeout=60, total_budget=120, retries=2,
    retry_statuses=frozenset({429, 502, 503, 504}), allow_redirects=False, pool="shared",
)
# Evidence attachment download (large, slow, one shot).
EVIDENCE_ATTACHMENT = TransportPolicy(
    name="evidence_attachment", connect_timeout=10, read_timeout=120, total_budget=None, retries=1,
    retry_statuses=frozenset({429, 502, 503, 504}), allow_redirects=False, pool="scoped",
)
# Long-lived relay (noVNC/VNC): no read deadline, no retry, shared pool.
LONG_LIVED_RELAY = TransportPolicy(
    name="long_lived_relay", connect_timeout=10, read_timeout=None, total_budget=None, retries=0,
    retry_statuses=frozenset(), allow_redirects=False, pool="shared",
)
# Local model/agent API; protocol-level retries stay with the protocol.
LOCAL_AGENT = TransportPolicy(
    name="local_agent", connect_timeout=5, read_timeout=60, total_budget=90, retries=0,
    retry_statuses=frozenset(), allow_redirects=False, pool="none",
)
# One-shot webhook: a mutation, so never retried.
WEBHOOK_ONESHOT = TransportPolicy(
    name="webhook_oneshot", connect_timeout=5, read_timeout=15, total_budget=20, retries=0,
    retry_statuses=frozenset(), allow_redirects=False, pool="none",
)

PRESETS = {
    policy.name: policy for policy in (
        DEVICE_LAN, ARTIFACT_TRANSFER, PUBLIC_WEB, SERVICE_REST,
        EVIDENCE_ATTACHMENT, LONG_LIVED_RELAY, LOCAL_AGENT, WEBHOOK_ONESHOT,
    )
}


class TransportError(RuntimeError):
    """One failure type for every outbound call, already mapped to an ApiError.

    ``kind`` is one of ``timeout``, ``unavailable`` (could not connect, refused,
    unresolvable, TLS) or ``upstream`` (the peer answered with a failure).
    """

    def __init__(self, kind: str, message: str, *, service: str = "", status: int | None = None):
        if kind not in {"timeout", "unavailable", "upstream"}:
            raise ValueError(f"unknown transport failure kind {kind!r}")
        super().__init__(message)
        self.kind = kind
        self.service = service
        self.status = status

    def as_api_error(self) -> ApiError:
        """The documented split: 504 timeout, 503 unavailable, 502 upstream."""
        # Imported here so the Worker can use the presets without web deps.
        from foundation.web.error_model import ApiError

        details: dict[str, Any] = {}
        if self.service:
            details["service"] = self.service
        if self.status is not None:
            details["status"] = self.status
        if self.kind == "timeout":
            return ApiError.dependency_timeout(
                str(self), details=details or None,
                next_actions=({"action": "retry later"},),
            )
        if self.kind == "unavailable":
            return ApiError.dependency_unavailable(
                str(self), details=details or None,
                next_actions=({"action": "retry later"}, {"action": "check the service is running"}),
            )
        return ApiError.upstream_failure(
            str(self), service=self.service or None, details=details or None,
            next_actions=({"action": "retry later"}, {"action": "inspect the remote service log"}),
        )


def transport_error_from_exception(exc: BaseException, *, service: str = "") -> TransportError:
    """Classify a transport-level exception without leaking its text to clients."""
    name = type(exc).__name__
    if isinstance(exc, TimeoutError) or "Timeout" in name:
        return TransportError("timeout", f"{service or 'peer'} timed out", service=service)
    return TransportError("unavailable", f"{service or 'peer'} is unreachable", service=service)


def request_timeouts(policy: TransportPolicy) -> Mapping[str, float | None]:
    """Keyword timeouts for a synchronous ``requests`` call."""
    return {"timeout": (policy.connect_timeout, policy.read_timeout or policy.timeout)}


def aiohttp_timeout(policy: TransportPolicy):
    """Build an ``aiohttp.ClientTimeout`` from the same policy (lazy import)."""
    import aiohttp

    return aiohttp.ClientTimeout(
        total=policy.total_budget, connect=policy.connect_timeout, sock_read=policy.read_timeout,
    )
