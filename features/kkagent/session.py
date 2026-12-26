"""Feature adapter binding ``features.kkagent.sandbox.restricted_runtime`` to ``foundation.agent_runtime.session``."""
from __future__ import annotations

from collections.abc import Callable

from features.kkagent.sandbox import restricted_runtime
from foundation.agent_runtime.session import (
    KKAGENT_BINARY,
    TURN_TIMEOUT_SECONDS,
    HeadlessTurnResult,
    extract_turn_events,
    run_headless_turn_with_runtime,
)
from foundation.processes import start_async_process


async def run_headless_turn(
    prompt: str,
    *,
    env: dict[str, str],
    session_id: str = "",
    max_turns: int = 2,
    timeout_seconds: int = TURN_TIMEOUT_SECONDS,
    on_line: Callable[[str], None] | None = None,
    stop: Callable[[str], bool] | Callable[[], bool] | None = None,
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
    "HeadlessTurnResult",
    "extract_turn_events",
    "run_headless_turn",
]
