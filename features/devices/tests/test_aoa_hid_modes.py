"""AOA recover must pass profile HID mode through the existing dispatch port."""
from types import SimpleNamespace

import pytest

from tests.aoa_fixtures import verified_mapping
from tests.support.cluster_doubles import service_double

from .test_aoa_profiles import environment as environment


@pytest.fixture(autouse=True)
def target_inventory(monkeypatch):
    context = verified_mapping().context
    repository = SimpleNamespace(resolve_worker_device=lambda worker, device: (
        {"properties": {"aoa_context": context}} if worker == "w" and device == "ABC" else None))
    monkeypatch.setattr("features.devices.aoa.mapping_service.get_cluster_service",
                        lambda: service_double(repository=repository))


@pytest.mark.parametrize("metadata,mode,settle", [({}, "pointer", 2),
    ({"hid_session_mode": "per_command"}, "pointer", 2),
    ({"hid_touch_mode": "direct", "hid_settle_seconds": 4}, "direct", 4),
    ({"calibration": {"context": {"version": 2}}}, "direct", 2)])
def test_recover_preserves_hid_mode(environment, monkeypatch, metadata, mode, settle):
    from features.devices.aoa import api as aoa_api

    monkeypatch.setattr(aoa_api, "require_human_principal", lambda request: None)
    monkeypatch.setattr(aoa_api, "principal_owner_id", lambda request: "owner-1")
    captured = {}

    async def submit(request, payload):
        captured.update(payload)
        return {"success": True}

    monkeypatch.setattr(aoa_api.cluster_port, "submit_device_action", submit)
    response = environment.post("/api/devices/aoa/recover", json={
        "worker_id": "w", "device": "ABC", "commands": ["click 180 525"], "metadata": metadata})
    assert response.status_code == 200, response.text
    assert captured["aoa_hid_touch_mode"] == mode
    assert captured["aoa_hid_settle_seconds"] == settle
    assert captured["aoa_commands"] == ["click 180 525"]
    assert captured["aoa_hid_session_mode"] == metadata.get("hid_session_mode", "continuous")


def test_recover_explains_unverified_mapping_without_dispatch(environment, monkeypatch):
    from features.devices.aoa import api as aoa_api

    monkeypatch.setattr(aoa_api, "require_human_principal", lambda request: None)
    monkeypatch.setattr(aoa_api, "principal_owner_id", lambda request: "owner-1")
    monkeypatch.setattr(aoa_api, "replay_mapping_options", lambda *args, **kwargs: {
        "aoa_mapping_policy": "unsupported",
    })

    async def submit(*args, **kwargs):
        pytest.fail("A tap with an unverified mapping must not be dispatched")

    monkeypatch.setattr(aoa_api.cluster_port, "submit_device_action", submit)
    response = environment.post("/api/devices/aoa/recover", json={
        "worker_id": "w", "device": "ABC", "commands": ["click 180 525"],
    })

    assert response.status_code == 409, response.text
    assert response.json()["details"]["reason"] == "aoa_mapping_not_verified"
    assert "触摸标定" in response.json()["next_actions"][0]["action"]


def test_recover_forwards_embedded_mapping_and_source_context(environment, monkeypatch):
    from features.devices.aoa import api as aoa_api
    from foundation.aoa.calibration import five_point_calibration_points, mapping_from_samples

    monkeypatch.setattr(aoa_api, "require_human_principal", lambda request: None)
    monkeypatch.setattr(aoa_api, "principal_owner_id", lambda request: "owner-1")
    captured = {}

    async def submit(request, payload):
        captured.update(payload)
        return {"success": True}

    monkeypatch.setattr(aoa_api.cluster_port, "submit_device_action", submit)
    context = verified_mapping().context
    mapping = mapping_from_samples(
        "direct",
        [((x, y), (x * 2.2, y * 2.2)) for x, y in five_point_calibration_points(360, 640)],
        context=context, display_pixels=(800, 1280),
        validation_samples=[((120, 213), (264, 468.6)), ((240, 427), (528, 939.4))],
    ).to_dict()
    response = environment.post("/api/devices/aoa/recover", json={
        "worker_id": "w", "device": "ABC", "commands": ["click 180 320"],
        "device_context": context,
        "metadata": {"hid_touch_mode": "direct", "calibration": {
            "context": context, "mapping": mapping}},
    })
    assert response.status_code == 200, response.text
    assert captured["aoa_touch_mapping"] == mapping
    assert captured["aoa_source_touch_mapping"] == mapping


