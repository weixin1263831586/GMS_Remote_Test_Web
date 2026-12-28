import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from features.devices.adb.proxy_security import (
    create_pair_grant,
    local_proxy_secret,
    pair_code_for_worker,
    validate_pair_grant,
)
from features.devices.adb.proxy_service import ADBProxyService
from foundation.adb.proxy import pair_code_from_grant
from foundation.web.error_model import ApiError
from tests.support.cluster_doubles import service_double


class _ConfigManager:
    def __init__(self):
        self.runtime = {}

    def get_runtime_config(self):
        return dict(self.runtime)

    def update_runtime_config(self, updates):
        self.runtime.update(updates)
        return True


class _Repository:
    def __init__(self):
        self.workers = {
            "worker-source": {
                "id": "worker-source",
                "name": "Device Host",
                "hostname": "source",
                "address": "10.10.10.206",
                "status": "online",
                "capabilities": {
                    "adb_proxy": True,
                    "adb_proxy_version": "adb-proxy 0.4.5",
                },
            },
            "worker-target": {
                "id": "worker-target",
                "name": "Test Host",
                "hostname": "target",
                "address": "10.10.10.207",
                "status": "online",
                "capabilities": {
                    "adb_proxy": True,
                    "adb_proxy_version": "adb-proxy 0.4.5",
                },
            },
        }
        self.devices = {
            "worker-source": [{
                "serial": "RK3572GMS1",
                "state": "available",
                "transport": "local_usb",
                "properties": {"model": "RK3572"},
            }],
            "worker-target": [],
        }

    def get_worker(self, worker_id):
        return self.workers.get(worker_id)

    def list_devices(self, worker_id=""):
        if worker_id:
            return list(self.devices.get(worker_id, []))
        return [
            {**item, "worker_id": key}
            for key, values in self.devices.items()
            for item in values
        ]


@pytest.mark.asyncio
async def test_proxy_mutations_are_serialized():
    service = ADBProxyService()
    active = 0
    max_active = 0

    async def fake_connect(source, target, devices):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.01)
        active -= 1
        return {"source": source, "target": target, "devices": devices}

    with patch.object(service, "_connect", side_effect=fake_connect):
        await asyncio.gather(
            service.connect("source-1", "target", ["D1"]),
            service.connect("source-2", "target", ["D2"]),
        )

    assert max_active == 1


@pytest.mark.asyncio
async def test_logs_fall_back_to_heartbeat_summary_for_older_worker():
    repository = _Repository()
    cluster = service_double(
        repository=repository,
        config=SimpleNamespace(local_worker_id="ats-worker-controller"),
    )
    service = ADBProxyService()
    service.observe_worker("worker-source", {
        "recent_errors": {"proxy": "backend temporarily unavailable"},
    })

    with patch("features.cluster.get_cluster_service", return_value=cluster), patch(
        "features.cluster.api._run_worker_command",
        new=AsyncMock(),
    ) as run:
        result = await service.logs("worker-source")

    run.assert_not_awaited()
    assert result["success"] is True
    assert result["supported"] is False
    assert result["proxy"] == ["backend temporarily unavailable"]


@pytest.mark.asyncio
async def test_logs_use_worker_action_when_capability_is_advertised():
    repository = _Repository()
    repository.workers["worker-source"]["capabilities"]["adb_proxy_logs"] = True
    cluster = service_double(
        repository=repository,
        config=SimpleNamespace(local_worker_id="ats-worker-controller"),
    )
    service = ADBProxyService()
    run = AsyncMock(return_value={
        "proxy": ["proxy-line"],
        "hub": ["hub-line"],
    })

    with patch("features.cluster.get_cluster_service", return_value=cluster), patch(
        "features.cluster.api._run_worker_command",
        run,
    ):
        result = await service.logs("worker-source")

    run.assert_awaited_once_with(
        "worker-source",
        "adb_proxy",
        {"action": "logs"},
        timeout=20,
    )
    assert result["supported"] is True
    assert result["proxy"] == ["proxy-line"]


