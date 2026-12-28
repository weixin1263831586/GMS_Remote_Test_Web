"""Feature runtime adapter binding kkagent config and process primitives to ``foundation.agent_runtime``."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import asynccontextmanager

from features.kkagent.config import model_config
from foundation.agent_runtime.sandbox import (
    _HOME_ENV_KEYS,
    _empty_workspace,
    _private_home,
    _temp_root,
    restricted_runtime_with_config,
)
from foundation.agent_runtime.session import (
    KKAGENT_BINARY,
    TURN_TIMEOUT_SECONDS,
    HeadlessTurnResult,
    extract_turn_events,
    run_headless_turn_with_runtime,
)
from foundation.proc.processes import run_local_command, start_async_process


@asynccontextmanager
async def restricted_runtime(binary: str, env: dict[str, str]):
    async with restricted_runtime_with_config(
        binary,
        env,
        config_provider=model_config,
        command_runner=run_local_command,
    ) as ctx:
        yield ctx


async def run_headless_turn(
    prompt: str,
    *,
    env: dict[str, str],
    session_id: str = "",
    max_turns: int = 2,
    timeout_seconds: int = TURN_TIMEOUT_SECONDS,
    on_line: Callable[[str], None] | None = None,
    stop: Callable[[], bool] | None = None,
) -> HeadlessTurnResult:
    return await run_headless_turn_with_runtime(
        prompt,
        env=env,
        runtime_provider=restricted_runtime,
        binary=KKAGENT_BINARY,
        process_starter=start_async_process,
        session_id=session_id,
        max_turns=max_turns,
        timeout_seconds=timeout_seconds,
        on_line=on_line,
        stop=stop,
    )


__all__ = [
    "KKAGENT_BINARY",
    "TURN_TIMEOUT_SECONDS",
    "_HOME_ENV_KEYS",
    "HeadlessTurnResult",
    "_empty_workspace",
    "_private_home",
    "_temp_root",
    "extract_turn_events",
    "restricted_runtime",
    "run_headless_turn",
]
