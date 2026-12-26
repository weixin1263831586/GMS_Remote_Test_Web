"""Reproduce the wizard-to-launcher USB transition before swipe command 19."""
from types import SimpleNamespace

import pytest

from foundation.aoa import profile as aoa_profile
from worker import aoa_actions
from worker.aoa_usb import bind_usb


class UsbGoneError(OSError):
    backend_error_code = -4

    def __init__(self):
        super().__init__(19, 'No such device')


class UsbIoError(OSError):
    backend_error_code = -1

    def __init__(self):
        super().__init__(5, 'Input/Output Error')


class UsbFixture:
    def __init__(self, monkeypatch, transition='native', fail_report=0):
        self.now = 100.0
        self.current_step = 0
        self.events = []
        self.disposed = []
        self.transition = transition
        self.fail_report = fail_report
        self.validate = lambda: None
        self.devices = []
        self.current = self.make_device(5, accessory=True)
        self.original = self.current
        self.core = SimpleNamespace(USBError=UsbGoneError, find=lambda **_: [self.current] if self.current else [])
        self.util = SimpleNamespace(dispose_resources=self.disposed.append)
        monkeypatch.setattr(aoa_actions, '_usb', lambda: (self.core, self.util))
        monkeypatch.setattr(aoa_actions.time, 'monotonic', lambda: self.now)
        monkeypatch.setattr(aoa_actions.time, 'sleep', self.sleep)

    def make_device(self, address, *, accessory=False, serial='SERIAL', ports=(6,)):
        fixture = self

        class Device:
            bus = 1
            port_numbers = ports
            serial_number = serial
            idVendor = 0x18D1 if accessory else 0x2207  # noqa: N815
            idProduct = 0x2D00 if accessory else 0x0007  # noqa: N815

            def __init__(self):
                self.address = address
                self.alive = True
                self.touch_reports = []
                self.registered = []
                self.resets = 0
                self.report_count = 0

            def get_active_configuration(self):
                return SimpleNamespace(bNumInterfaces=0)

            def reset(self):
                if not self.alive:
                    raise UsbGoneError()
                self.resets += 1
                self.alive = False
                fixture.current = fixture.make_device(self.address + 1)

            def ctrl_transfer(self, kind, request, value, index, data, timeout):
                if not self.alive:
                    raise UsbGoneError()
                if kind == 0x80 and request == 6:
                    return bytes([18, 1] + [0] * 16)
                if request == 51:
                    return b'\x02\x00'
                if request == 53:
                    self.alive = False
                    fixture.current = fixture.make_device(self.address + 1, accessory=True)
                if request == 54:
                    self.registered.append(value)
                if request == 57 and value == aoa_profile.AOA_HID_TOUCH_SCREEN:
                    if fixture.current_step == 19:
                        self.report_count += 1
                        if self.report_count == fixture.fail_report:
                            self.alive = False
                            fixture.current = fixture.make_device(self.address + 1)
                            raise UsbGoneError()
                    self.touch_reports.append(bytes(data))
                return len(data) if isinstance(data, bytes) else 0

        result = Device()
        self.devices.append(result)
        return result

    def sleep(self, seconds):
        self.now += seconds

    def event(self, event):
        self.events.append(event)
        self.current_step = event['index']
        if event['phase'] == 'completed' and event['index'] == 18 and self.transition:
            self.original.alive = False
            if self.transition == 'unplugged':
                self.current = None
            else:
                self.current = self.make_device(
                    5 if self.transition == 'same-address' else 6,
                    accessory=self.transition in {'accessory', 'same-address'},
                    serial='replacement' if self.transition == 'replacement' else 'SERIAL',
                    ports=(7,) if self.transition == 'wrong-port' else (6,))

    def run(self, control_id=''):
        commands = ['click 180 520', 'sleep 2000'] * 9 + ['swipe 180 480 500 180 100']
        with bind_usb('1-6', self.validate):
            return aoa_actions.run_aoa_sequence('SERIAL', commands, sleep=self.sleep,
                                               on_event=self.event, control_id=control_id)


