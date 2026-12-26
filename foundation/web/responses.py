from __future__ import annotations

from typing import Any

from fastapi.responses import JSONResponse

from foundation.web.error_model import ApiError, error_code_for_status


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
