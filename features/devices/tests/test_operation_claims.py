import asyncio
import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from starlette.requests import Request

from features.auth import CurrentUser
from features.cluster.capabilities import DeviceResources
from features.cluster.repository import ClusterRepository
from features.devices import support
from features.devices.operations import claims as operation_claims
from features.devices.support import DeviceLockManager
from tests.support.cluster_doubles import service_double


def authenticated_request(
    user_id: str,
    username: str,
    role: str = "device_operator",
    extra_permissions: frozenset[str] = frozenset(),
) -> Request:
    request = Request({
        "type": "http",
        "method": "POST",
        "path": "/api/devices/reboot",
        "headers": [],
        "client": ("127.0.0.1", 1234),
    })
    request.state.current_user = CurrentUser(
        id=user_id,
        username=username,
        role=role,
        extra_permissions=extra_permissions,
    )
    return request


def test_dynamic_operation_claim_is_atomic_and_fenced():
    with tempfile.TemporaryDirectory() as directory:
        manager = DeviceLockManager(
            Path(directory) / "claims.sqlite3",
            local_worker_id="ats-worker-controller",
        )
        alice = authenticated_request("user-alice", "alice")
        bob = authenticated_request("user-bob", "bob")
        with patch.object(operation_claims, "device_lock_manager", manager):
            source_id, records, conflict = support.acquire_device_operation_claim(
                alice,
                ["SERIAL-1"],
                "reboot",
            )
            assert conflict is None
            assert source_id.startswith("operation:reboot:")
            assert records[0]["owner_id"] == "user-alice"
            assert records[0]["generation"] == 1
            assert alice.state.device_lease_tokens == [{
                "lease_id": records[0]["id"],
                "device_id": "ats-worker-controller:SERIAL-1",
                "generation": 1,
                "owner_id": "user-alice",
            }]

            _, conflicting_records, conflict = (
                support.acquire_device_operation_claim(
                    bob,
                    ["SERIAL-1"],
                    "remount",
                )
            )
            assert conflict.status_code == 409
            assert conflicting_records[0]["id"] == records[0]["id"]

            assert support.release_device_operation_claim(source_id, records) == 1
            _, next_records, next_conflict = (
                support.acquire_device_operation_claim(
                    bob,
                    ["SERIAL-1"],
                    "remount",
                )
            )
            assert next_conflict is None
            assert next_records[0]["generation"] == 2


def test_operation_claim_rejects_untrusted_device_ids():
    request = authenticated_request("user-alice", "alice")
    source_id, records, conflict = support.acquire_device_operation_claim(
        request,
        ["SERIAL; reboot"],
        "reboot",
    )
    assert source_id == ""
    assert records == []
    assert conflict.status_code == 400


def test_plain_user_can_operate_free_device():
    """普通用户（无 devices.lease）可直接操作空闲设备。

    常规设备运维（wifi/reboot/remount 等）不再要求"先租后用"；设备
    归属冲突仍由 claim 409 fencing 兜底，高危操作另有管理员提权门。
    """
    with tempfile.TemporaryDirectory() as directory:
        manager = DeviceLockManager(
            Path(directory) / "claims.sqlite3",
            local_worker_id="ats-worker-controller",
        )
        alice = authenticated_request("user-alice", "alice", role="user")
        with patch.object(operation_claims, "device_lock_manager", manager):
            source_id, records, conflict = support.acquire_device_operation_claim(
                alice,
                ["SERIAL-9"],
                "wifi",
            )
            assert conflict is None
            assert source_id.startswith("operation:wifi:")
            assert records[0]["owner_id"] == "user-alice"
            assert support.release_device_operation_claim(source_id, records) == 1


