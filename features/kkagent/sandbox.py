"""Feature adapter binding ``features.kkagent.config.model_config`` to ``foundation.agent_runtime.sandbox``."""
from __future__ import annotations

from contextlib import asynccontextmanager

from features.kkagent.config import model_config
from foundation.agent_runtime.sandbox import (
    _HOME_ENV_KEYS,
    _empty_workspace,
    _private_home,
    _temp_root,
    restricted_runtime_with_config,
)
from foundation.proc.processes import run_local_command


@asynccontextmanager
async def restricted_runtime(binary: str, env: dict[str, str]):
    async with restricted_runtime_with_config(
        binary,
        env,
        config_provider=model_config,
        command_runner=run_local_command,
    ) as ctx:
        yield ctx


__all__ = [
    "_HOME_ENV_KEYS",
    "_empty_workspace",
    "_private_home",
    "_temp_root",
    "restricted_runtime",
]
