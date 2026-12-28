"""Legacy pointer coordinates and opt-in direct touch must remain independent."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from foundation.aoa import profile as aoa_profile
from foundation.aoa.hid_mode import POINTER_TOUCH_DESCRIPTOR, hid_registrations, profile_hid_options
from tests.aoa_fixtures import verified_mapping
from worker import aoa_actions
from worker.aoa_calibration import open_calibration_surface, verify_calibration_surface

from .test_aoa_actions import _stall_usb


def test_old_profiles_default_to_pointer_and_version_two_calibration_stays_direct():
    assert profile_hid_options({}) == {"aoa_hid_touch_mode": "pointer", "aoa_hid_settle_seconds": 2,
                                       "aoa_hid_session_mode": "continuous", "aoa_mapping_policy": ""}
    assert profile_hid_options({"calibration": {"context": {"version": 2}}})["aoa_hid_touch_mode"] == "direct"
    assert profile_hid_options({"hid_touch_mode": "pointer", "calibration": {"context": {"version": 2}}})["aoa_hid_touch_mode"] == "pointer"


@pytest.mark.parametrize("metadata", [None, {}, {"calibration": None}, {"calibration": {}},
    {"calibration": {"context": None}}, {"calibration": {"context": {}}},
    {"calibration": {"context": {"version": None}}},
    {"calibration": {"context": {"version": 1}}}])
def test_unversioned_calibration_preserves_legacy_pointer_mode(metadata):
    assert profile_hid_options(metadata)["aoa_hid_touch_mode"] == "pointer"


@pytest.mark.parametrize("version", [None, 0, 1, 2, 3])
@pytest.mark.parametrize("mode", ["pointer", "direct"])
def test_explicit_mode_does_not_require_calibration_version(version, mode):
    metadata = {"hid_touch_mode": mode, "calibration": {"context": {"version": version}}}
    assert profile_hid_options(metadata)["aoa_hid_touch_mode"] == mode


@pytest.mark.parametrize("version", ["2", 2.0, True, -1, [], {}])
def test_invalid_calibration_version_is_a_validation_error(version):
    with pytest.raises(ValueError, match="context version"):
        profile_hid_options({"calibration": {"context": {"version": version}}})


@pytest.mark.parametrize("version", [2, 3])
def test_versioned_direct_calibration_keeps_its_mode(version):
    assert profile_hid_options({"calibration": {"context": {"version": version}}})["aoa_hid_touch_mode"] == "direct"


@pytest.mark.parametrize("metadata", [
    {"hid_touch_mode": "auto"}, {"hid_settle_seconds": -1}, {"hid_settle_seconds": 11},
    {"hid_settle_seconds": True}, {"hid_settle_seconds": float("nan")}, {"calibration": []},
])
def test_invalid_mode_or_wait_is_rejected(metadata):
    with pytest.raises(ValueError):
        profile_hid_options(metadata)


@pytest.mark.parametrize("mode", ["pointer", "direct"])
def test_descriptor_and_525_coordinate_are_preserved_after_input_device_settles(monkeypatch, mode):
    state = {"registered": [], "events": []}
    _stall_usb(monkeypatch, state, set())
    transfer = aoa_actions._transfer
    timeline = []

    def record(device, request, value=0, index=0, data=b""):
        if request == aoa_profile.AOA_ACCESSORY_SET_HID_REPORT_DESC:
            timeline.append(("descriptor", value, bytes(data)))
        if request == aoa_profile.AOA_ACCESSORY_SEND_HID_EVENT:
            timeline.append(("input", value, bytes(data)))
        return transfer(device, request, value, index, data)

    monkeypatch.setattr(aoa_actions, "_transfer", record)
    result = aoa_actions.run_aoa_sequence("partial-hid-device", ["click 180 525", "back"],
        touch_mode=mode, hid_settle_seconds=3, sleep=lambda seconds: timeline.append(("sleep", seconds)))
    descriptors = [event for event in timeline if event[0] == "descriptor"]
    touch = next(event[2] for event in descriptors if event[1] == 3)
    assert touch == (POINTER_TOUCH_DESCRIPTOR if mode == "pointer" else aoa_profile.TOUCH_SCREEN_HID_DESCRIPTOR)
    first_input = next(index for index, event in enumerate(timeline) if event[0] == "input")
    assert timeline[first_input][2] == aoa_profile.touch_report(True, 180, 525)
    last_descriptor = max(index for index, event in enumerate(timeline) if event[0] == "descriptor")
    assert ("sleep", 3) in timeline[last_descriptor + 1:first_input]
    assert [event[1] for event in descriptors] == [3, 2]
    assert result["hid_touch_mode"] == mode
    assert result["commands_executed"] == 2


def test_modes_have_distinct_descriptors_and_the_same_hid_ids():
    pointer = dict(hid_registrations("pointer"))
    direct = dict(hid_registrations("direct"))
    assert pointer.keys() == direct.keys()
    assert pointer[3] != direct[3] and pointer[1] == direct[1] and pointer[2] == direct[2]
    assert b"\xa1\x00" in pointer[3] and b"\x09\x51" not in pointer[3]


def test_cross_mode_touch_calibration_is_rejected():
    with pytest.raises(ValueError, match="another HID mode"):
        aoa_profile.parse_record_input_action({"action": "tap", "x": 10, "y": 10,
            "hid_touch_mode": "pointer", "scale_x": 3.3, "scale_y": 3,
            "calibration_context": {"version": aoa_profile.AOA_TOUCH_CALIBRATION_VERSION,
                                    "model": "RK", "display": [1200, 1920],
                                    "rotation": 0, "hid_touch_mode": "direct"}})


FOCUS = "mTopFocusedDisplayId=0\nmCurrentFocus=Window{123 u0 com.gms.remote.aoacalibration/.CalibrationActivity}\n"


@pytest.mark.parametrize("output", [
    "Status: ok", FOCUS.replace("DisplayId=0", "DisplayId=1"),
    FOCUS.replace("com.gms.remote.aoacalibration/.CalibrationActivity", "com.android.systemui/.Dialog"),
    FOCUS + "mKeyguardShowing=true", FOCUS + "mShowingLockscreen=true",
    FOCUS + "mCurrentFocus=Window{222 u0 android/.PermissionDialog}",
])
def test_focus_requires_the_expected_activity_display_and_unlocked_window(output):
    adb = Mock(return_value=SimpleNamespace(stdout=output, stderr="", returncode=0))
    with pytest.raises(ValueError, match="前台"):
        verify_calibration_surface("ABC", adb)


def test_launch_checks_focus_instead_of_trusting_status_ok():
    adb = Mock(side_effect=[SimpleNamespace(stdout="Status: ok", stderr="", returncode=0),
                           SimpleNamespace(stdout=FOCUS, stderr="", returncode=0)])
    open_calibration_surface("ABC", adb)
    assert adb.call_args.args[1:] == ("shell", "dumpsys", "window")
    assert "--display" in adb.call_args_list[0].args


def test_full_activity_component_is_accepted():
    adb = Mock(return_value=SimpleNamespace(stdout=FOCUS.replace(
        "/.CalibrationActivity", "/com.gms.remote.aoacalibration.CalibrationActivity"), stderr="", returncode=0))
    verify_calibration_surface("ABC", adb)


@pytest.mark.parametrize("lost_after_registration", [False, True])
def test_overlay_prevents_probe_input_and_does_not_reset_usb_before_setup(monkeypatch, lost_after_registration):
    transfers = []
    windows = [FOCUS, FOCUS.replace("/.CalibrationActivity", "/.CoveredActivity")]

    def adb(*args, **kwargs):
        if args[1:] == ("shell", "dumpsys", "window"):
            text = windows.pop(0) if lost_after_registration else "mCurrentFocus=null"
        else:
            text = "Status: ok"
        return SimpleNamespace(stdout=text, stderr="", returncode=0)

    configure, reset, restore, adb_state = Mock(return_value=object()), Mock(), Mock(return_value=True), Mock(return_value={"adb_recovered": True})
    monkeypatch.setattr(aoa_actions, "_usb", lambda: (None, SimpleNamespace(dispose_resources=Mock())))
    monkeypatch.setattr(aoa_actions, "_adb_run", adb)
    monkeypatch.setattr(aoa_actions, "_configure_accessory", configure)
    monkeypatch.setattr(aoa_actions, "_detach_kernel_drivers", Mock())
    monkeypatch.setattr(aoa_actions, "_register_all_hid", Mock())
    monkeypatch.setattr(aoa_actions, "_transfer", lambda *args: transfers.append(args) or 0)
    monkeypatch.setattr(aoa_actions, "_reset_usb", reset)
    monkeypatch.setattr(aoa_actions, "_ensure_native_mode", restore)
    monkeypatch.setattr(aoa_actions, "_wait_adb_state", adb_state)
    assert aoa_actions._calibrate_touch_affine("ABC", 800, 1280, lambda _: None,
        "direct", context=verified_mapping().context) is None
    assert not any(args[1] == 57 and args[-1][0] == 3 for args in transfers)
    assert configure.call_count == int(lost_after_registration)
    assert reset.call_count == int(lost_after_registration)
    assert restore.call_count == int(lost_after_registration)
    assert adb_state.call_count == int(lost_after_registration)


def _decode_hid_input_fields(descriptor):
    """Decode the HID short items used here, including field offsets and collections."""
    global_state = {}
    usages, collections, fields = [], [], []
    offset = cursor = 0
    while cursor < len(descriptor):
        prefix = descriptor[cursor]
        size = (0, 1, 2, 4)[prefix & 3]
        kind, tag = (prefix >> 2) & 3, prefix >> 4
        value = int.from_bytes(descriptor[cursor + 1:cursor + 1 + size], 'little')
        cursor += 1 + size
        if kind == 1:
            global_state[tag] = value
        elif kind == 2 and tag == 0:
            usages.append((global_state[0], value))
        elif kind == 0:
            if tag == 10:
                collections.append((value, usages[-1]))
            elif tag == 12:
                collections.pop()
            elif tag == 8:
                width, count = global_state[7], global_state[9]
                for index in range(count):
                    fields.append({'usage': usages[min(index, len(usages) - 1)],
                                   'offset': offset, 'width': width, 'flags': value,
                                   'maximum': global_state[2], 'collections': tuple(collections)})
                    offset += width
            usages = []
    assert not collections
    return fields, offset


def test_touch_descriptor_declares_direct_single_contact_and_preserves_wire_format():
    fields, bits = _decode_hid_input_fields(aoa_profile.TOUCH_SCREEN_HID_DESCRIPTOR)
    assert bits == 40  # Preserve existing five-byte reports and profile coordinates.
    assert {f['collections'][0] for f in fields} == {(1, (0x0D, 0x04))}
    assert {f['collections'][1] for f in fields} == {(2, (0x0D, 0x22))}
    by_usage = {f['usage']: f for f in fields}
    # Contact Identifier selects Linux hid-multitouch, whose touchscreen
    # application is direct input; Application collection alone is insufficient.
    contact = by_usage[(0x0D, 0x51)]
    assert contact['offset'] == 2 and contact['width'] == 6 and contact['flags'] == 2
    assert by_usage[(0x01, 0x30)]['maximum'] == 360
    assert by_usage[(0x01, 0x31)]['maximum'] == 640
    assert not any(f['flags'] & 4 for f in fields)  # No relative pointer axes.
    for down in (False, True):
        report = aoa_profile.touch_report(down, 180, 450)
        raw = int.from_bytes(report, 'little')
        values = {f['usage']: (raw >> f['offset']) & ((1 << f['width']) - 1) for f in fields}
        assert values == {(0x0D, 0x32): int(down), (0x0D, 0x42): int(down),
                          (0x0D, 0x51): 0, (0x01, 0x30): 180, (0x01, 0x31): 450}


@pytest.mark.parametrize('commands,channels', [
    (['click 180 450', 'sleep 100'], [3]),
    (['click 180 450', 'back', 'swipe 180 500 500 180 100'], [3, 2]),
    (['key TAB ENTER', 'write test'], [1]),
    (['wake'], [2]),
    (['sleep 100'], []),
])
def test_only_required_channels_are_registered_before_input(monkeypatch, commands, channels):
    state = {'registered': [], 'events': []}
    _stall_usb(monkeypatch, state, stall_channels=set())
    observed = []
    result = aoa_actions.run_aoa_sequence(
        'partial-hid-device', commands, sleep=lambda _: None,
        on_event=lambda event: observed.append(list(state['registered'])))
    assert result['commands_executed'] == len(commands)
    assert state['registered'] == channels
    assert all(value == channels for value in observed)  # No device added at step 53.


def test_old_pointer_calibration_is_rejected_before_record_input():
    with pytest.raises(ValueError, match='calibration_context'):
        aoa_profile.parse_record_input_action({
            'action': 'tap', 'x': 180, 'y': 450, 'scale_x': 2.2, 'scale_y': 2.2,
            'calibration_context': {'version': 1, 'model': 'Box', 'display': [800, 1280], 'rotation': 0},
        })