@pytest.mark.asyncio
async def test_connect_coordinates_source_then_target_without_pair_code_in_state():
    repository = _Repository()
    cluster = service_double(
        repository=repository,
        config=SimpleNamespace(local_worker_id="ats-worker-controller"),
        effective_enabled=True,
        list_workers=lambda: list(repository.workers.values()),
    )
    service = ADBProxyService()
    service.config_manager = _ConfigManager()
    run = AsyncMock(side_effect=[
        {"running": True},
        {"connected": True},
    ])

    with patch(
        "features.cluster.get_cluster_service", return_value=cluster
    ), patch(
        "features.cluster.api._require_cluster_enabled"
    ), patch(
        "features.cluster.api._run_worker_command", run
    ), patch(
        "features.devices.adb.proxy_service.create_pair_grant",
        return_value="short-lived-grant",
    ):
        result = await service.connect(
            "worker-source",
            "worker-target",
            ["RK3572GMS1"],
        )

    assert result["success"] is True
    assert run.await_args_list[0].args[:2] == ("worker-source", "adb_proxy")
    assert run.await_args_list[0].args[2]["action"] == "source_start"
    assert run.await_args_list[0].args[2]["listen_address"] == "10.10.10.206"
    assert run.await_args_list[0].args[2]["allowed_peer_address"] == "10.10.10.207"
    assert run.await_args_list[0].args[2]["access_token"] == "short-lived-grant"
    target_payload = run.await_args_list[1].args[2]
    assert target_payload["action"] == "target_connect"
    assert target_payload["source_address"] == "10.10.10.206"
    assert target_payload["access_token"] == "short-lived-grant"
    persisted = service.config_manager.runtime["adb_proxy_assignments"]
    assignment = next(iter(persisted.values()))
    assert assignment["source_address"] == "10.10.10.206"
    assert assignment["target_name"] == "Test Host"
    assert assignment["target_address"] == "10.10.10.207"
    assert "pair_code" not in repr(persisted)
    assert "short-lived-grant" not in repr(persisted)


@pytest.mark.asyncio
async def test_connect_refuses_device_that_is_not_available():
    repository = _Repository()
    repository.devices["worker-source"][0]["state"] = "allocated"
    cluster = service_double(
        repository=repository,
        config=SimpleNamespace(local_worker_id="ats-worker-controller"),
        effective_enabled=True,
    )
    service = ADBProxyService()
    service.config_manager = _ConfigManager()

    with patch(
        "features.cluster.get_cluster_service", return_value=cluster
    ), patch(
        "features.cluster.api._require_cluster_enabled"
    ), pytest.raises(ApiError, match="当前不可执行ADB操作"):
        await service.connect(
            "worker-source",
            "worker-target",
            ["RK3572GMS1"],
        )


@pytest.mark.asyncio
async def test_connect_refuses_same_serial_already_attached_over_usbip():
    repository = _Repository()
    cluster = service_double(
        repository=repository,
        config=SimpleNamespace(local_worker_id="ats-worker-controller"),
        effective_enabled=True,
    )
    service = ADBProxyService()
    service.config_manager = _ConfigManager()
    service.config_manager.runtime["usbip_cluster_assignments"] = {
        "source|1-8": {
            "worker_id": "worker-target",
            "device_serials": ["RK3572GMS1"],
            "status": "attached",
        }
    }

    with patch(
        "features.cluster.get_cluster_service", return_value=cluster
    ), patch(
        "features.cluster.api._require_cluster_enabled"
    ), pytest.raises(ApiError, match="同序列号USB/IP设备"):
        await service.connect(
            "worker-source",
            "worker-target",
            ["RK3572GMS1"],
        )


