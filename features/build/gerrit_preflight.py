"""Shared cross-process cached patch compatibility runner for Gerrit builds."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from features.build.executor import BuildExecutionError
from features.build.gerrit_workspace import gerrit_fetch_base
from foundation.config.runtime_env import env_get


def cached_patch_compatibility(
    *,
    server: dict[str, Any],
    server_id: str,
    workspace: str,
    sdk_source_id: str,
    patches: list[dict[str, str]],
    identity: dict[str, Any],
    owner_id: str,
    refresh: bool,
    has_runtime_password: bool,
    cancel_check: Callable[[], bool] | None,
    runner: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    """Run isolated patch compatibility with cross-process singleflight & SQLite reuse."""
    from features.sdk import cross_process_preflight_cached

    if cancel_check is not None and cancel_check():
        raise BuildExecutionError("预检任务已取消")

    def _run() -> dict[str, Any]:
        if cancel_check is not None and cancel_check():
            raise BuildExecutionError("预检任务已取消")
        return runner()

    if has_runtime_password:
        return {"project_identity": identity, "compatibility": _run()}

    try:
        ttl = max(0.0, float(env_get("GMS_PATCH_PREFLIGHT_CACHE_TTL_SECONDS", "300")))
    except ValueError:
        ttl = 300.0

    server_namespace = {
        "server_id": server_id,
        "host": str(server.get("host") or ""),
        "port": int(server.get("port") or 22),
        "username": str(server.get("username") or ""),
        "gerrit_fetch_base": gerrit_fetch_base(server),
        "sdk_source_id": sdk_source_id,
    }
    key_parts = {
        "workspace": workspace,
        "identity": identity,
        "patches": patches,
    }
    result, _ = cross_process_preflight_cached(
        kind="build_patch_compatibility",
        owner_id=owner_id,
        namespace=server_namespace,
        key_parts=key_parts,
        ttl_seconds=ttl,
        loader=_run,
        workspace=workspace,
        source_id=sdk_source_id,
        refresh=refresh,
        parser_version="v1",
    )
    return {"project_identity": identity, "compatibility": result}
