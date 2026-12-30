"""统一 API 错误模型。

全项目唯一错误码定义。基础设施故障（SSH/Worker/adb/后端服务）不得映射成
500 —— 500 仅表示未预期的程序错误，否则调用方（前端 / Agent）无法区分
"重试 / 修正参数 / 询问用户 / 停止"。

失败响应统一载荷（与既有 JSON envelope 兼容，仅追加字段）：

    {"success": false, "error": <message>, "code": <CODE>,
     "next_actions": [{"action": "...", "command": "..."}, ...]}

用法一：路由内直接构造

    raise ApiError.upstream_failure(
        "SSH connection failed", service="ssh",
        next_actions=[{"action": "check host sshd"}],
    )

用法二：经 @handle_api_errors 包装的路由，抛出的 ApiError 会被原样转成
带错误码的 envelope；未预期的异常仍回落 500。

应用启动时调用 register_api_error_handler(app) 注册全局兜底处理器，
覆盖未使用装饰器的路由。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol
from uuid import uuid4

from foundation.observability.log_setup import request_correlation


if TYPE_CHECKING:
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse


# 错误码表：code → HTTP status。唯一真源，路由不得自造映射。
API_ERROR_CODES: dict[str, int] = {
    'MALFORMED_REQUEST': 400,
    'UNAUTHENTICATED': 401,
    'FORBIDDEN': 403,
    'NOT_FOUND': 404,
    'METHOD_NOT_ALLOWED': 405,
    'STATE_CONFLICT': 409,
    'PAYLOAD_TOO_LARGE': 413,
    'RANGE_NOT_SATISFIABLE': 416,
    'INVALID_SEMANTICS': 422,
    'RATE_LIMITED': 429,
    'INTERNAL_ERROR': 500,
    'UPSTREAM_FAILURE': 502,
    'DEPENDENCY_UNAVAILABLE': 503,
    'DEPENDENCY_TIMEOUT': 504,
    'INSUFFICIENT_STORAGE': 507,
}


# 状态码 → 统一错误码（API_ERROR_CODES 的反向表）。失败 envelope 始终带 code，
# 调用方按 code 而不是文案分支；同一状态码有多个语义码时取最通用的一个，
# 路由若需要更精确的语义应直接构造 ApiError。
_DEFAULT_CODE_BY_STATUS = {status: code for code, status in API_ERROR_CODES.items()}
assert len(_DEFAULT_CODE_BY_STATUS) == len(API_ERROR_CODES), "several codes share one status"


def error_code_for_status(status_code: int) -> str:
    """Return the shared error code a bare status code maps to."""
    return _DEFAULT_CODE_BY_STATUS.get(int(status_code)) or (
        "INTERNAL_ERROR" if status_code >= 500 else "MALFORMED_REQUEST"
    )



@dataclass
class ApiError(Exception):
    """带全局错误码的业务/基础设施异常。"""

    code: str
    message: str
    details: Any = None
    next_actions: tuple[dict[str, Any], ...] = field(default=())

    def __post_init__(self) -> None:
        if self.code not in API_ERROR_CODES:
            raise ValueError(
                f'Unknown API error code: {self.code!r}; '
                f'use foundation.web.error_model.API_ERROR_CODES'
            )
        Exception.__init__(self, self.message)

    def __str__(self) -> str:
        return self.message

    @property
    def status_code(self) -> int:
        return API_ERROR_CODES[self.code]

    def envelope(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            'success': False,
            'error': self.message,
            'code': self.code,
        }
        if self.details is not None:
            payload['details'] = self.details
        if self.next_actions:
            payload['next_actions'] = list(self.next_actions)
        return payload

    def task_failure(self) -> dict[str, Any]:
        """JSON-safe error contract for a failed durable task (not an HTTP response)."""
        return {**self.envelope(), "status": self.status_code}

    def to_response(self) -> JSONResponse:
        from fastapi.responses import JSONResponse

        return JSONResponse(
            content=self.envelope(),
            status_code=self.status_code,
        )

    # ---- 语义化构造器：新增代码必须走这里，禁止散落裸状态码 ----

    @classmethod
    def from_status(cls, message: str, status_code: int, **kwargs: Any) -> ApiError:
        """Map a legacy HTTP status through the single reverse code table."""
        return cls(code=error_code_for_status(status_code), message=message, **kwargs)

    @classmethod
    def malformed_request(cls, message: str, **kwargs: Any) -> ApiError:
        return cls(code='MALFORMED_REQUEST', message=message, **kwargs)

    @classmethod
    def unauthenticated(cls, message: str = 'Authentication required', **kwargs: Any) -> ApiError:
        return cls(code='UNAUTHENTICATED', message=message, **kwargs)

    @classmethod
    def forbidden(cls, message: str = 'Insufficient permission', **kwargs: Any) -> ApiError:
        return cls(code='FORBIDDEN', message=message, **kwargs)

    @classmethod
    def not_found(cls, message: str, **kwargs: Any) -> ApiError:
        return cls(code='NOT_FOUND', message=message, **kwargs)

    @classmethod
    def conflict(cls, message: str, **kwargs: Any) -> ApiError:
        return cls(code='STATE_CONFLICT', message=message, **kwargs)

    @classmethod
    def payload_too_large(cls, message: str, **kwargs: Any) -> ApiError:
        return cls(code='PAYLOAD_TOO_LARGE', message=message, **kwargs)

    @classmethod
    def invalid_semantics(cls, message: str, **kwargs: Any) -> ApiError:
        return cls(code='INVALID_SEMANTICS', message=message, **kwargs)

    @classmethod
    def rate_limited(cls, message: str, **kwargs: Any) -> ApiError:
        return cls(code='RATE_LIMITED', message=message, **kwargs)

    @classmethod
    def internal(cls, message: str, **kwargs: Any) -> ApiError:
        return cls(code='INTERNAL_ERROR', message=message, **kwargs)

    @classmethod
    def upstream_failure(
        cls, message: str, *, service: str | None = None, **kwargs: Any
    ) -> ApiError:
        """Worker / SSH / adb / 远端后端的执行失败（可提示重试）。"""
        details = kwargs.pop('details', None)
        if service and details is None:
            details = {'service': service}
        return cls(
            code='UPSTREAM_FAILURE', message=message, details=details, **kwargs
        )

    @classmethod
    def dependency_unavailable(cls, message: str, **kwargs: Any) -> ApiError:
        return cls(code='DEPENDENCY_UNAVAILABLE', message=message, **kwargs)

    @classmethod
    def dependency_timeout(cls, message: str, **kwargs: Any) -> ApiError:
        return cls(code='DEPENDENCY_TIMEOUT', message=message, **kwargs)

    @classmethod
    def insufficient_storage(cls, message: str, **kwargs: Any) -> ApiError:
        return cls(code='INSUFFICIENT_STORAGE', message=message, **kwargs)


def format_validation_errors(errors: list[dict[str, Any]]) -> str:
    """Return bounded field diagnostics without reflecting submitted values."""
    parts = []
    for err in errors[:5]:
        loc = '.'.join(str(item) for item in err.get('loc', ()) if item != 'body')
        parts.append(f"{loc}: {err.get('msg', 'invalid')}")
    return '; '.join(parts) if parts else 'invalid request'


def sqlite_dependency_error(exc: Exception) -> ApiError | None:
    """Map known SQLite availability failures without exposing paths or SQL."""
    if not isinstance(exc, sqlite3.OperationalError):
        return None
    name = getattr(exc, 'sqlite_errorname', '')
    # Python 3.10 exposes the standard SQLite messages without error names.
    message = str(exc)
    if name.startswith(('SQLITE_BUSY', 'SQLITE_LOCKED')) or message.startswith((
        'database is locked', 'database table is locked', 'database schema is locked',
    )):
        return ApiError.dependency_unavailable(
            'Database is busy', next_actions=({'action': 'retry later'},),
        )
    if name.startswith('SQLITE_FULL') or message == 'database or disk is full':
        return ApiError.dependency_unavailable('Database storage is full')
    if name.startswith(('SQLITE_CANTOPEN', 'SQLITE_READONLY', 'SQLITE_IOERR')) or message in {
        'unable to open database file', 'attempt to write a readonly database', 'disk I/O error',
    }:
        return ApiError.dependency_unavailable('Database storage is unavailable')
    return None


def register_api_error_handler(app: FastAPI) -> None:
    """把 ApiError 兜底处理器挂到应用上（create_app 统一调用一次）。"""
    from fastapi import Request
    from fastapi.exceptions import RequestValidationError
    from fastapi.responses import JSONResponse
    from starlette.exceptions import HTTPException as StarletteHTTPException

    @app.exception_handler(ApiError)
    async def _api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
        return exc.to_response()

    @app.exception_handler(sqlite3.OperationalError)
    async def _sqlite_error_handler(request: Request, exc: sqlite3.OperationalError) -> JSONResponse:
        api_error = sqlite_dependency_error(exc)
        if api_error is None:
            raise exc
        return api_error.to_response()

    @app.exception_handler(RequestValidationError)
    async def _request_validation_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        """Keep FastAPI's validation status and expose the shared error envelope."""
        return ApiError.invalid_semantics(format_validation_errors(exc.errors())).to_response()

    @app.exception_handler(StarletteHTTPException)
    async def _http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        """Every HTTP failure carries the one envelope, whatever raised it.

        Routes that raise ``HTTPException`` directly (mostly the cluster and
        transfer surfaces) and routes that return an ``ApiError`` envelope used
        to answer with two different body shapes for the same failure class;
        agents then had to probe for ``code`` before deciding retry / fix /
        escalate. The envelope is now produced by the single code table for
        every status, and ``detail`` keeps the FastAPI field so a structured
        payload (``{"scope_required": ...}``) still reaches its reader unchanged.
        """
        status, detail = exc.status_code, exc.detail
        if isinstance(detail, dict):
            message = str(detail.get("message") or error_code_for_status(status))
            payload = ApiError.from_status(message, status, details=detail).envelope()
        else:
            message = detail if isinstance(detail, str) else error_code_for_status(status)
            payload = ApiError.from_status(message, status).envelope()
        payload["detail"] = detail
        return JSONResponse(status_code=status, content=payload, headers=exc.headers)