def test_recover_multi_device_dispatches_independent_commands(environment, monkeypatch):
    from features.devices.aoa import api as aoa_api

    monkeypatch.setattr(aoa_api, "require_human_principal", lambda request: None)
    monkeypatch.setattr(aoa_api, "principal_owner_id", lambda request: "owner-1")
    monkeypatch.setattr(aoa_api, "trusted_target_context", lambda w, d: {"serial": d})
    monkeypatch.setattr(aoa_api, "replay_mapping_options", lambda *args, **kwargs: {
        "aoa_mapping_policy": "pointer",
    })
    dispatched: list[dict] = []

    async def submit(request, payload):
        dispatched.append(dict(payload))
        return {"accepted": True, "command_id": f"cmd-{payload['devices'][0]}"}

    monkeypatch.setattr(aoa_api.cluster_port, "submit_device_action", submit)
    response = environment.post("/api/devices/aoa/recover", json={
        "worker_id": "w",
        "devices": ["RK3588GMS3", "RK3588GMS9", "RK3588GMS3"],
        "commands": ["click 180 525"],
        "playback_control_id": "pb-batch",
    })
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["accepted"] is True
    assert [item["device"] for item in data["results"]] == ["RK3588GMS3", "RK3588GMS9"]
    assert [p["devices"] for p in dispatched] == [["RK3588GMS3"], ["RK3588GMS9"]]
    assert dispatched[0]["playback_control_id"] != dispatched[1]["playback_control_id"]


def test_recover_multi_device_rejects_all_when_any_mapping_unverified(environment, monkeypatch):
    from features.devices.aoa import api as aoa_api

    monkeypatch.setattr(aoa_api, "require_human_principal", lambda request: None)
    monkeypatch.setattr(aoa_api, "principal_owner_id", lambda request: "owner-1")
    monkeypatch.setattr(aoa_api, "trusted_target_context", lambda w, d: {"serial": d})
    monkeypatch.setattr(
        aoa_api,
        "replay_mapping_options",
        lambda metadata, ctx, *args, **kwargs: {
            "aoa_mapping_policy": "unsupported" if ctx["serial"] == "BAD" else "pointer",
        },
    )

    async def submit(*args, **kwargs):
        pytest.fail("Unverified device in batch must block dispatch for the whole batch")

    monkeypatch.setattr(aoa_api.cluster_port, "submit_device_action", submit)
    response = environment.post("/api/devices/aoa/recover", json={
        "worker_id": "w",
        "devices": ["ABC", "BAD"],
        "commands": ["click 180 525"],
    })
    assert response.status_code == 409, response.text
    assert response.json()["details"]["reason"] == "aoa_mapping_not_verified"
    assert response.json()["details"]["devices"] == ["BAD"]


def test_recover_multi_device_isolates_per_device_submit_conflict(environment, monkeypatch):
    from features.devices.aoa import api as aoa_api

    monkeypatch.setattr(aoa_api, "require_human_principal", lambda request: None)
    monkeypatch.setattr(aoa_api, "principal_owner_id", lambda request: "owner-1")
    monkeypatch.setattr(aoa_api, "trusted_target_context", lambda w, d: {"serial": d})
    monkeypatch.setattr(aoa_api, "replay_mapping_options", lambda *args, **kwargs: {
        "aoa_mapping_policy": "pointer",
    })

    async def submit(request, payload):
        dev = payload["devices"][0]
        if dev == "BUSY":
            raise aoa_api.ApiError.conflict("设备占用冲突", details={"reason": "device_busy"})
        return {"accepted": True, "command_id": f"cmd-{dev}"}

    monkeypatch.setattr(aoa_api.cluster_port, "submit_device_action", submit)
    response = environment.post("/api/devices/aoa/recover", json={
        "worker_id": "w",
        "devices": ["OK1", "BUSY"],
        "commands": ["home"],
    })
    assert response.status_code == 200, response.text
    results = {item["device"]: item for item in response.json()["results"]}
    assert results["OK1"]["accepted"] is True
    assert results["BUSY"]["accepted"] is False
    assert results["BUSY"]["details"]["reason"] == "device_busy"