@pytest.mark.asyncio
async def test_connect_ignores_offline_history_serial_on_target():
    """接入主机残留的 offline 历史设备记录（如之前 USB/IP 接入后
    拔线留下的）不占用序列号，不应阻止 ADB 接入。"""
    repository = _Repository()
    repository.devices["worker-target"] = [{
        "serial": "RK3572GMS1",
        "state": "offline",
        "transport": "local_usb",
        "properties": {"model": "RK3572"},
    }]
    cluster = service_double(
        repository=repository,
        config=SimpleNamespace(local_worker_id="ats-worker-controller"),
        effective_enabled=True,
    )
    service = ADBProxyService()
    service.config_manager = _ConfigManager()
    run = AsyncMock(side_effect=[{"running": True}, {"connected": True}])

    with patch(
        "features.cluster.get_cluster_service", return_value=cluster
    ), patch(
        "features.cluster.api._require_cluster_enabled"
    ), patch(
        "features.cluster.api._run_worker_command", run
    ), patch(
        "features.devices.adb.proxy_service.create_pair_grant",
        return_value="short-lived-grant",
    ):
        result = await service.connect(
            "worker-source",
            "worker-target",
            ["RK3572GMS1"],
        )

    assert result["success"] is True


@pytest.mark.asyncio
async def test_connect_refuses_same_serial_from_another_proxy_source():
    repository = _Repository()
    cluster = service_double(
        repository=repository,
        config=SimpleNamespace(local_worker_id="ats-worker-controller"),
        effective_enabled=True,
    )
    service = ADBProxyService()
    service.config_manager = _ConfigManager()
    service.config_manager.runtime["adb_proxy_assignments"] = {
        "worker-other|worker-target": {
            "source_worker_id": "worker-other",
            "target_worker_id": "worker-target",
            "devices": ["RK3572GMS1"],
            "status": "connected",
        },
    }

    with patch(
        "features.cluster.get_cluster_service", return_value=cluster
    ), patch(
        "features.cluster.api._require_cluster_enabled"
    ), patch(
        "features.devices.integrations_api._usbip_assignments",
        return_value={},
    ), pytest.raises(ApiError, match="其他ADB Proxy来源"):
        await service.connect(
            "worker-source",
            "worker-target",
            ["RK3572GMS1"],
        )


@pytest.mark.asyncio
async def test_multiple_proxy_sources_share_one_target_and_disconnect_independently():
    repository = _Repository()
    repository.workers["worker-source-2"] = {
        "id": "worker-source-2",
        "name": "Second Device Host",
        "hostname": "source-2",
        "address": "10.10.10.208",
        "status": "online",
        "capabilities": {
            "adb_proxy": True,
            "adb_proxy_version": "adb-proxy 0.4.5",
        },
    }
    repository.devices["worker-source-2"] = [{
        "serial": "ATS357629",
        "state": "available",
        "transport": "local_usb",
        "properties": {"model": "RK3576"},
    }]
    cluster = service_double(
        repository=repository,
        config=SimpleNamespace(local_worker_id="ats-worker-controller"),
        effective_enabled=True,
        list_workers=lambda: list(repository.workers.values()),
    )
    service = ADBProxyService()
    service.config_manager = _ConfigManager()
    run = AsyncMock(side_effect=[
        {"running": True},
        {"connected": True},
        {"running": True},
        {"connected": True},
        {"connected": True},
        {"running": False},
    ])

    with patch(
        "features.cluster.get_cluster_service", return_value=cluster
    ), patch(
        "features.cluster.api._require_cluster_enabled"
    ), patch(
        "features.cluster.api._run_worker_command", run
    ), patch(
        "features.devices.adb.proxy_service.create_pair_grant",
        return_value="short-lived-grant",
    ), patch(
        "features.devices.integrations_api._usbip_assignments",
        return_value={},
    ):
        await service.connect(
            "worker-source",
            "worker-target",
            ["RK3572GMS1"],
        )
        await service.connect(
            "worker-source-2",
            "worker-target",
            ["ATS357629"],
        )
        assignments = service.assignments()
        assert set(assignments) == {
            "worker-source|worker-target",
            "worker-source-2|worker-target",
        }
        await service.disconnect("worker-source", "worker-target")

    remaining = service.assignments()
    assert set(remaining) == {"worker-source-2|worker-target"}
    assert remaining["worker-source-2|worker-target"]["devices"] == [
        "ATS357629"
    ]