@pytest.mark.parametrize('still_accessory,wrong_port', [(False, False), (True, False), (False, True)])
def test_final_native_usb_verification_resolves_reset_handle_error_without_replaying_input(monkeypatch, still_accessory, wrong_port):
    usb = UsbFixture(monkeypatch)
    reset = aoa_actions._reset_usb
    waits = []

    def stale_reset(device):
        reset(device)
        if still_accessory:
            usb.current = usb.make_device(8, accessory=True)
        if wrong_port:
            usb.current.port_numbers = (7,)
        raise OSError(2, 'Entity not found')

    def adb_ready(serial, timeout):
        waits.append((serial, timeout))
        return {'adb_state': 'device', 'adb_recovered': True, 'usb_port_path': '1-6'}

    monkeypatch.setattr(aoa_actions, '_reset_usb', stale_reset)
    monkeypatch.setattr(aoa_actions, '_ensure_native_mode', lambda *_: False)
    monkeypatch.setattr(aoa_actions, '_wait_adb_state', adb_ready)
    with bind_usb('1-6', usb.validate):
        result = aoa_actions.run_aoa_sequence('SERIAL', ['click 180 520'], wait_adb_seconds=60, sleep=usb.sleep)
    assert waits == [('SERIAL', 60)]
    assert result['commands_executed'] == 1
    reports = [report for device in usb.devices for report in device.touch_reports]
    assert reports == [aoa_profile.touch_report(True, 180, 520), aoa_profile.touch_report(False, 180, 520),
                       aoa_profile.touch_report(False, 0, 0)]
    assert sum(device.resets for device in usb.devices) == 1
    restored = not still_accessory and not wrong_port
    assert result['success'] is restored
    assert result['native_mode_restored'] is restored
    if not restored:
        assert result['cleanup_errors'] and result['reconcile_required'] is True
    else:
        assert result['cleanup_errors'] == [] and result['reconcile_required'] is False
        assert [item['step'] for item in result['cleanup_warnings']] == ['reset_usb', 'restore_native_mode']


@pytest.mark.parametrize('transition', ['native', 'accessory', 'same-address'])
def test_step_19_rebuilds_before_swipe_without_replaying_completed_clicks(monkeypatch, transition):
    usb = UsbFixture(monkeypatch, transition)
    result = usb.run()
    assert result['success'] is True and result['commands_executed'] == 19
    assert result['usb_reconnections'] == 1
    assert usb.original in usb.disposed and usb.original.resets == 0
    assert len(usb.original.touch_reports) == 18  # Nine clicks, each down and up.
    active = next(device for device in usb.devices[1:] if device.registered)
    expected = [aoa_profile.touch_report(down, x, y)
                for down, x, y in aoa_profile.swipe_points(180, 480, 180, 100, 500)]
    assert active.touch_reports[:len(expected)] == expected
    assert active.registered == [3]
    assert active.resets == 1
    assert any(e['phase'] == 'reconnecting' and e['index'] == 19 for e in usb.events)


@pytest.mark.parametrize('transition,reason', [
    ('unplugged', 'reconnect timed out'), ('wrong-port', 'reconnect timed out'),
    ('replacement', 'identity changed'),
])
def test_rebuild_never_follows_another_port_or_replacement_device(monkeypatch, transition, reason):
    usb = UsbFixture(monkeypatch, transition)
    with pytest.raises(RuntimeError, match=reason):
        usb.run()
    assert len(usb.original.touch_reports) == 18
    assert not any(device.touch_reports for device in usb.devices[1:])


def test_disconnect_mid_swipe_reports_partial_input_and_never_retries(monkeypatch):
    usb = UsbFixture(monkeypatch, transition=None, fail_report=6)
    with pytest.raises(aoa_actions.AoaError, match=r'step 19/19, report 6, 5 reports sent'):
        usb.run()
    assert len(usb.original.touch_reports) == 18 + 5
    assert not any(e['phase'] == 'reconnecting' for e in usb.events)
    assert not any(device.touch_reports for device in usb.devices[1:])


