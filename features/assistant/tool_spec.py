"""Shared declarative tool-spec builder for assistant tool registries.

Used by ``extra_tools.py``, ``butler_tools.py``, and ``project_tools.py`` so every
declarative assistant tool shares one canonical schema shape and invariant checker
instead of duplicating raw 12-key dictionaries or inline ``AgentTool(...)`` blocks.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any


VALID_TOOL_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "WS"})


def build_tool_spec(
    *,
    name: str,
    category: str,
    description: str,
    api_path: str,
    method: str,
    executor_ref: str,
    params: list[dict[str, Any]] | None = None,
    keywords: list[str] | None = None,
    is_readonly: bool = True,
    is_dangerous: bool = False,
    requires_confirm: bool = False,
    response_type: str = "detail",
    label: str = "",
) -> dict[str, Any]:
    """Construct a normalized declarative tool specification dictionary."""
    spec: dict[str, Any] = {
        "name": name,
        "category": category,
        "description": description,
        "api_path": api_path,
        "method": method,
        "params": params or [],
        "keywords": keywords or [],
        "is_readonly": is_readonly,
        "is_dangerous": is_dangerous,
        "requires_confirm": requires_confirm,
        "executor_ref": executor_ref,
        "response_type": response_type,
    }
    if label:
        spec["label"] = label
    return spec


def validate_tool_specs(specs: Iterable[dict[str, Any]]) -> list[str]:
    """Return human-readable invariant violations for a collection of tool specs."""
    errors: list[str] = []
    seen_names: set[str] = set()
    for spec in specs:
        name = str(spec.get("name") or "").strip()
        if not name:
            errors.append("tool spec missing non-empty name")
            continue
        if name in seen_names:
            errors.append(f"duplicate tool spec name: {name}")
        seen_names.add(name)
        method = str(spec.get("method") or "").upper()
        if method not in VALID_TOOL_METHODS:
            errors.append(f"{name}: invalid HTTP method {method!r}")
        if spec.get("is_readonly") and spec.get("is_dangerous"):
            errors.append(f"{name}: cannot be both is_readonly and is_dangerous")
    return errors