def test_agent_token_without_use_leased_scope_is_rejected():
    """Agent Service Token 没有 devices.use_leased scope 时 403。"""
    with tempfile.TemporaryDirectory() as directory:
        manager = DeviceLockManager(
            Path(directory) / "claims.sqlite3",
            local_worker_id="ats-worker-controller",
        )
        agent = authenticated_request("agent-1", "agent:agt_x", role="agent_service")
        with patch.object(operation_claims, "device_lock_manager", manager):
            source_id, records, conflict = support.acquire_device_operation_claim(
                agent,
                ["SERIAL-1"],
                "wifi",
            )
            assert source_id == ""
            assert records == []
            assert conflict.status_code == 403
            assert b"devices.use_leased" in conflict.body


def test_agent_token_with_use_leased_scope_can_operate():
    """显式授予 devices.use_leased scope 的 agent token 可正常操作。"""
    with tempfile.TemporaryDirectory() as directory:
        manager = DeviceLockManager(
            Path(directory) / "claims.sqlite3",
            local_worker_id="ats-worker-controller",
        )
        agent = authenticated_request(
            "agent-1",
            "agent:agt_x",
            role="agent_service",
            extra_permissions=frozenset({"devices.use_leased"}),
        )
        with patch.object(operation_claims, "device_lock_manager", manager):
            source_id, records, conflict = support.acquire_device_operation_claim(
                agent,
                ["SERIAL-1"],
                "wifi",
            )
            assert conflict is None
            assert records[0]["owner_id"] == "agent-1"
            assert support.release_device_operation_claim(source_id, records) == 1


def test_lock_status_resolves_internal_owner_to_user_management_identity():
    with tempfile.TemporaryDirectory() as directory:
        manager = DeviceLockManager(
            Path(directory) / "claims.sqlite3",
            local_worker_id="ats-worker-controller",
        )
        success, _ = manager.lock_device(
            "SERIAL-1",
            "N387pLbIBhpMw5JsWUL9hg",
            "N387pLbIBhpMw5JsWUL9hg",
        )
        assert success
        with patch(
            "features.users.resolve_client_display_id",
            return_value="hcq@172.16.14.66",
        ):
            assert (
                manager.get_lock_status("SERIAL-1")["locked_by"]
                == "hcq@172.16.14.66"
            )


def test_operation_claim_borrows_existing_claim_for_same_owner():
    """A device already claimed by the same owner (reservation/job/
    earlier operation) must be reused, not rejected with a spurious 409."""
    with tempfile.TemporaryDirectory() as directory:
        manager = DeviceLockManager(
            Path(directory) / "claims.sqlite3",
            local_worker_id="ats-worker-controller",
        )
        alice = authenticated_request("user-alice", "alice")
        with patch.object(operation_claims, "device_lock_manager", manager):
            # Alice holds the device via a long-lived reservation claim.
            ok, _first = manager.lock_devices(
                ["SERIAL-1"], "user-alice", "alice",
                source_id="reservation:res-1", source_type="cluster-reservation",
                ttl_seconds=3600, allow_existing_source=True,
            )
            assert ok

            source_id, records, conflict = (
                support.acquire_device_operation_claim(alice, ["SERIAL-1"], "remount")
            )
            assert conflict is None
            # The existing claim is borrowed, not re-acquired under a new
            # source_id; nothing is released by the operation source_id.
            assert records[0]["source_id"] == "reservation:res-1"
            assert support.release_device_operation_claim(source_id, records) == 0
            # The original reservation claim survives the operation.
            active = manager.registry.list_active(worker_id="ats-worker-controller")
            assert any(
                c["source_id"] == "reservation:res-1" for c in active
            )



def _request_with_owner(actor_id: str, owner_id: str) -> Request:
    """ATS machine principal: actor != resource owner (ADR 0010/0012)."""
    request = Request({
        "type": "http",
        "method": "POST",
        "path": "/api/devices/remount",
        "headers": [],
        "client": ("127.0.0.1", 1234),
    })
    request.state.current_user = CurrentUser(
        id=actor_id,
        username=actor_id,
        role="agent_service",
        extra_permissions=frozenset({"devices.use_leased"}),
        resource_owner_id=owner_id,
    )
    return request