def test_usb_debug_disconnect_before_step_63_retains_last_input_and_no_false_completion(monkeypatch):
    usb = UsbFixture(monkeypatch, transition=None)
    progress = []
    commands = ["sleep 1"] * 60 + ["click 320 320", "sleep 3000", "click 180 280",
                                  "sleep 1000", "click 290 320"]
    original_event = usb.event

    def event(value):
        original_event(value)
        if value['phase'] == 'completed' and value['index'] == 61:
            usb.original.alive = False
            usb.current = None

    with bind_usb('1-6'), pytest.raises(aoa_actions.AoaError, match='reconnect timed out') as caught:
        aoa_actions.run_aoa_sequence('SERIAL', commands, sleep=usb.sleep, on_event=event,
            on_progress=lambda index, *_: progress.append(index))
    result = caught.value.aoa_result
    assert result['commands_executed'] == 62
    assert result['failed_index'] == 63 and result['failed_command'] == 'click 180 280'
    assert result['failed_input_state'] == 'not_sent'
    assert result['last_input_index'] == 61 and result['last_input_command'] == 'click 320 320'
    assert progress == list(range(1, 63))
    assert len(usb.original.touch_reports) == 2  # Only the step-61 down/up pair.
    assert usb.events[-1]['phase'] == 'failed' and usb.events[-1]['failed_index'] == 63


@pytest.mark.parametrize('fail_report', [1, 6])
def test_even_first_failed_transfer_is_uncertain_and_never_retried(monkeypatch, fail_report):
    usb = UsbFixture(monkeypatch, transition=None, fail_report=fail_report)
    with pytest.raises(aoa_actions.AoaError) as caught:
        usb.run()
    result = caught.value.aoa_result
    assert result['failed_index'] == 19
    assert result['failed_input_state'] == 'uncertain'
    assert result['failed_reports_sent'] == fail_report - 1
    assert result['last_input_index'] == 17
    assert result['last_input_command'] == 'click 180 520'


def test_claim_revoked_during_reconnect_blocks_setup_and_usb_reset(monkeypatch):
    usb = UsbFixture(monkeypatch)
    revoked = False
    original = usb.event

    def event(value):
        nonlocal revoked
        original(value)
        if value['phase'] == 'reconnecting':
            revoked = True

    def validate():
        if revoked:
            raise RuntimeError('claim revoked')

    usb.event = event
    usb.validate = validate
    with pytest.raises(RuntimeError, match='claim revoked'):
        usb.run()
    assert usb.original.resets == 0
    assert not any(device.registered or device.touch_reports or device.resets for device in usb.devices[1:])


def test_cancel_during_usb_rebuild_is_honored_before_new_input(monkeypatch):
    from worker import aoa_control

    usb = UsbFixture(monkeypatch)
    original = usb.event

    def event(value):
        original(value)
        if value['phase'] == 'reconnecting':
            aoa_control.request('cancel-rebuild', 'cancel')

    usb.event = event
    with pytest.raises(aoa_control.AoaPlaybackCancelledError):
        usb.run(control_id='cancel-rebuild')
    assert len(usb.original.touch_reports) == 18
    assert not any(report[0] == aoa_profile.AOA_TOUCH_DOWN
                   for device in usb.devices[1:] for report in device.touch_reports)


class _ResetDevice:
    """Minimal USB device whose first reset fails like a stale re-enumerated handle."""

    def __init__(self, serial, fail_first=False):
        self.serial_number = serial
        self.bus = 1
        self.port_numbers = (6,)
        self.resets = 0
        self.fail_first = fail_first

    def reset(self):
        self.resets += 1
        if self.fail_first and self.resets == 1:
            raise OSError(2, 'Entity not found')


def test_reset_usb_re_resolves_stale_handle_by_bound_serial(monkeypatch):
    """句柄随重枚举失效时，按绑定串号重新解析并完成复位（实机 ENOENT 路径）。"""
    stale = _ResetDevice('SERIAL', fail_first=True)
    fresh = _ResetDevice('SERIAL')
    monkeypatch.setattr(aoa_actions, '_usb', lambda: (object(), object()))
    monkeypatch.setattr(aoa_actions, '_open_device',
                        lambda _core, serial: fresh if serial == 'SERIAL' else None)
    with bind_usb('1-6', None, serial='SERIAL'):
        aoa_actions._reset_usb(stale)
    assert stale.resets == 1
    assert fresh.resets == 1


def test_reset_usb_without_bound_serial_reraises_original_error(monkeypatch):
    """无串号绑定时保持旧语义：原样抛出句柄错误，不猜测设备。"""
    stale = _ResetDevice('SERIAL', fail_first=True)
    monkeypatch.setattr(aoa_actions, '_usb', lambda: (object(), object()))
    seen = {}
    monkeypatch.setattr(aoa_actions, '_open_device',
                        lambda _core, serial: seen.setdefault('serial', serial))
    with pytest.raises(OSError, match='Entity not found'):
        aoa_actions._reset_usb(stale)
    assert seen == {}