@pytest.mark.asyncio
async def test_connect_adds_remaining_device_to_existing_assignment():
    repository = _Repository()
    repository.devices["worker-source"].append({
        "serial": "RK3576GMS1",
        "state": "available",
        "transport": "local_usb",
        "properties": {"model": "RK3576"},
    })
    repository.devices["worker-target"].append({
        "serial": "RK3572GMS1",
        "state": "available",
        "transport": "adb_proxy",
        "properties": {"adb_proxy_source_worker_id": "worker-source"},
    })
    cluster = service_double(
        repository=repository,
        config=SimpleNamespace(local_worker_id="ats-worker-controller"),
        effective_enabled=True,
        list_workers=lambda: list(repository.workers.values()),
    )
    service = ADBProxyService()
    service.config_manager = _ConfigManager()
    service.config_manager.runtime["adb_proxy_assignments"] = {
        "worker-source|worker-target": {
            "source_worker_id": "worker-source",
            "source_name": "Device Host",
            "source_address": "10.10.10.206",
            "target_worker_id": "worker-target",
            "target_name": "Test Host",
            "target_address": "10.10.10.207",
            "devices": ["RK3572GMS1"],
            "status": "connected",
        }
    }
    run = AsyncMock(side_effect=[
        {"running": True},
        {"connected": True},
    ])

    with patch(
        "features.cluster.get_cluster_service", return_value=cluster
    ), patch(
        "features.cluster.api._require_cluster_enabled"
    ), patch(
        "features.cluster.api._run_worker_command", run
    ), patch(
        "features.devices.adb.proxy_service.create_pair_grant",
        return_value="short-lived-grant",
    ):
        result = await service.connect(
            "worker-source",
            "worker-target",
            ["RK3576GMS1"],
        )

    expected = ["RK3572GMS1", "RK3576GMS1"]
    assert run.await_args_list[0].args[2]["devices"] == expected
    assert run.await_args_list[1].args[2]["devices"] == expected
    assert result["assignment"]["devices"] == expected
    assert "设备：RK3572GMS1, RK3576GMS1" in result["message"]


@pytest.mark.asyncio
async def test_connect_restore_replays_new_generation_instead_of_stale_one():
    """When target_connect fails with a previous assignment present,
    the restore commands must carry the NEW generation — replaying the
    stale one is always rejected by the worker's staleness check."""
    repository = _Repository()
    repository.devices["worker-source"].extend([
        {
            "serial": "RK3572GMS1",
            "state": "available",
            "transport": "local_usb",
            "properties": {"model": "RK3572"},
        },
        {
            "serial": "RK3576GMS1",
            "state": "available",
            "transport": "local_usb",
            "properties": {"model": "RK3576"},
        },
    ])
    cluster = service_double(
        repository=repository,
        config=SimpleNamespace(local_worker_id="ats-worker-controller"),
        effective_enabled=True,
        list_workers=lambda: list(repository.workers.values()),
    )
    service = ADBProxyService()
    service.config_manager = _ConfigManager()
    stale_generation = 100
    service.config_manager.runtime["adb_proxy_assignments"] = {
        "worker-source|worker-target": {
            "source_worker_id": "worker-source",
            "source_address": "10.10.10.206",
            "target_worker_id": "worker-target",
            "target_address": "10.10.10.207",
            "devices": ["RK3572GMS1"],
            "status": "connected",
            "generation": stale_generation,
        }
    }
    run = AsyncMock(side_effect=[
        {"running": True},                    # source_start (new)
        RuntimeError("target connect failed"),  # target_connect (new)
        {"running": True},                    # source_start (restore)
        {"connected": True},                  # target_connect (restore)
    ])

    with patch(
        "features.cluster.get_cluster_service", return_value=cluster
    ), patch(
        "features.cluster.api._require_cluster_enabled"
    ), patch(
        "features.cluster.api._run_worker_command", run
    ), patch(
        "features.devices.adb.proxy_service.create_pair_grant",
        return_value="short-lived-grant",
    ), pytest.raises(RuntimeError, match="target connect failed"):
        await service.connect(
            "worker-source",
            "worker-target",
            ["RK3576GMS1"],
        )

    new_generation = run.await_args_list[0].args[2]["generation"]
    assert new_generation > stale_generation
    restore_source = run.await_args_list[2].args[2]
    restore_target = run.await_args_list[3].args[2]
    # Restore replays the PREVIOUS device set (pre-failure state) but with
    # the new generation — the workers already accepted it.
    assert restore_source["devices"] == ["RK3572GMS1"]
    assert restore_source["generation"] == new_generation
    assert restore_target["generation"] == new_generation
    # Restored assignment must persist the new generation so reconcile
    # does not flag degraded_source after a successful restore.
    saved = service.config_manager.runtime["adb_proxy_assignments"]
    assert saved["worker-source|worker-target"]["generation"] == new_generation
    assert saved["worker-source|worker-target"]["status"] == "connected"


