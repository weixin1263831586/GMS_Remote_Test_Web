from __future__ import annotations

import asyncio
import logging
from functools import wraps

from fastapi import HTTPException

from foundation.web.error_model import ApiError, sqlite_dependency_error
from foundation.web.responses import error_response


logger = logging.getLogger(__name__)
_INTERNAL_ERROR_MESSAGE = "Internal server error"


class TaskCapacityError(ValueError):
    """A task quota is full and no existing task can safely be removed."""


def _handle_exception(function_name: str, exc: Exception):
    if isinstance(exc, ApiError):
        # 统一错误码模型（foundation/web/error_model.py）：基础设施失败
        # 按 code 映射 4xx/5xx，不再一律落 500。
        logger.info("API error in %s: %s %s", function_name, exc.code, exc.message)
        return exc.to_response()
    database_error = sqlite_dependency_error(exc)
    if database_error is not None:
        return database_error.to_response()
    # Unexpected exceptions are programming/internal failures. Keep the
    # traceback in server logs, but never expose exception strings to
    # API clients: they can contain filesystem paths, remote command
    # text, credentials or dependency internals.
    logger.exception("Error in %s", function_name)
    return error_response(_INTERNAL_ERROR_MESSAGE, status_code=500)


def handle_api_errors(function):
    @wraps(function)
    async def async_wrapper(*args, **kwargs):
        try:
            return await function(*args, **kwargs)
        except HTTPException:
            raise
        except Exception as exc:
            return _handle_exception(function.__name__, exc)

    @wraps(function)
    def sync_wrapper(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except HTTPException:
            raise
        except Exception as exc:
            return _handle_exception(function.__name__, exc)

    return async_wrapper if asyncio.iscoroutinefunction(function) else sync_wrapper