def internal_error_message(action: str) -> str:
    """未知异常的统一对外文案（与 assistant.execution_result.internal_error_result 同构）。

    未知异常的 ``str(e)`` 可能内嵌路径/凭据片段，不得回显给客户端；
    完整 traceback 只进服务端日志。调用方必须把本消息与 ``exc_info=True``
    写进同一条日志记录，客户端才能凭 request_id 回查定位：

        message = record_internal_error(logger, "烧写固件", "Firmware burn error")
        return ApiError.internal(message).to_response()
    """
    correlation = request_correlation.get()
    request_id = correlation[0] if correlation else uuid4().hex[:12]
    return (
        f'{action}失败：服务内部错误'
        f'（request_id={request_id}，已记录日志）'
    )


class _ErrorLogger(Protocol):
    def error(self, message: str, *args: Any, **kwargs: Any) -> None: ...


def record_internal_error(
    logger: _ErrorLogger,
    action: str,
    log_context: str,
    *,
    context: dict[str, object] | None = None,
) -> str:
    """生成安全对外文案，并把同一个 request_id 写入异常日志。

    必须在 ``except`` 块内调用，以便 ``exc_info=True`` 记录当前 traceback。
    ``log_context`` 只描述代码位置，必须是普通字面文本：不要在里面留
    ``%s`` 之类的 logging 占位符（占位符错配曾导致 "not all arguments
    converted" 或字面 ``%s`` 残留进日志）；需要附加定位信息时用结构化
    ``context`` 字典，按 ``key=value`` 追加在上下文之后。异常原文由
    traceback 保存，不进入响应。

        message = record_internal_error(
            logger,
            "SSH 登录校验",
            "SSH credential check failed",
            context={"client_ip": client_ip},
        )
    """
    message = internal_error_message(action)
    # 单一固定格式串 + 预渲染 context：占位符数量永远匹配，调用方无法
    # 再制造 logging "not all arguments converted" 或字面 %s 残留。
    suffix = ""
    if context:
        suffix = " " + " ".join(f"{key}={value}" for key, value in context.items())
    correlation = request_correlation.get()
    if correlation:
        suffix += f" trace_id={correlation[1]}"
    logger.error("%s%s: %s", log_context, suffix, message, exc_info=True)
    return message