@pytest.mark.asyncio
async def test_disconnect_stops_source_even_when_target_is_offline():
    service = ADBProxyService()
    service.config_manager = _ConfigManager()
    service.config_manager.runtime["adb_proxy_assignments"] = {
        "worker-source|worker-target": {
            "source_worker_id": "worker-source",
            "target_worker_id": "worker-target",
            "status": "connected",
        }
    }
    run = AsyncMock(side_effect=[
        RuntimeError("target offline"),
        {"running": False},
    ])

    with patch(
        "features.cluster.get_cluster_service",
        return_value=service_double(
            repository=SimpleNamespace(
                get_worker=lambda _worker_id: None,
                list_devices=lambda _worker_id: [],
            )
        ),
    ), patch(
        "features.cluster.api._run_worker_command", run
    ), pytest.raises(RuntimeError, match="target offline"):
        await service.disconnect("worker-source", "worker-target")

    assert run.await_args_list[1].args[:2] == ("worker-source", "adb_proxy")
    assert run.await_args_list[1].args[2]["action"] == "source_stop"
    assignment = service.config_manager.runtime[
        "adb_proxy_assignments"
    ]["worker-source|worker-target"]
    assert assignment["status"] == "disconnect_failed"


@pytest.mark.asyncio
async def test_source_only_host_can_connect_to_local_target_without_cluster_mode():
    repository = _Repository()
    repository.workers["worker-source"]["capabilities"][
        "adb_proxy_source_only"
    ] = True
    repository.workers["ats-worker-controller"] = {
        "id": "ats-worker-controller",
        "name": "Controller Local Worker",
        "hostname": "controller",
        "address": "172.16.14.233",
        "status": "online",
        "capabilities": {
            "adb_proxy": True,
            "adb_proxy_version": "adb-proxy 0.4.5",
        },
    }
    repository.devices["ats-worker-controller"] = []
    cluster = service_double(
        repository=repository,
        config=SimpleNamespace(local_worker_id="ats-worker-controller"),
        effective_enabled=False,
        list_workers=lambda: list(repository.workers.values()),
    )
    service = ADBProxyService()
    service.config_manager = _ConfigManager()
    run = AsyncMock(side_effect=[
        {"running": True},
        {"connected": True},
    ])

    with patch(
        "features.cluster.get_cluster_service", return_value=cluster
    ), patch(
        "features.cluster.api._require_cluster_enabled"
    ) as require_cluster, patch(
        "features.cluster.api._run_worker_command", run
    ), patch(
        "features.devices.adb.proxy_service.create_pair_grant",
        return_value="short-lived-grant",
    ), patch(
        "foundation.adb.proxy.capability_status",
        return_value={"installed": True, "version": "adb-proxy 0.4.5"},
    ):
        status = service.status()
        result = await service.connect(
            "worker-source",
            "ats-worker-controller",
            ["RK3572GMS1"],
        )

    assert result["success"] is True
    assert {
        host["worker_id"] for host in status["hosts"]
    } == {"worker-source", "ats-worker-controller"}
    source = next(
        host for host in status["hosts"]
        if host["worker_id"] == "worker-source"
    )
    assert source["adb_proxy_source_only"] is True
    require_cluster.assert_not_called()


