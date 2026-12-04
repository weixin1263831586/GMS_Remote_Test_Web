from __future__ import annotations

from typing import Any

from fastapi.responses import JSONResponse

from foundation.error_model import API_ERROR_CODES


# 状态码 → 统一错误码（foundation.error_model.API_ERROR_CODES 的反向表）。
# 失败 envelope 始终带 code，调用方按 code 而不是文案分支；同一状态码有
# 多个语义码时取最通用的一个，路由若需要更精确的语义应直接构造 ApiError。
_DEFAULT_CODE_BY_STATUS = {
    400: "MALFORMED_REQUEST",
    401: "UNAUTHENTICATED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    409: "STATE_CONFLICT",
    413: "PAYLOAD_TOO_LARGE",
    422: "INVALID_SEMANTICS",
    429: "RATE_LIMITED",
    500: "INTERNAL_ERROR",
    502: "UPSTREAM_FAILURE",
    503: "DEPENDENCY_UNAVAILABLE",
    504: "DEPENDENCY_TIMEOUT",
}
assert set(_DEFAULT_CODE_BY_STATUS.values()) == set(API_ERROR_CODES)


def error_code_for_status(status_code: int) -> str:
    """Return the shared error code a bare status code maps to."""

    code = _DEFAULT_CODE_BY_STATUS.get(int(status_code))
    return code or ("INTERNAL_ERROR" if status_code >= 500 else "MALFORMED_REQUEST")


def success_response(
    data: Any = None,
    message: str | None = 'Success',
    **extra_fields,
) -> JSONResponse:
    content = {'success': True}
    if message is not None:
        content['message'] = message
    if data is not None:
        content['data'] = data
    content.update(extra_fields)
    return JSONResponse(content=content)


def error_response(
    error: str,
    status_code: int = 500,
    detail: Any = None,
    **extra_fields,
) -> JSONResponse:
    content = {
        'success': False,
        'error': error,
        'code': extra_fields.pop('code', error_code_for_status(status_code)),
    }
    if detail is not None:
        content['detail'] = detail
    content.update(extra_fields)
    return JSONResponse(content=content, status_code=status_code)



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
