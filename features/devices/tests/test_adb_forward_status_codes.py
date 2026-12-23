"""adb-forward / burn-gsi 路由的语义状态码回归测试。

错误模型（根 AGENTS.md）：远端/设备侧失败映射 502，500 保留给未预期的
编程错误。回归背景（RK3588GMS7 GSI 烧写失败日志）：

* ``/api/burn/gsi`` 部分设备烧写失败（SSH 远端 fastboot 失败）→ 502；
* ``/api/adb-forward/start`` adb-hub 5037 初始化失败（RuntimeError）→ 502。
"""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from starlette.requests import Request

from features.auth import CurrentUser
from features.devices.adb import api as adb_forward_api


class _JSONBody:
    def __init__(self, payload: dict, status_code: int):
        self._payload = payload
        self.status_code = status_code

    @property
    def body(self) -> dict:
        import json

        return json.loads(json.dumps(self._payload))


class AdbForwardStartStatusTests(unittest.TestCase):
    def _start(
        self,
        exc: Exception | None = None,
        service_result: dict | None = None,
        *,
        include_workers: bool = True,
    ):
        body = (
            adb_forward_api.ADBForwardStartRequest(
                source_worker_id="worker-src",
                target_worker_id="worker-dst",
                devices=["DEV001"],
            )
            if include_workers
            else adb_forward_api.ADBForwardStartRequest(device_host="127.0.0.1")
        )
        request = Request({"type": "http", "method": "POST", "headers": []})
        request.state.current_user = CurrentUser(id='admin', username='admin', role='admin')
        request.state.auth_method = 'session'
        request.state.is_elevated = True
        connect_mock = AsyncMock(
            side_effect=exc if exc is not None else None,
            return_value=service_result or {"success": True},
        )
        with patch.object(adb_forward_api.adb_proxy_service, "connect", new=connect_mock):
            response = asyncio.run(adb_forward_api.start_adb_forward(request, body))

        if isinstance(response, _JSONBody):
            return response.status_code
        return getattr(response, "status_code", None)

    def test_runtime_error_maps_to_502(self):
        # adb-hub 未能在5037端口完成ADB协议初始化 → RuntimeError 冒泡。
        status = self._start(
            exc=RuntimeError(
                "adb-hub 未能在5037端口完成ADB协议初始化: protocol fault"
            )
        )
        self.assertEqual(status, 502)

    def test_missing_worker_ids_returns_400_after_legacy_tunnel_retirement(self):
        status = self._start(include_workers=False)
        self.assertEqual(status, 400)

    def test_unexpected_error_stays_500(self):
        status = self._start(exc=TypeError("'NoneType' object is not subscriptable"))
        self.assertEqual(status, 500)


if __name__ == "__main__":
    unittest.main()
