"""Unified registry for upload/staging namespaces and orphan-file reconciliation.

Replaces scattered ad-hoc startup and periodic orphan-upload cleanup blocks
across ``bootstrap/lifecycle.py`` with a single declarative registry. Each
domain registers its staging namespace and cleanup callable once; startup and
periodic housekeeping sweep every registered namespace uniformly with isolated
error handling and structured summaries.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StagingNamespaceSpec:
    """Declarative specification for one managed upload/staging namespace."""

    name: str
    relative_dir: str
    reconciler: Callable[[], Any]
    run_on_startup: bool = True
    run_periodically: bool = True


class StagingNamespaceRegistry:
    """Process-level registry of managed upload/staging namespaces."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._specs: dict[str, StagingNamespaceSpec] = {}

    def register(
        self,
        name: str,
        *,
        relative_dir: str,
        reconciler: Callable[[], Any],
        run_on_startup: bool = True,
        run_periodically: bool = True,
    ) -> StagingNamespaceSpec:
        cleaned = str(name or "").strip()
        if not cleaned:
            raise ValueError("staging namespace name is required")
        spec = StagingNamespaceSpec(
            name=cleaned,
            relative_dir=str(relative_dir or "").strip(),
            reconciler=reconciler,
            run_on_startup=bool(run_on_startup),
            run_periodically=bool(run_periodically),
        )
        with self._lock:
            self._specs[cleaned] = spec
        return spec

    def list_namespaces(self) -> list[StagingNamespaceSpec]:
        with self._lock:
            return list(self._specs.values())

    def reconcile_all(self, *, phase: str = "periodic") -> dict[str, Any]:
        """Run all registered reconcilers for ``phase`` ('startup' or 'periodic')."""
        specs = self.list_namespaces()
        results: dict[str, Any] = {}
        for spec in specs:
            if phase == "startup" and not spec.run_on_startup:
                continue
            if phase == "periodic" and not spec.run_periodically:
                continue
            try:
                results[spec.name] = spec.reconciler()
            except Exception:
                logger.debug(
                    "Staging namespace reconcile skipped (%s, phase=%s)",
                    spec.name,
                    phase,
                    exc_info=True,
                )
                results[spec.name] = None
        return results

    def clear(self) -> None:
        with self._lock:
            self._specs.clear()


staging_namespace_registry = StagingNamespaceRegistry()