def test_machine_principal_reuses_its_owner_reservation():
    """ADR 0010 回归：machine actor=automation:run-1，owner=user-alice。

    设备被 alice 的 cluster-reservation 占有时，ATS machine 执行
    remount/flash 必须按 resource_owner_id 复用同一预约；按 actor id
    fencing 会把"自己的预约"判成别人占用（409），整个 run 中途失败。
    """
    with tempfile.TemporaryDirectory() as directory:
        manager = DeviceLockManager(
            Path(directory) / "claims.sqlite3",
            local_worker_id="ats-worker-controller",
        )
        machine = _request_with_owner("automation:run-1", "user-alice")
        with patch.object(operation_claims, "device_lock_manager", manager):
            ok, _first = manager.lock_devices(
                ["SERIAL-1"], "user-alice", "alice",
                source_id="reservation:res-1", source_type="cluster-reservation",
                ttl_seconds=3600, allow_existing_source=True,
            )
            assert ok

            source_id, records, conflict = (
                support.acquire_device_operation_claim(
                    machine, ["SERIAL-1"], "remount"
                )
            )
            assert conflict is None
            assert records[0]["source_id"] == "reservation:res-1"
            assert support.release_device_operation_claim(source_id, records) == 0


def test_machine_principal_from_another_owner_still_conflicts():
    """别人的 machine principal（不同 owner）不得复用预约。"""
    with tempfile.TemporaryDirectory() as directory:
        manager = DeviceLockManager(
            Path(directory) / "claims.sqlite3",
            local_worker_id="ats-worker-controller",
        )
        machine = _request_with_owner("automation:run-2", "user-bob")
        with patch.object(operation_claims, "device_lock_manager", manager):
            ok, _first = manager.lock_devices(
                ["SERIAL-1"], "user-alice", "alice",
                source_id="reservation:res-1", source_type="cluster-reservation",
                ttl_seconds=3600, allow_existing_source=True,
            )
            assert ok

            _source_id, _records, conflict = (
                support.acquire_device_operation_claim(
                    machine, ["SERIAL-1"], "remount"
                )
            )
            assert conflict is not None
            assert conflict.status_code == 409


def test_operation_claim_does_not_borrow_running_cluster_job_claim():
    """同 owner 的运行中 cluster-job claim 不得被直接操作借用。

    否则用户 A 在 CTS/GTS 任务运行期间从设备页发 reboot/remount 等
    mutation 会静默借用自己的 job claim，污染正在跑的测试；必须 409
    冲突并指明持有者是集群任务（workflow 级重入，非 owner 级）。
    """
    with tempfile.TemporaryDirectory() as directory:
        manager = DeviceLockManager(
            Path(directory) / "claims.sqlite3",
            local_worker_id="ats-worker-controller",
        )
        alice = authenticated_request("user-alice", "alice")
        with patch.object(operation_claims, "device_lock_manager", manager):
            ok, _first = manager.lock_devices(
                ["SERIAL-1"], "user-alice", "alice",
                source_id="job:job-123", source_type="cluster-job",
                ttl_seconds=3600, allow_existing_source=True,
            )
            assert ok

            source_id, records, conflict = (
                support.acquire_device_operation_claim(alice, ["SERIAL-1"], "reboot")
            )
            assert source_id == ""
            assert conflict is not None
            assert conflict.status_code == 409
            assert records[0]["source_type"] == "cluster-job"
            # The job claim is untouched by the refused operation.
            active = manager.registry.list_active(worker_id="ats-worker-controller")
            assert any(c["source_id"] == "job:job-123" for c in active)


