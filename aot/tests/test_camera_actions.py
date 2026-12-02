# coding=utf-8
"""Generic camera Function actions: take a photo, go to a PTZ preset."""
import sys
from types import ModuleType, SimpleNamespace as NS
from unittest.mock import MagicMock, patch

import pytest

from aot.actions import camera_capture_photo as cap
from aot.actions import camera_capture_photo_at_preset as shot
from aot.actions import camera_ptz_preset as ptz


def _make(mod, **attrs):
    a = mod.ActionModule.__new__(mod.ActionModule)          # skip the base class (daemon connection)
    a.controller_id, a.preset, a.logger = 'cam1', '', MagicMock()
    for k, v in attrs.items():
        setattr(a, k, v)
    return a


def _cam(library='vigi'):
    return NS(unique_id='cam1', name='Gate', library=library)


def test_capture_photo_reports_file():
    a = _make(cap)
    fake = ModuleType('aot.devices.camera')
    fake.camera_record = MagicMock(return_value=('/p', 'Still-1-x.jpg'))
    with patch.object(cap, 'db_retrieve_table_daemon', return_value=_cam()), \
            patch.dict(sys.modules, {'aot.devices.camera': fake}):
        out = a.run_action({'message': ''})
    fake.camera_record.assert_called_once_with('photo', 'cam1')
    assert 'Still-1-x.jpg' in out['message']


def test_capture_photo_unknown_camera_and_failure():
    a = _make(cap)
    with patch.object(cap, 'db_retrieve_table_daemon', return_value=None):
        assert 'not found' in a.run_action({'message': ''})['message']
    fake = ModuleType('aot.devices.camera')
    fake.camera_record = MagicMock(side_effect=RuntimeError('boom'))
    with patch.object(cap, 'db_retrieve_table_daemon', return_value=_cam()), \
            patch.dict(sys.modules, {'aot.devices.camera': fake}):
        assert 'failed: boom' in a.run_action({'message': ''})['message']


def test_ptz_preset_goes_through_daemon_and_value_overrides():
    a = _make(ptz, preset='1')
    ctl = MagicMock()
    ctl.return_value.camera_control_call.return_value = {'ok': True}
    fake = ModuleType('aot.aot_client')
    fake.DaemonControl = ctl
    with patch.object(ptz, 'db_retrieve_table_daemon', return_value=_cam()), \
            patch.dict(sys.modules, {'aot.aot_client': fake}):
        out = a.run_action({'message': '', 'value': {'preset': '7'}})
    ctl.return_value.camera_control_call.assert_called_once_with('ptz_goto', 'cam1', {'preset': '7'})
    assert 'preset 7' in out['message']


def test_ptz_preset_refusal_is_reported_not_raised():
    a = _make(ptz, preset='1')
    ctl = MagicMock()
    ctl.return_value.camera_control_call.return_value = {'ok': False, 'reason': 'unconfigured'}
    fake = ModuleType('aot.aot_client')
    fake.DaemonControl = ctl
    with patch.object(ptz, 'db_retrieve_table_daemon', return_value=_cam()), \
            patch.dict(sys.modules, {'aot.aot_client': fake}):
        out = a.run_action({'message': ''})
    assert 'did not go' in out['message'] and 'unconfigured' in out['message']


def test_ptz_preset_needs_preset_and_uses_child_for_remote():
    a = _make(ptz, preset='')
    with patch.object(ptz, 'db_retrieve_table_daemon', return_value=_cam()):
        assert 'no preset' in a.run_action({'message': ''})['message']
    a.preset = '2'
    with patch.object(ptz, 'db_retrieve_table_daemon', return_value=_cam('remote_aot')), \
            patch('aot.aot_flask.camera.camera_remote_aot.ptz', return_value={'ok': True}) as remote_ptz:
        a.run_action({'message': ''})
    assert remote_ptz.call_args[0][1:] == ('ptz_goto', {'preset': '2'})


# -- wait for arrival ---------------------------------------------------------
class _Time:
    def __init__(self):
        self.now, self.slept = 0.0, []

    def clock(self):
        return self.now

    def sleep(self, s):
        self.slept.append(s)
        self.now += s


def _wait(statuses, max_wait, library='onvif'):
    from aot.devices import camera as devcam
    t, seq = _Time(), list(statuses)
    with patch.object(devcam, 'camera_ptz', side_effect=lambda cam, op, arg=None: seq.pop(0)) as call:
        out = devcam.camera_wait_arrival(_cam(library), max_wait, sleep=t.sleep, clock=t.clock)
    return out, t, call


def _st(moving):
    return {'ok': True, 'data': {'moving': moving}}


def test_wait_ends_early_only_after_moving_then_idle():
    out, t, _ = _wait([_st(True), _st(True), _st(False)], 10)
    assert out == 'arrived' and t.now == 1.5


def test_wait_idle_from_the_start_ends_after_the_still_time():
    out, t, call = _wait([_st(False)] * 20, 15)      # already at the preset: the camera never moves
    assert out == 'still' and t.now == 2.0 and call.call_count == 4


def test_wait_slow_start_within_the_still_time_is_still_followed():
    out, t, _ = _wait([_st(False), _st(False), _st(True), _st(True), _st(False)], 15)
    assert out == 'arrived' and t.now == 2.5


def test_wait_shorter_than_the_still_time_runs_out_first():
    out, t, _ = _wait([_st(False)] * 4, 1)
    assert out == 'waited' and t.now == 1.0


@pytest.mark.parametrize('first', [_st(None), {'ok': False, 'state': 'unsupported'}])
def test_wait_camera_without_status_asks_once_then_sleeps(first):
    out, t, call = _wait([first], 3)                 # VIGI: no status call; some ONVIF cameras: no MoveStatus
    assert out == 'waited' and t.now == 3.0 and call.call_count == 1