@pytest.mark.asyncio
async def test_connect_refuses_busy_target_before_restarting_adb():
    repository = _Repository()
    repository.workers["worker-target"].update({
        "status": "busy",
        "running_jobs": 1,
    })
    cluster = service_double(
        repository=repository,
        config=SimpleNamespace(local_worker_id="ats-worker-controller"),
        effective_enabled=True,
    )
    service = ADBProxyService()
    service.config_manager = _ConfigManager()

    with patch(
        "features.cluster.get_cluster_service", return_value=cluster
    ), patch(
        "features.cluster.api._require_cluster_enabled"
    ), pytest.raises(ApiError, match="正在执行测试"):
        await service.connect(
            "worker-source",
            "worker-target",
            ["RK3572GMS1"],
        )


def test_status_does_not_report_failed_or_offline_assignment_as_connected():
    repository = _Repository()
    repository.workers["worker-target"]["status"] = "offline"
    cluster = service_double(
        repository=repository,
        config=SimpleNamespace(local_worker_id="ats-worker-controller"),
        effective_enabled=True,
        list_workers=lambda: list(repository.workers.values()),
    )
    service = ADBProxyService()
    service.config_manager = _ConfigManager()
    service.config_manager.runtime["adb_proxy_assignments"] = {
        "worker-source|worker-target": {
            "source_worker_id": "worker-source",
            "target_worker_id": "worker-target",
            "status": "connect_failed",
        }
    }

    with patch("features.cluster.get_cluster_service", return_value=cluster):
        status = service.status()

    assert status["connected"] is False
    assert status["assignments"][0]["status"] == "host_offline"


def test_status_reconciles_both_worker_processes_and_inventory():
    repository = _Repository()
    repository.devices["worker-target"] = [{
        "serial": "worker-source:RK3572GMS1",
        "state": "available",
        "transport": "adb_proxy",
        "properties": {},
    }]
    cluster = service_double(
        repository=repository,
        config=SimpleNamespace(local_worker_id="ats-worker-controller"),
        effective_enabled=True,
        list_workers=lambda: list(repository.workers.values()),
    )
    service = ADBProxyService()
    service.config_manager = _ConfigManager()
    service.config_manager.runtime["adb_proxy_assignments"] = {
        "worker-source|worker-target": {
            "source_worker_id": "worker-source",
            "target_worker_id": "worker-target",
            "devices": ["RK3572GMS1"],
            "generation": 12,
            "status": "connected",
        }
    }
    service.observe_worker("worker-source", {
        "proxy_running": True,
        "source": {
            "running": True,
            "devices": ["RK3572GMS1"],
            "generation": 12,
        },
    })
    service.observe_worker("worker-target", {
        "hub_running": True,
        "target": {"imports": [{
            "source_worker_id": "worker-source",
            "devices": ["RK3572GMS1"],
            "generation": 12,
        }]},
    })

    with patch("features.cluster.get_cluster_service", return_value=cluster):
        status = service.status()

    assert status["connected"] is True
    assert status["assignments"][0]["status"] == "connected"