def test_machine_principal_cannot_borrow_another_run_reservation():
    with tempfile.TemporaryDirectory() as directory:
        manager = DeviceLockManager(
            Path(directory) / "claims.sqlite3",
            local_worker_id="ats-worker-controller",
        )
        machine = _request_with_owner("automation:run-2", "user-alice")
        machine.state.auth_method = "machine_authority"
        cluster = service_double(Mock())
        cluster.repository.get_reservation_by_source.return_value = None
        with patch.object(operation_claims, "device_lock_manager", manager), patch.object(
            operation_claims, "get_cluster_service", return_value=cluster
        ), patch.object(
            operation_claims,
            "get_local_worker_id",
            return_value="ats-worker-controller",
        ):
            ok, _ = manager.lock_devices(
                ["SERIAL-1"],
                "user-alice",
                "alice",
                source_id="reservation:res-run-1",
                source_type="cluster-reservation",
                ttl_seconds=3600,
                allow_existing_source=True,
            )
            assert ok

            source_id, records, conflict = support.acquire_device_operation_claim(
                machine, ["SERIAL-1"], "remount"
            )

    cluster.repository.get_reservation_by_source.assert_called_once_with("run-2")
    assert source_id == ""
    assert records == []
    assert conflict.status_code == 403
    assert b"no active reservation" in conflict.body


def test_machine_principal_borrows_only_its_run_reservation():
    with tempfile.TemporaryDirectory() as directory:
        manager = DeviceLockManager(
            Path(directory) / "claims.sqlite3",
            local_worker_id="ats-worker-controller",
        )
        machine = _request_with_owner("automation:run-1", "user-alice")
        machine.state.auth_method = "machine_authority"
        reservation = {
            "id": "res-run-1",
            "owner_id": "user-alice",
            "worker_id": "ats-worker-controller",
            "devices": [{"id": "ats-worker-controller:SERIAL-1"}],
        }
        cluster = service_double(Mock())
        cluster.repository.get_reservation_by_source.return_value = reservation
        with patch.object(operation_claims, "device_lock_manager", manager), patch.object(
            operation_claims, "get_cluster_service", return_value=cluster
        ), patch.object(
            operation_claims,
            "get_local_worker_id",
            return_value="ats-worker-controller",
        ):
            ok, _ = manager.lock_devices(
                ["SERIAL-1"],
                "user-alice",
                "alice",
                source_id="reservation:res-run-1",
                source_type="cluster-reservation",
                ttl_seconds=3600,
                allow_existing_source=True,
            )
            assert ok

            source_id, records, conflict = support.acquire_device_operation_claim(
                machine, ["SERIAL-1"], "remount"
            )

    assert conflict is None
    assert source_id == ""
    assert records[0]["source_id"] == "reservation:res-run-1"


def test_unconfirmed_borrowed_operation_isolates_its_acquisition_group(tmp_path):
    manager = DeviceLockManager(tmp_path / "claims.sqlite3", local_worker_id="ats-worker-controller")
    alice = authenticated_request("user-alice", "alice")
    ok, records = manager.lock_devices(
        ["SERIAL-1", "SERIAL-2"], "user-alice", "alice",
        source_id="reservation:res-1", source_type="cluster-reservation",
        ttl_seconds=3600, allow_existing_source=True,
    )
    assert ok

    @support.device_mutation_guard("remount", device_argument="serial")
    async def operation(request, serial):
        request.state.retain_device_lock = True

    with patch.object(operation_claims, "device_lock_manager", manager), patch.object(
        support, "device_lock_manager", manager
    ), patch.object(support, "audit_device_operation"):
        asyncio.run(operation(alice, "SERIAL-1"))

    first = manager.registry.held_claim("ats-worker-controller:SERIAL-1")
    second = manager.registry.held_claim("ats-worker-controller:SERIAL-2")
    assert first["id"] == records[0]["id"]
    assert first["status"] == "review_required"
    assert second["claim_group_id"] == first["claim_group_id"]
    assert second["status"] == "review_required"


def test_cancelled_device_operation_does_not_release_unconfirmed_claim(tmp_path):
    manager = DeviceLockManager(tmp_path / "claims.sqlite3", local_worker_id="ats-worker-controller")
    alice = authenticated_request("user-alice", "alice")

    @support.device_mutation_guard("reboot", device_argument="serial")
    async def operation(request, serial):
        raise asyncio.CancelledError

    with patch.object(operation_claims, "device_lock_manager", manager), patch.object(
        support, "device_lock_manager", manager
    ), pytest.raises(asyncio.CancelledError):
        asyncio.run(operation(alice, "SERIAL-1"))

    held = manager.registry.held_claim("ats-worker-controller:SERIAL-1")
    assert held["status"] == "review_required"


