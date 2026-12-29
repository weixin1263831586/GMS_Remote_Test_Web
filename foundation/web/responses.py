from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi.responses import JSONResponse

from foundation.task_runtime.tasks import run_owned_task, run_periodic
from foundation.web.error_model import ApiError, error_code_for_status


logger = logging.getLogger(__name__)
POLL_INTERVAL_SECONDS = 0.5


def success_response(
    data: Any = None,
    message: str | None = 'Success',
    status_code: int = 200,
    **extra_fields,
) -> JSONResponse:
    content = {'success': True}
    if message is not None:
        content['message'] = message
    if data is not None:
        content['data'] = data
    content.update(extra_fields)
    return JSONResponse(content=content, status_code=status_code)


def error_response(
    error: str,
    status_code: int = 500,
    detail: Any = None,
    **extra_fields,
) -> JSONResponse:
    """Build the shared failure envelope and keep the caller's HTTP status.

    ``{success, error, code}`` comes from ``ApiError.envelope()``. ``detail``
    stays the legacy key. Extra fields are copied as given. The HTTP status is
    the caller's, even when it differs from the code's canonical status.
    """
    code = extra_fields.pop('code', None) or error_code_for_status(status_code)
    content = ApiError(code=code, message=error).envelope()
    if detail is not None:
        content['detail'] = detail
    content.update(extra_fields)
    return JSONResponse(content=content, status_code=status_code)


def ssh_connection_failed_response() -> JSONResponse:
    """Return a canonical semantic 502 failure for an unavailable SSH host."""
    return ApiError.upstream_failure(
        "SSH connection failed",
        service="ssh",
        next_actions=(
            {"action": "verify host sshd", "command": "ping <host>"},
            {"action": "retry after fixing SSH access"},
        ),
    ).to_response()


class ApiResponse:
    @staticmethod
    def success(data=None, message="操作成功"):
        return success_response(data=data, message=message)

    @staticmethod
    def error(error_message, status_code=500, **extra_fields):
        return error_response(error=error_message, status_code=status_code, **extra_fields)

    @staticmethod
    def device_results(results, operation_name):
        success_count = sum(result.get('success', False) for result in results)
        fail_count = len(results) - success_count
        return ApiResponse.success(
            {
                'results': results,
                'summary': {
                    'total': len(results),
                    'success': success_count,
                    'failed': fail_count,
                },
            },
            f"{operation_name}完成: 成功 {success_count} 台, 失败 {fail_count} 台",
        )


class RequestCancellation:
    """Thread-safe stop predicate fed by a client-disconnect watcher."""

    __slots__ = ("_stopped", "_watcher", "_watcher_request")

    def __init__(self) -> None:
        self._stopped = False
        self._watcher: asyncio.Task | None = None
        self._watcher_request: Any = None

    def __call__(self) -> bool:
        return self._stopped

    @property
    def stopped(self) -> bool:
        return self._stopped

    def stop(self) -> None:
        self._stopped = True

    async def _poll(self) -> None:
        """One disconnect check; a connection that cannot be polled is not a disconnect."""
        if await self._watcher_request.is_disconnected():
            self._stopped = True

    def _bind(self, request: Any) -> None:
        if request is None or self._watcher is not None:
            return
        self._watcher_request = request

        async def tick() -> float | None:
            try:
                await self._poll()
            except asyncio.CancelledError:
                raise
            except Exception:
                # Keep the call's own timeout instead of failing it here.
                logger.debug("client disconnect probe failed", exc_info=True)
            return None

        self._watcher = asyncio.create_task(
            run_periodic(
                tick,
                interval=POLL_INTERVAL_SECONDS,
                logger=logger,
                name="request-disconnect-watch",
                stopped=lambda: self._stopped,
            )
        )

    async def _release(self) -> None:
        watcher, self._watcher = self._watcher, None
        if watcher is not None:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)


@asynccontextmanager
async def request_cancellation(request: Any):
    """Yield a stop predicate that turns a client disconnect into ``True``."""
    cancellation = RequestCancellation()
    cancellation._bind(request)
    try:
        yield cancellation
    finally:
        await cancellation._release()


async def run_until_disconnect(
    request: Any,
    operation: Callable[[RequestCancellation], Awaitable[Any]],
) -> Any:
    """Run ``operation`` and let it observe a disconnect through its stop predicate."""
    async with request_cancellation(request) as stop:
        return await run_owned_task(operation(stop))
