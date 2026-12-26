"""Isolated agent subprocess sandbox: private workspace, private HOME, deny-all tool policy."""

from __future__ import annotations

import asyncio
import os
import tempfile
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Any

from foundation.proc.processes import run_local_command


_workspace: tempfile.TemporaryDirectory | None = None
# kkagent loads plugins, skills and permission overrides from HOME/XDG dirs.
# Inheriting the service account's home would advertise unrelated native
# tools to a turn that must only emit one JSON decision.
_HOME_ENV_KEYS = ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME")
_sandbox_home: tempfile.TemporaryDirectory | None = None


def _temp_root() -> str:
    """Scratch parent inside the runtime data tree, not the system temp dir."""
    from foundation.config.paths import runtime_tmp_root

    root = str(runtime_tmp_root())
    os.makedirs(root, exist_ok=True)
    return root


def _empty_workspace() -> str:
    # Keep the workspace stable across --resume calls. No user files, credentials
    # or project configuration are placed here; session IDs remain owner-bound
    # in the Controller session registry.
    global _workspace
    if _workspace is None:
        _workspace = tempfile.TemporaryDirectory(prefix="gms-agent-workspace-", dir=_temp_root())
    return _workspace.name


def _private_home() -> str:
    # Stable for the same reason as the workspace: ``--resume`` resolves the
    # session from this home's store, so a per-call directory would lose it.
    global _sandbox_home
    if _sandbox_home is None:
        _sandbox_home = tempfile.TemporaryDirectory(prefix="gms-agent-home-", dir=_temp_root())
    return _sandbox_home.name


@asynccontextmanager
async def restricted_runtime_with_config(
    binary: str,
    env: dict[str, str],
    *,
    config_provider: Callable[[str, dict[str, str]], Any],
    command_runner: Callable[..., Any] = run_local_command,
):
    """Run an agent subprocess inside an isolated workspace and deny-all policy."""
    with config_provider("", env) as (config, config_env):
        env.update(config_env)
        home = _private_home()
        previous = {key: env.get(key) for key in _HOME_ENV_KEYS}
        env.update({key: home for key in _HOME_ENV_KEYS})
        try:
            directory = str(config.parent)
            # Use the installed CLI's own schema writer; never modify host config.
            settings = {
                "default_permission_mode": '"manual"',
                "permission.rules": '[{decision="deny", pattern="*", scope="user"}]',
                "mcp_servers": "{}",
                "hooks": "[]",
            }
            for key, value in settings.items():
                result = await asyncio.to_thread(
                    command_runner,
                    [binary, "--config", str(config), "config", "set", key, value],
                    timeout=10,
                    env=env,
                    cwd=directory,
                )
                if not result.ok:
                    raise RuntimeError("kkagent 无法应用隔离工具策略，已停止模型调用")
            yield config, _empty_workspace()
        finally:
            for key, value in previous.items():
                if value is None:
                    env.pop(key, None)
                else:
                    env[key] = value


__all__ = [
    "_HOME_ENV_KEYS",
    "_empty_workspace",
    "_private_home",
    "_temp_root",
    "restricted_runtime_with_config",
]