def test_guard_releases_the_lease_it_still_holds(tmp_path):
    manager = DeviceLockManager(tmp_path / "claims.sqlite3", local_worker_id="ats-worker-controller")
    alice = authenticated_request("user-alice", "alice")

    @support.device_mutation_guard("reboot", device_argument="serial")
    async def operation(request, serial):
        return SimpleNamespace(status_code=200)

    with patch.object(operation_claims, "device_lock_manager", manager), patch.object(
        support, "device_lock_manager", manager
    ), patch.object(support, "audit_device_operation"):
        asyncio.run(operation(alice, "SERIAL-1"))

    assert manager.registry.active_claim("ats-worker-controller:SERIAL-1") is None


def test_guard_release_keeps_a_reused_operation_source(tmp_path):
    manager = DeviceLockManager(tmp_path / "claims.sqlite3", local_worker_id="ats-worker-controller")
    alice = authenticated_request("user-alice", "alice")
    device_key = "ats-worker-controller:SERIAL-1"

    @support.device_mutation_guard("reboot", device_argument="serial")
    async def operation(request, serial):
        source = request.state.device_claim_source_id
        manager.registry.force_release(device_key)
        acquired, rows = manager.registry.acquire(
            [{
                "device_key": device_key,
                "worker_id": "ats-worker-controller",
                "serial": serial,
            }],
            owner_id="user-bob",
            username="bob",
            source_type="local-reboot",
            source_id=source,
            ttl_seconds=3600,
            allow_existing_source=False,
        )
        assert acquired
        request.state.successor_id = rows[0]["id"]
        return SimpleNamespace(status_code=200)

    with patch.object(operation_claims, "device_lock_manager", manager), patch.object(
        support, "device_lock_manager", manager
    ), patch.object(support, "audit_device_operation"):
        asyncio.run(operation(alice, "SERIAL-1"))

    active = manager.registry.active_claim(device_key)
    assert active is not None
    assert active["id"] == alice.state.successor_id


def test_mutation_guard_does_not_run_handler_when_no_device_resolves():
    called = []

    @support.device_mutation_guard("reboot", device_argument="serial")
    async def operation(request, serial):
        called.append(serial)
        return "ran"

    for serial in ("", "   ", None):
        response = asyncio.run(operation(authenticated_request("user-alice", "alice"), serial))
        assert response.status_code == 400
        assert response.body
    assert called == []


def _bootloader_borrow_env(tmp_path):
    """隔离 ClusterRepository 与设备锁注册表同库：真实 DeviceResources。

    Worker 在册设备 SERIAL-A(usb 1-3)/SERIAL-B(usb 1-4) 由同一 owner 的
    预约 run-1 持有；直连 Bootloader 操作应只借用被请求的设备并连同
    同组设备和物理端口一起预启用到期隔离。
    """
    claims_path = tmp_path / "claims.sqlite3"
    manager = DeviceLockManager(claims_path, local_worker_id="ats-worker-controller")
    repository = ClusterRepository(tmp_path / "cluster.sqlite3", claim_db_path=claims_path)
    repository.register_worker({
        "worker_id": "ats-worker-controller",
        "name": "controller",
        "hostname": "controller",
    })
    repository.heartbeat("ats-worker-controller", {"devices": [
        {"serial": "SERIAL-A", "state": "available", "properties": {"usb": "1-3"}},
        {"serial": "SERIAL-B", "state": "available", "properties": {"usb": "1-4"}},
    ]})
    repository.reserve_devices(
        "ats-worker-controller", ["SERIAL-A", "SERIAL-B"],
        owner_id="user-alice", source_id="run-1",
    )
    reservation = repository.get_reservation_by_source("run-1")
    claim_source = f"reservation:{reservation['id']}"
    return manager, repository, claim_source


