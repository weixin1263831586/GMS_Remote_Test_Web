"""Worker 命令失败回执中的结构化标记必须进入 ApiError.details。

工作台的「标定应用缺失 → 一键部署引导」依赖 `_wait_for_command` 把
``calibration_app_missing`` 放进 ``ApiError.upstream_failure`` 的 details。
浏览器 ``responseError`` 把该字段挂到 ``error.details``，``aoaApi`` 再复制到
错误对象上。没有标记时 details 为空，不另造一层 message 字典。
"""

import asyncio
from types import SimpleNamespace

import pytest

from features.cluster.device_operations.api import _wait_for_command
from foundation.web.error_model import ApiError


def _failed_repository(result: dict, error: str):
    return SimpleNamespace(get_command=lambda command_id: {
        "id": command_id, "status": "failed", "error": error, "result": result,
    })


def test_calibration_app_missing_marker_surfaces_in_502_details():
    repository = _failed_repository(
        {"calibration_app_missing": True, "display": [720, 1280]}, "缺少 AOA 安全标定应用")
    with pytest.raises(ApiError) as raised:
        asyncio.run(_wait_for_command(repository, "calibrate", {"id": "cmd-1", "payload": {}}))
    exc = raised.value
    assert exc.status_code == 502
    assert exc.code == "UPSTREAM_FAILURE"
    assert exc.message == "缺少 AOA 安全标定应用"
    assert exc.details == {"calibration_app_missing": True}


def test_reconcile_required_marker_surfaces_in_502_details():
    repository = _failed_repository({"reconcile_required": True}, "device state drifted")
    with pytest.raises(ApiError) as raised:
        asyncio.run(_wait_for_command(repository, "calibrate", {"id": "cmd-2", "payload": {}}))
    assert raised.value.status_code == 502
    assert raised.value.code == "UPSTREAM_FAILURE"
    assert raised.value.details == {"reconcile_required": True}


def test_failed_command_without_marker_has_no_details():
    repository = _failed_repository({"serial": "A", "error": "probe failed"}, "tap failed")
    with pytest.raises(ApiError) as raised:
        asyncio.run(_wait_for_command(repository, "calibrate", {"id": "cmd-3", "payload": {}}))
    assert raised.value.status_code == 502
    assert raised.value.message == "tap failed"
    assert raised.value.details is None