def test_status_hides_stale_generation_during_heartbeat_grace_period():
    service = ADBProxyService()
    assignment = {
        "source_worker_id": "worker-source",
        "target_worker_id": "worker-target",
        "devices": ["RK3572GMS1"],
        "generation": 12,
        "status": "connected",
        "updated_at": 1_000,
    }
    service.observe_worker("worker-source", {
        "proxy_running": True,
        "source": {
            "running": True,
            "devices": ["RK3572GMS1"],
            "generation": 11,
        },
    })
    service.observe_worker("worker-target", {
        "hub_running": True,
        "target": {"imports": [{
            "source_worker_id": "worker-source",
            "devices": ["RK3572GMS1"],
            "generation": 11,
        }]},
    })

    with patch("features.devices.adb.proxy_service.time.time", return_value=1_010):
        reconciled = service._reconciled_status(assignment, [])

    assert reconciled == "recovering"


def test_status_reports_stale_generation_after_heartbeat_grace_period():
    service = ADBProxyService()
    assignment = {
        "source_worker_id": "worker-source",
        "target_worker_id": "worker-target",
        "devices": ["RK3572GMS1"],
        "generation": 12,
        "status": "connected",
        "updated_at": 1_000,
    }
    service.observe_worker("worker-source", {
        "proxy_running": True,
        "source": {
            "running": True,
            "devices": ["RK3572GMS1"],
            "generation": 11,
        },
    })
    service.observe_worker("worker-target", {
        "hub_running": True,
        "target": {"imports": [{
            "source_worker_id": "worker-source",
            "devices": ["RK3572GMS1"],
            "generation": 11,
        }]},
    })

    with patch("features.devices.adb.proxy_service.time.time", return_value=1_040):
        reconciled = service._reconciled_status(assignment, [])

    assert reconciled == "degraded_source"


@pytest.mark.asyncio
async def test_connect_rejects_worker_with_legacy_default_allow_proxy():
    repository = _Repository()
    repository.workers["worker-source"]["capabilities"][
        "adb_proxy_version"
    ] = "adb-proxy 0.4.4"
    cluster = service_double(
        repository=repository,
        config=SimpleNamespace(local_worker_id="ats-worker-controller"),
        effective_enabled=True,
        list_workers=lambda: list(repository.workers.values()),
    )
    service = ADBProxyService()
    service.config_manager = _ConfigManager()

    with patch(
        "features.cluster.get_cluster_service", return_value=cluster
    ), pytest.raises(ApiError, match=r"请升级到 0\.4\.5"):
        await service.connect(
            "worker-source",
            "worker-target",
            ["RK3572GMS1"],
        )

    with patch("features.cluster.get_cluster_service", return_value=cluster):
        status = service.status()
    source = next(
        item for item in status["hosts"]
        if item["worker_id"] == "worker-source"
    )
    assert source["adb_proxy"] is False


def test_guards_block_operation_claimed_devices_with_available_state():
    """An operation claim can coexist with state='available'.  Both
    proxy guards must treat any active claim as busy, not just the
    protocol-state fields."""
    repository = _Repository()
    repository.devices["worker-target"].append({
        "serial": "PROXIED1",
        "state": "available",
        "claimed": True,
        "claim_owner_id": "other-user",
        "transport": "adb_proxy",
    })
    cluster = service_double(repository=repository)
    worker = {"worker_id": "worker-target", "status": "online", "running_jobs": 0}

    with patch("foundation.ports.cluster.get_cluster_service", return_value=cluster):
        with pytest.raises(ApiError, match="占用中的设备"):
            ADBProxyService._require_idle_target("worker-target", worker)

        with pytest.raises(ApiError, match="被占用的代理设备"):
            ADBProxyService._require_proxy_devices_not_claimed(
                "worker-target", {"PROXIED1"}
            )