def _patch_bootloader_borrow(manager, repository):
    cluster = SimpleNamespace(devices=DeviceResources(repository))
    return patch.object(operation_claims, "device_lock_manager", manager), patch.object(
        operation_claims, "get_cluster_service", return_value=cluster,
    ), patch.object(
        operation_claims, "get_local_worker_id", return_value="ats-worker-controller",
    )


def test_lease_token_selection_requires_the_exact_device(tmp_path):
    """每台设备必须用自己那份占用凭证；不得回退到 tokens[0]。"""
    from features.devices.operations.api import _lease_token_for_device
    from foundation.web.error_model import ApiError

    manager = DeviceLockManager(tmp_path / "claims.sqlite3", local_worker_id="ats-worker-controller")
    request = authenticated_request("user-alice", "alice")
    request.state.device_lease_tokens = [{
        "lease_id": "lease-1",
        "device_id": "ats-worker-controller:SERIAL-1",
        "generation": 3,
        "owner_id": "user-alice",
    }]
    request.state.device_claim_source_id = "operation:factory_reset:abc"
    with patch("features.devices.operations.api.device_lock_manager", manager):
        assert _lease_token_for_device(request, "SERIAL-1") == (
            "lease-1", 3, "operation:factory_reset:abc",
        )
        with pytest.raises(ApiError) as missing:
            _lease_token_for_device(request, "SERIAL-2")
    assert missing.value.status_code == 409


def test_factory_reset_borrow_shares_bootloader_target_and_alias_protection(tmp_path):
    """直连 factory_reset 借用预约：与 bootloader 共用目标/物理别名保护。

    借用时必须把被请求设备及其 USB 端口别名一起提升为到期隔离，
    否则预约 TTL 过期后正在擦除的设备会被当作空闲设备再次分配。
    """
    manager, repository, claim_source = _bootloader_borrow_env(tmp_path)
    alice = authenticated_request("user-alice", "alice")
    manager_patch, cluster_patch, worker_patch = _patch_bootloader_borrow(manager, repository)
    with manager_patch, cluster_patch, worker_patch:
        source_id, records, conflict = support.acquire_device_operation_claim(
            alice, ["SERIAL-A"], "factory_reset",
        )
        assert conflict is None
        assert source_id == ""
        assert [row["source_id"] for row in records] == [claim_source]
        assert manager.registry.active_claim(
            "ats-worker-controller:SERIAL-A"
        )["expiry_risk"] == "confirm_exit"
        assert manager.registry.active_claim(
            "ats-worker-controller:@usb:1-3"
        )["expiry_risk"] == "confirm_exit"
        assert manager.registry.active_claim(
            "ats-worker-controller:SERIAL-B"
        )["expiry_risk"] == "confirm_exit"

    with sqlite3.connect(tmp_path / "claims.sqlite3") as conn:
        conn.execute("UPDATE device_claims SET expires_at='2000-01-01T00:00:00Z'")
    assert {
        row["device_key"]: row["status"]
        for row in manager.registry.list_active(include_isolated=True)
    } == {
        "ats-worker-controller:SERIAL-A": "review_required",
        "ats-worker-controller:@usb:1-3": "review_required",
        "ats-worker-controller:SERIAL-B": "review_required",
        "ats-worker-controller:@usb:1-4": "review_required",
    }


def test_factory_reset_borrow_without_alias_lease_is_refused(tmp_path):
    """别名租约已丢失时整笔拒绝：不授权任何擦除副作用。"""
    manager, repository, _claim_source = _bootloader_borrow_env(tmp_path)
    alias = manager.registry.active_claim("ats-worker-controller:@usb:1-3")
    assert manager.registry.release_lease_if_current(
        alias["device_key"], alias["id"], alias["generation"], alias["source_id"],
    )
    alice = authenticated_request("user-alice", "alice")
    manager_patch, cluster_patch, worker_patch = _patch_bootloader_borrow(manager, repository)
    with manager_patch, cluster_patch, worker_patch:
        source_id, records, conflict = support.acquire_device_operation_claim(
            alice, ["SERIAL-A"], "factory_reset",
        )
    assert source_id == ""
    assert records == []
    assert conflict.status_code == 409
    assert getattr(alice.state, "device_lease_tokens", []) == []
    assert not getattr(alice.state, "retain_device_lock", False)


