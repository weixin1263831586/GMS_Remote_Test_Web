"""RFC 8594 deprecation metadata and in-process traffic telemetry for frozen legacy APIs.

Frozen legacy routes continue operating unchanged while emitting standard
``Deprecation: true`` and ``Link: <successor>; rel="successor-version"`` headers
and recording hit counts so operators can observe remaining callers before
retirement.
"""

from __future__ import annotations

import threading
from typing import Any


_LEGACY_PREFIX_SUCCESSORS: tuple[tuple[str, str], ...] = (
    ("/api/burn/upload-progress", "/api/transfers"),
    ("/api/burn/firmware", "/api/cluster/firmware/stage"),
    ("/api/burn/gsi", "/api/cluster/firmware/stage"),
    ("/api/cluster/transfers", "/api/transfers"),
    ("/api/test/start", "/api/automation/runs"),
    ("/api/test/stop", "/api/cluster/jobs"),
    ("/api/test/clean", "/api/cluster/jobs"),
    ("/api/vpn/", "/api/cluster/workers"),
)

_LOCK = threading.Lock()
_HITS: dict[str, int] = {}


def match_legacy_successor(path: str) -> str | None:
    """Return the canonical successor URL if ``path`` falls under a frozen legacy surface."""
    if not path:
        return None
    if path.startswith("/api/cluster/jobs/") and "/artifacts/uploads" in path:
        return "/api/transfers"
    for prefix, successor in _LEGACY_PREFIX_SUCCESSORS:
        if path.startswith(prefix):
            return successor
    return None


def record_legacy_hit(method: str, path: str) -> str | None:
    """Record a hit if ``path`` is a frozen legacy API and return its successor URL."""
    successor = match_legacy_successor(path)
    if not successor:
        return None
    bucket = f"{method.upper()} {successor}"
    with _LOCK:
        _HITS[bucket] = _HITS.get(bucket, 0) + 1
    return successor


def legacy_hit_snapshot() -> dict[str, Any]:
    """Return a JSON-safe snapshot of observed frozen legacy API traffic."""
    with _LOCK:
        counts = dict(_HITS)
    return {
        "total_hits": sum(counts.values()),
        "by_successor": counts,
    }