@pytest.mark.asyncio
async def test_disconnect_blocks_when_other_assignment_devices_claimed():
    """target_disconnect restarts the shared Hub, so disconnecting one
    source must also verify the OTHER assignments' devices on the same
    target are claim-free."""
    run = AsyncMock(side_effect=[
        {"connected": True},   # connect source-1 -> target
        {"connected": True},   # connect source-2 -> target
    ])
    repository = _Repository()
    cluster = service_double(
        repository=repository,
        config=SimpleNamespace(local_worker_id="ats-worker-controller"),
        effective_enabled=True,
        list_workers=lambda: list(repository.workers.values()),
    )
    service = ADBProxyService()
    service.config_manager = _ConfigManager()
    service.config_manager.runtime["adb_proxy_assignments"] = {
        "source-1|worker-target": {
            "source_worker_id": "source-1", "target_worker_id": "worker-target",
            "devices": ["D1"], "status": "connected",
        },
        "source-2|worker-target": {
            "source_worker_id": "source-2", "target_worker_id": "worker-target",
            "devices": ["D2"], "status": "connected",
            # D2 is actively claimed via an operation claim while
            # state stays 'available' (protocol state vs ownership).
        },
    }
    repository.devices["worker-target"].append({
        "serial": "D2", "state": "available", "claimed": True,
        "claim_owner_id": "someone", "transport": "adb_proxy",
    })

    with patch(
        "features.cluster.get_cluster_service", return_value=cluster
    ), patch(
        "features.cluster.api._run_worker_command", run
    ), pytest.raises(ApiError, match="被占用的代理设备"):
        await service.disconnect("source-1", "worker-target")


# --- Merged from test_adb_proxy_security.py ---

def _write_secret(tmp_path, content: bytes):
    secret_path = tmp_path / "adb_proxy.key"
    secret_path.write_bytes(content)
    secret_path.chmod(0o600)
    return secret_path


def test_remote_worker_pair_code_matches_assignment_grant_derivation():
    with patch(
        "features.cluster.worker_tokens",
        return_value={"worker-source": "source-token"},
    ):
        code = pair_code_for_worker(
            "worker-source",
            "ats-worker-controller",
            "signed-grant",
        )

    assert code == pair_code_from_grant("source-token", "signed-grant")


def test_pair_grant_is_target_bound_and_rejects_tampering():
    with patch(
        "features.cluster.worker_tokens",
        return_value={"worker-source": "source-token"},
    ):
        grant = create_pair_grant(
            "worker-source", "worker-target", "ats-worker-controller"
        )
        validate_pair_grant(
            grant, "worker-source", "worker-target", "ats-worker-controller"
        )
        with pytest.raises(ValueError, match="host mismatch"):
            validate_pair_grant(
                grant, "worker-source", "other-target", "ats-worker-controller"
            )
        with pytest.raises(ValueError, match="invalid"):
            validate_pair_grant(
                grant + "x",
                "worker-source",
                "worker-target",
                "ats-worker-controller",
            )


def test_local_proxy_secret_reads_32_byte_binary_key_verbatim(tmp_path, monkeypatch):
    """A binary key whose first/last byte is whitespace must not be
    corrupted by stripping; the file stays readable on every call."""
    secret_path = _write_secret(tmp_path, b"\n" + b"A" * 31)
    monkeypatch.setenv("GMS_ADB_PROXY_SECRET_FILE", str(secret_path))

    first = local_proxy_secret()
    second = local_proxy_secret()

    assert first == b"\n" + b"A" * 31
    assert second == first


def test_local_proxy_secret_tolerates_legacy_trailing_newline(tmp_path, monkeypatch):
    secret_path = _write_secret(tmp_path, b"B" * 32 + b"\n")
    monkeypatch.setenv("GMS_ADB_PROXY_SECRET_FILE", str(secret_path))

    assert local_proxy_secret() == b"B" * 32


def test_local_proxy_secret_rejects_short_or_oversized_files(tmp_path, monkeypatch):
    monkeypatch.setenv("GMS_ADB_PROXY_SECRET_FILE", str(_write_secret(tmp_path, b"A" * 16)))
    with pytest.raises(RuntimeError, match="invalid"):
        local_proxy_secret()

    monkeypatch.setenv(
        "GMS_ADB_PROXY_SECRET_FILE",
        str(_write_secret(tmp_path, b"A" * 32 + b"\n\n")),
    )
    with pytest.raises(RuntimeError, match="invalid"):
        local_proxy_secret()