def test_bootloader_borrow_arms_exit_confirmation_before_expiry(tmp_path):
    """直连 Bootloader 借用预约：目标与物理别名先进入到期隔离。

    预约 TTL 过期后，同组设备与端口一起隔离，操作授权仍限于 SERIAL-A。
    """
    manager, repository, claim_source = _bootloader_borrow_env(tmp_path)
    alice = authenticated_request("user-alice", "alice")
    manager_patch, cluster_patch, worker_patch = _patch_bootloader_borrow(manager, repository)
    with manager_patch, cluster_patch, worker_patch:
        source_id, records, conflict = support.acquire_device_operation_claim(
            alice, ["SERIAL-A"], "bootloader-lock",
        )
        assert conflict is None
        # 纯借用：不产生本次操作的新占用，token 只携带预约租约。
        assert source_id == ""
        assert [row["source_id"] for row in records] == [claim_source]
        assert alice.state.device_lease_tokens == [{
            "lease_id": records[0]["id"],
            "device_id": "ats-worker-controller:SERIAL-A",
            "generation": records[0]["generation"],
            "owner_id": "user-alice",
        }]
        assert manager.registry.active_claim(
            "ats-worker-controller:SERIAL-A"
        )["expiry_risk"] == "confirm_exit"
        assert manager.registry.active_claim(
            "ats-worker-controller:@usb:1-3"
        )["expiry_risk"] == "confirm_exit"
        assert manager.registry.active_claim(
            "ats-worker-controller:SERIAL-B"
        )["expiry_risk"] == "confirm_exit"

    with sqlite3.connect(tmp_path / "claims.sqlite3") as conn:
        conn.execute("UPDATE device_claims SET expires_at='2000-01-01T00:00:00Z'")
    isolated = manager.registry.list_active(include_isolated=True)
    assert {row["device_key"]: row["status"] for row in isolated} == {
        "ats-worker-controller:SERIAL-A": "review_required",
        "ats-worker-controller:@usb:1-3": "review_required",
        "ats-worker-controller:SERIAL-B": "review_required",
        "ats-worker-controller:@usb:1-4": "review_required",
    }


def test_bootloader_protect_failure_releases_only_the_new_occupation(tmp_path):
    """保护失败（别名租约已丢失）：只释放本次请求的新占用，预约保留。"""
    manager, repository, claim_source = _bootloader_borrow_env(tmp_path)
    # 模拟别名已被并发操作或接管释放：保护入口必须拒绝整笔请求。
    alias = manager.registry.active_claim("ats-worker-controller:@usb:1-3")
    assert manager.registry.release_lease_if_current(
        alias["device_key"], alias["id"], alias["generation"], alias["source_id"],
    )
    alice = authenticated_request("user-alice", "alice")
    manager_patch, cluster_patch, worker_patch = _patch_bootloader_borrow(manager, repository)
    with manager_patch, cluster_patch, worker_patch:
        source_id, records, conflict = support.acquire_device_operation_claim(
            alice, ["SERIAL-A", "SERIAL-C"], "bootloader-lock",
        )
    # 请求整体失败：无来源、无 token、无保留锁标记。
    assert source_id == ""
    assert records == []
    assert conflict.status_code == 409
    assert getattr(alice.state, "device_lease_tokens", []) == []
    assert not getattr(alice.state, "retain_device_lock", False)
    # 本次在空闲设备上的新占用已回滚。
    assert manager.registry.active_claim("ats-worker-controller:SERIAL-C") is None
    # 预约本体未被触碰：A/B 仍由 run-1 持有。
    assert manager.registry.active_claim(
        "ats-worker-controller:SERIAL-A"
    )["source_id"] == claim_source
    assert manager.registry.active_claim(
        "ats-worker-controller:SERIAL-B"
    )["source_id"] == claim_source
