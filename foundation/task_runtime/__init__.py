"""Unified task runtime package: tasks, execution, lifecycle, mirror, progress, registry, job_env, execution_spec."""
from __future__ import annotations

import importlib
from typing import Any


__all__ = [
    "execution",
    "execution_spec",
    "job_env",
    "lifecycle",
    "mirror",
    "progress",
    "registry",
    "tasks",
]


def __getattr__(name: str) -> Any:
    if name in __all__:
        return importlib.import_module(f"{__name__}.{name}")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
