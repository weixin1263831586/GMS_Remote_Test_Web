"""Route-declarative assistant tool metadata and FastAPI router extractor.

Lets FastAPI route modules declare assistant tool exposure right alongside the
HTTP handler (``@assistant_tool(...)``) so ``ToolRegistry`` derives ``api_path``,
HTTP ``method``, ``executor_ref``, and parameter schemas from the authoritative
route definition instead of duplicating parallel hand-written tables.
"""

from __future__ import annotations

import inspect
import typing
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel

from .routing_introspection import flatten_app_routes


_ATTR = "__assistant_tool_meta__"
_SKIP_PARAM_NAMES = frozenset({"request", "help", "h"})
_HTTP_ORDER = ("GET", "POST", "PUT", "PATCH", "DELETE")


def assistant_tool(
    *,
    name: str,
    category: str,
    description: str,
    keywords: list[str] | tuple[str, ...] = (),
    params: list[dict[str, Any]] | None = None,
    is_readonly: bool | None = None,
    is_dangerous: bool = False,
    requires_confirm: bool | None = None,
    response_type: str = "detail",
    label: str = "",
    executor_module: str = "",
) -> Callable[[Any], Any]:
    """Attach declarative assistant-tool metadata directly on a FastAPI endpoint."""

    def decorator(func: Any) -> Any:
        setattr(
            func,
            _ATTR,
            {
                "name": name,
                "category": category,
                "description": description,
                "keywords": list(keywords),
                "params": params,
                "is_readonly": is_readonly,
                "is_dangerous": is_dangerous,
                "requires_confirm": requires_confirm,
                "response_type": response_type,
                "label": label,
                "executor_module": executor_module,
            },
        )
        return func

    return decorator


def _json_type(annotation: Any) -> str:
    origin = typing.get_origin(annotation)
    if origin is typing.Union or str(origin) == "typing.Union":
        args = [arg for arg in typing.get_args(annotation) if arg is not type(None)]
        if len(args) == 1:
            return _json_type(args[0])
    if origin in (list, tuple, set, frozenset):
        return "array"
    if origin is dict:
        return "object"
    if annotation is bool:
        return "boolean"
    if annotation in (int, float):
        return "integer" if annotation is int else "number"
    return "string"


def _pydantic_model(annotation: Any) -> type[BaseModel] | None:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    for arg in typing.get_args(annotation):
        if isinstance(arg, type) and issubclass(arg, BaseModel):
            return arg
    return None


def _derive_params(endpoint: Any) -> list[dict[str, Any]]:
    try:
        hints = typing.get_type_hints(endpoint)
    except Exception:
        hints = {}
    sig = inspect.signature(endpoint)
    derived: list[dict[str, Any]] = []
    for param_name, param in sig.parameters.items():
        if param_name in _SKIP_PARAM_NAMES:
            continue
        default = param.default
        if (
            default is not inspect.Parameter.empty
            and default.__class__.__module__.startswith("fastapi.params")
            and default.__class__.__name__ == "Depends"
        ):
            continue
        annotation = hints.get(param_name, param.annotation)
        model = _pydantic_model(annotation)
        if model is not None:
            for field_name, field in model.model_fields.items():
                derived.append({
                    "name": field_name,
                    "type": _json_type(field.annotation),
                    "required": bool(field.is_required()),
                    "desc": str(field.description or ""),
                })
            continue
        if annotation is not inspect.Parameter.empty and "UploadFile" in str(annotation):
            continue
        required = param.default is inspect.Parameter.empty
        desc = ""
        if (
            default is not inspect.Parameter.empty
            and default.__class__.__module__.startswith("fastapi.params")
        ):
            desc = str(getattr(default, "description", "") or "")
            inner_default = getattr(default, "default", inspect.Parameter.empty)
            if inner_default is inspect.Parameter.empty or inner_default.__class__.__name__ == "PydanticUndefinedType":
                required = True
            else:
                required = inner_default is Ellipsis
        derived.append({
            "name": param_name,
            "type": _json_type(annotation) if annotation is not inspect.Parameter.empty else "string",
            "required": required,
            "desc": desc,
        })
    return derived


def _preferred_method(methods: set[str] | frozenset[str] | None) -> str:
    upper = {str(m).upper() for m in (methods or ())}
    for candidate in _HTTP_ORDER:
        if candidate in upper:
            return candidate
    return next(iter(sorted(upper)), "GET")


def collect_router_assistant_tools(
    router: Any,
    *,
    path_prefix: str = "",
    executor_module: str = "",
) -> list[dict[str, Any]]:
    """Extract normalized assistant tool specs from ``@assistant_tool`` decorated routes."""
    specs: list[dict[str, Any]] = []
    prefix = path_prefix.rstrip("/")
    for route in flatten_app_routes(router):
        endpoint = getattr(route, "endpoint", None)
        meta = getattr(endpoint, _ATTR, None) if endpoint is not None else None
        if not isinstance(meta, dict):
            continue
        route_path = getattr(route, "path", "") or ""
        api_path = f"{prefix}{route_path}" if prefix and not route_path.startswith(prefix) else route_path
        method = _preferred_method(getattr(route, "methods", None))
        is_readonly = meta["is_readonly"] if meta["is_readonly"] is not None else (method == "GET")
        requires_confirm = (
            meta["requires_confirm"]
            if meta["requires_confirm"] is not None
            else (not is_readonly)
        )
        mod_name = meta.get("executor_module") or executor_module or getattr(endpoint, "__module__", "")
        params = meta["params"] if meta["params"] is not None else _derive_params(endpoint)
        spec: dict[str, Any] = {
            "name": meta["name"],
            "category": meta["category"],
            "description": meta["description"],
            "api_path": api_path,
            "method": method,
            "params": params,
            "keywords": list(meta.get("keywords") or ()),
            "is_readonly": bool(is_readonly),
            "is_dangerous": bool(meta.get("is_dangerous")),
            "requires_confirm": bool(requires_confirm),
            "executor_ref": f"{mod_name}:{endpoint.__name__}",
            "response_type": meta.get("response_type") or "detail",
        }
        if meta.get("label"):
            spec["label"] = meta["label"]
        specs.append(spec)
    return specs
