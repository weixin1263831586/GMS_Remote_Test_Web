from types import SimpleNamespace
from unittest.mock import patch

import pytest

from features.auth import access as auth_access
from features.devices.serial import access as serial_console_access
from features.devices.serial import api as serial_console_api
from features.devices.serial.service import SerialConsoleService
from foundation.devices.locks import DeviceLockManager


def test_serial_write_uses_live_permission_and_never_inherits_machine_elevation():
    user = SimpleNamespace(role="user", has_permission=lambda _: False)
    connection = SimpleNamespace(state=SimpleNamespace(auth_method="session"))
    with patch.object(auth_access, "is_elevated", side_effect=[False, True, False]) as elevated:
        assert not serial_console_api._websocket_can_write(connection, user)
        assert serial_console_api._websocket_can_write(connection, user)
        assert not serial_console_api._websocket_can_write(connection, user)
        assert elevated.call_count == 3
        elevated.assert_called_with(connection, revalidate_session=True)
    with patch.object(auth_access, "is_elevated", return_value=True) as elevated:
        connection.state.auth_method = "agent_token"
        assert not auth_access.has_permission(connection, user, "devices.inventory")
        connection.state.auth_method = "machine_authority"
        assert not auth_access.has_permission(connection, user, "devices.inventory")
        elevated.assert_not_called()


def test_availability_confidence_distinguishes_present_open_and_output():
    worker_id = "ats-worker-controller"
    base = {
        "port_key": "p1",
        "online": True,
        "binding": {"device_id": "D1", "worker_id": worker_id},
    }
    with patch.object(
        serial_console_access, "get_local_worker_id", return_value=worker_id
    ):
        present = serial_console_access.device_serial_availability(
            [base], device_id="D1", worker_id=worker_id
        )
        opened = serial_console_access.device_serial_availability(
            [{**base, "capture_active": True}], device_id="D1", worker_id=worker_id
        )
        output = serial_console_access.device_serial_availability(
            [{**base, "capture_active": True, "last_output_at": "now"}],
            device_id="D1",
            worker_id=worker_id,
        )
    assert present["confidence"] == "explicit_binding"
    assert opened["confidence"] == "open_verified"
    assert output["confidence"] == "output_verified"


def test_writer_claim_fences_the_bound_device():
    user = SimpleNamespace(
        resource_owner_id="owner-1", username="operator", actor_id="user-1"
    )
    port = {
        "port_key": "p1",
        "binding": {
            "device_id": "D1",
            "worker_id": "ats-worker-controller",
            "identity_verified": True,
        },
    }
    record = {"device_key": "ats-worker-controller:D1", "id": "claim-1"}
    with patch.object(
        serial_console_access.device_lock_manager,
        "lock_devices",
        return_value=(True, [record]),
    ) as lock_devices, patch.object(
        serial_console_access, "audit_console_event"
    ), patch.object(
        serial_console_access,
        "get_local_worker_id",
        return_value="ats-worker-controller",
    ):
        claim = serial_console_access.acquire_writer_claim(user, port)
    assert claim.device_id == "D1"
    assert claim.device_key == "ats-worker-controller:D1"
    assert lock_devices.call_args.kwargs["allow_existing_source"] is False


def test_stale_writer_cannot_write_or_release_a_newer_claim(tmp_path, monkeypatch):
    """A lost serial writer must not emit bytes or drop the successor claim."""
    manager = DeviceLockManager(
        tmp_path / "claims.sqlite3", local_worker_id="ats-worker-controller"
    )
    monkeypatch.setattr(serial_console_access, "device_lock_manager", manager)
    monkeypatch.setattr(
        serial_console_access, "get_local_worker_id", lambda: "ats-worker-controller"
    )
    monkeypatch.setattr(serial_console_access, "audit_console_event", lambda *_a, **_k: None)
    service = SerialConsoleService(tmp_path / "console")
    service.store.upsert(
        "p1",
        {
            "device_id": "D1",
            "worker_id": "ats-worker-controller",
            "baudrate": 115200,
            "newline": "lf",
        },
    )
    written: list[bytes] = []

    def _write(payload: bytes) -> int:
        written.append(payload)
        return len(payload)

    service._runtime("p1").handle = SimpleNamespace(write=_write)
    port = {
        "port_key": "p1",
        "binding": {
            "device_id": "D1",
            "worker_id": "ats-worker-controller",
            "identity_verified": True,
        },
    }
    alice = SimpleNamespace(resource_owner_id="alice", username="alice", actor_id="alice")
    bob = SimpleNamespace(resource_owner_id="bob", username="bob", actor_id="bob")
    alice_claim = serial_console_access.acquire_writer_claim(alice, port)
    assert service.write("p1", "a", claim=alice_claim) == 1

    assert manager.force_unlock_device("D1")[0] is True
    bob_claim = serial_console_access.acquire_writer_claim(bob, port)
    with pytest.raises(RuntimeError, match="租约"):
        service.write("p1", "b", claim=alice_claim)
    assert written == [b"a"]

    serial_console_access.release_writer_claim(alice_claim, alice, port)
    active = manager.registry.active_claim(bob_claim.device_key)
    assert active is not None
    assert active["id"] == bob_claim.lease_id
    assert int(active["generation"]) == bob_claim.generation
    assert service.write("p1", "c", claim=bob_claim) == 1
    assert written == [b"a", b"c"]
    serial_console_access.release_writer_claim(bob_claim, bob, port)
    assert manager.registry.active_claim(bob_claim.device_key) is None


def test_writer_claim_rejects_legacy_unverified_binding():
    with patch.object(
        serial_console_access,
        "get_local_worker_id",
        return_value="ats-worker-controller",
    ), pytest.raises(RuntimeError, match="重新绑定"):
        serial_console_access.acquire_writer_claim(
            None,
            {
                "port_key": "p1",
                "binding": {
                    "device_id": "D1",
                    "worker_id": "ats-worker-controller",
                    "identity_verified": False,
                },
            },
        )