def test_reset_usb_missing_device_reraises_original_error(monkeypatch):
    """串号解析不到设备（已拔出）时抛原始错误，不伪造成功。"""
    stale = _ResetDevice('SERIAL', fail_first=True)
    monkeypatch.setattr(aoa_actions, '_usb', lambda: (object(), object()))
    monkeypatch.setattr(aoa_actions, '_open_device', lambda _core, serial: None)
    with bind_usb('1-6', None, serial='SERIAL'), pytest.raises(OSError, match='Entity not found'):
        aoa_actions._reset_usb(stale)
    assert stale.resets == 1


def test_preflight_eio_waits_for_dying_handle_reenumeration_and_completes_swipe(monkeypatch):
    """Wizard-to-launcher transition can raise EIO (Errno 5) before ENODEV; prepare() must wait and rebuild."""
    usb = UsbFixture(monkeypatch, transition=None)
    original_event = usb.event
    original_sleep = usb.sleep
    dying = False
    dying_polls = 0

    def failing_ctrl(kind, request, value, index, data, timeout):
        raise UsbIoError()

    def event(value):
        nonlocal dying
        original_event(value)
        if value['phase'] == 'completed' and value['index'] == 18:
            dying = True
            # Keep the old dying device visible at the same bus/address first,
            # matching Linux xHCI reporting EIO before ENODEV during teardown.
            usb.original.ctrl_transfer = failing_ctrl

    def sleep(seconds):
        nonlocal dying, dying_polls
        original_sleep(seconds)
        if dying and usb.current is usb.original:
            dying_polls += 1
            if dying_polls == 2:
                # Kernel drops the dying handle and re-enumerates native mode on a new address.
                usb.original.alive = False
                usb.current = usb.make_device(6, accessory=False)
                dying = False

    usb.event = event
    usb.sleep = sleep
    monkeypatch.setattr(aoa_actions.time, 'sleep', sleep)

    result = usb.run()
    assert result['success'] is True and result['commands_executed'] == 19
    assert result['usb_reconnections'] == 1
    assert dying_polls == 2
    assert usb.original in usb.disposed and usb.original.resets == 0
    assert len(usb.original.touch_reports) == 18
    active = next(device for device in usb.devices[1:] if device.registered)
    expected = [aoa_profile.touch_report(down, x, y)
                for down, x, y in aoa_profile.swipe_points(180, 480, 180, 100, 500)]
    assert active.touch_reports[:len(expected)] == expected
    assert any(e['phase'] == 'reconnecting' and e['index'] == 19 for e in usb.events)


def test_preflight_eio_times_out_if_dying_handle_never_reenumerates(monkeypatch):
    """A stuck EIO handle on the same generation must time out instead of handing a dying device to register_hids."""
    usb = UsbFixture(monkeypatch, transition=None)
    original_event = usb.event

    def event(value):
        original_event(value)
        if value['phase'] == 'completed' and value['index'] == 18:
            def raise_eio(*_args, **_kwargs):
                raise UsbIoError()

            usb.original.ctrl_transfer = raise_eio

    usb.event = event
    with pytest.raises(aoa_actions.AoaError, match='reconnect timed out'):
        usb.run()
    assert len(usb.original.touch_reports) == 18
    assert not any(device.touch_reports for device in usb.devices[1:])


def test_preflight_non_disconnect_error_still_fails_immediately(monkeypatch):
    """Non-disconnect preflight errors (e.g. EACCES) must fail immediately rather than triggering reconnect."""
    usb = UsbFixture(monkeypatch, transition=None)
    original_event = usb.event

    def event(value):
        original_event(value)
        if value['phase'] == 'completed' and value['index'] == 18:
            def raise_perm(*_args, **_kwargs):
                raise PermissionError(13, 'Access denied')

            usb.original.ctrl_transfer = raise_perm

    usb.event = event
    with pytest.raises(aoa_actions.AoaError, match='USB preflight read failed before input'):
        usb.run()
    assert not any(e['phase'] == 'reconnecting' for e in usb.events)