def test_wait_child_camera_never_asks_and_zero_never_sleeps():
    out, t, call = _wait([], 4, library='remote_aot')
    assert out == 'waited' and t.slept == [4.0] and call.call_count == 0
    out, t, call = _wait([], 0)
    assert out == 'waited' and t.slept == [] and call.call_count == 0


def test_ptz_preset_waits_when_asked():
    a = _make(ptz, preset='1', wait_s=3.0)
    ctl = MagicMock()
    ctl.return_value.camera_control_call.return_value = {'ok': True}
    fake = ModuleType('aot.aot_client')
    fake.DaemonControl = ctl
    devcam = ModuleType('aot.devices.camera')
    devcam.camera_wait_arrival = MagicMock()
    cam = _cam()
    with patch.object(ptz, 'db_retrieve_table_daemon', return_value=cam), \
            patch.dict(sys.modules, {'aot.aot_client': fake, 'aot.devices.camera': devcam}):
        a.run_action({'message': ''})
        devcam.camera_wait_arrival.assert_called_once_with(cam, 3.0)
        a.run_action({'message': '', 'value': {'wait_s': 0}})
        assert devcam.camera_wait_arrival.call_count == 1


# -- photo at a preset --------------------------------------------------------
def _shot(goto_results, record=None, **attrs):
    opts = dict(preset='2', wait_s=5.0, return_preset='')
    opts.update(attrs)
    a = _make(shot, **opts)
    devcam = ModuleType('aot.devices.camera')
    seq = list(goto_results)
    devcam.camera_ptz = MagicMock(side_effect=lambda cam, op, arg=None: seq.pop(0))
    devcam.camera_wait_arrival = MagicMock(return_value='arrived')
    devcam.camera_record = record or MagicMock(return_value=('/p', 'Still-1-x.jpg'))
    return a, devcam


def test_photo_at_preset_moves_waits_shoots_and_returns_in_order():
    a, devcam = _shot([{'ok': True}, {'ok': True}], return_preset='1')
    order = MagicMock()
    order.attach_mock(devcam.camera_ptz, 'ptz')
    order.attach_mock(devcam.camera_wait_arrival, 'wait')
    order.attach_mock(devcam.camera_record, 'record')
    cam = _cam('onvif')
    with patch.object(shot, 'db_retrieve_table_daemon', return_value=cam), \
            patch.dict(sys.modules, {'aot.devices.camera': devcam}):
        out = a.run_action({'message': ''})
    assert [c[0] for c in order.mock_calls] == ['ptz', 'wait', 'record', 'ptz']
    assert devcam.camera_ptz.call_args_list[0][0] == (cam, 'ptz_goto', {'preset': '2'})
    assert devcam.camera_ptz.call_args_list[1][0] == (cam, 'ptz_goto', {'preset': '1'})
    devcam.camera_wait_arrival.assert_called_once_with(cam, 5.0)
    assert 'at preset 2: Still-1-x.jpg' in out['message']


def test_photo_at_preset_refused_move_takes_no_photo():
    a, devcam = _shot([{'ok': False, 'reason': 'unknown preset'}], return_preset='1')
    with patch.object(shot, 'db_retrieve_table_daemon', return_value=_cam()), \
            patch.dict(sys.modules, {'aot.devices.camera': devcam}):
        out = a.run_action({'message': ''})
    devcam.camera_record.assert_not_called()
    assert devcam.camera_ptz.call_count == 1                 # no return move either: the camera did not leave
    assert 'unknown preset' in out['message'] and 'No photo was taken' in out['message']


def test_photo_at_preset_failed_photo_still_returns_and_value_overrides():
    a, devcam = _shot([{'ok': True}, {'ok': False, 'state': 'failed'}],
                      record=MagicMock(side_effect=RuntimeError('boom')))
    with patch.object(shot, 'db_retrieve_table_daemon', return_value=_cam()), \
            patch.dict(sys.modules, {'aot.devices.camera': devcam}):
        out = a.run_action({'message': '', 'value': {'preset': '4', 'wait_s': 0, 'return_preset': '1'}})
    assert devcam.camera_ptz.call_args_list[0][0][2] == {'preset': '4'}
    devcam.camera_wait_arrival.assert_not_called()
    assert 'failed: boom' in out['message'] and 'did not go back to preset 1: failed' in out['message']


def test_photo_at_preset_needs_camera_and_preset():
    a, devcam = _shot([], preset='')
    with patch.object(shot, 'db_retrieve_table_daemon', return_value=None):
        assert 'not found' in a.run_action({'message': ''})['message']
    with patch.object(shot, 'db_retrieve_table_daemon', return_value=_cam()):
        assert 'no preset' in a.run_action({'message': ''})['message']


def test_camera_ptz_routes_by_camera_type_and_never_raises():
    from aot.devices import camera as devcam
    with patch.object(devcam, 'DaemonControl') as ctl, patch.object(devcam, 'remote_camera_ptz') as remote:
        ctl.return_value.camera_control_call.return_value = {'ok': True}
        assert devcam.camera_ptz(_cam('onvif'), 'ptz_goto', {'preset': '2'}) == {'ok': True}
        ctl.return_value.camera_control_call.assert_called_once_with('ptz_goto', 'cam1', {'preset': '2'})
        devcam.camera_ptz(_cam('remote_aot'), 'ptz_goto', {'preset': '2'})
        assert remote.call_args[0][1:] == ('ptz_goto', {'preset': '2'})
        ctl.return_value.camera_control_call.side_effect = RuntimeError('daemon down')
        assert devcam.camera_ptz(_cam(), 'ptz_stop') == {'ok': False, 'state': 'error', 'reason': 'daemon down'}
