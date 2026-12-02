# coding=utf-8
"""Stream recorder decisions and capture-card form (camera_recorder, utils_camera.apply_capture_form)."""
from types import SimpleNamespace

import pytest

from aot.utils import camera_recorder as rc


def _cam(**kw):
    base = dict(id=2, unique_id='u1', name='Front Door', library='vigi', is_activated=True,
                url_stream='', auth_username='', auth_password='', capture_settings={},
                path_still='', path_timelapse='', path_video='',
                timelapse_started=False, timelapse_interval=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_settings_defaults_and_bounds():
    assert rc.settings_of(_cam()) == {'on': False, 'segment': 600, 'profile': 'sub'}
    c = _cam(capture_settings={'record': {'on': True, 'segment': 5, 'profile': 'x'}})
    assert rc.settings_of(c) == {'on': True, 'segment': 60, 'profile': 'sub'}


def test_supported():
    assert rc.supported(_cam()) is None
    assert rc.supported(_cam(library='opencv')) == 'type'
    assert rc.supported(_cam(library='ip_camera', url_stream='')) == 'url'
    assert rc.supported(_cam(library='ip_camera', url_stream='rtsp://h/s')) is None


def test_desired_reasons():
    on = {'record': {'on': True}}
    assert rc.desired(_cam(), True, True) == (False, 'off')
    assert rc.desired(_cam(capture_settings=on, is_activated=False), True, True) == (False, 'inactive')
    assert rc.desired(_cam(capture_settings=on), True, False) == (False, 'no_ffmpeg')
    assert rc.desired(_cam(capture_settings=on), False, True) == (False, 'disk_low')
    assert rc.desired(_cam(capture_settings=on), True, True) == (True, None)


def test_ffmpeg_cmd_copies_video_only_in_fragmented_segments():
    cmd = rc.ffmpeg_cmd('/usr/bin/ffmpeg', 'rtsp://u:p@h/stream2', '/v/Video-2-x-%05d.mp4', 600)
    assert cmd[cmd.index('-rtsp_transport') + 1] == 'tcp'
    assert cmd[cmd.index('-c') + 1] == 'copy' and '-an' in cmd
    assert cmd[cmd.index('-segment_time') + 1] == '600'
    assert 'frag_keyframe' in cmd[cmd.index('-segment_format_options') + 1]
    http = rc.ffmpeg_cmd('ffmpeg', 'http://h/x.mjpg', '/v/p', 60)
    assert '-rtsp_transport' not in http


@pytest.mark.parametrize('tz', ['Asia/Seoul', 'America/New_York'])
def test_output_pattern_uses_farm_clock(tz, monkeypatch):
    from datetime import datetime, timezone
    monkeypatch.setattr(rc, 'to_tz', lambda v, where: v)
    p = rc.output_pattern(_cam(name='A/B C'), '/v', datetime(2026, 3, 8, 7, 30, tzinfo=timezone.utc))
    assert p == '/v/Video-2-A_B_C-2026-03-08_07-30-00-%05d.mp4'


class _Proc:
    def __init__(self):
        self.pid, self.rc = 4242, None

    def poll(self):
        return self.rc


@pytest.fixture
def clean(monkeypatch, tmp_path):
    rc._procs.clear()
    rc._fails.clear()
    monkeypatch.setattr('aot.config.PATH_CAMERAS', str(tmp_path))
    monkeypatch.setattr(rc, 'ffmpeg_path', lambda: '/usr/bin/ffmpeg')
    monkeypatch.setattr('aot.utils.camera_retention.capture_allowed', lambda *a, **k: True)
    stopped = []
    monkeypatch.setattr(rc, '_stop', lambda uid, reason='': (stopped.append(uid), rc._procs.pop(uid, None)))
    yield stopped
    rc._procs.clear()
    rc._fails.clear()


def test_reconcile_start_stop_and_backoff(clean, monkeypatch):
    started = []

    def fake_start(cam, rec, now):
        started.append(cam.unique_id)
        return {'proc': _Proc(), 'started': now, 'sig': rc._signature(cam, rec), 'shown': 'x'}
    monkeypatch.setattr(rc, '_start', fake_start)
    cam = _cam(capture_settings={'record': {'on': True}})
    st = rc.reconcile([cam], now=1000)
    assert started == ['u1'] and st['u1']['state'] == 'recording'
    # Running and unchanged: no second start.
    rc.reconcile([cam], now=1010)
    assert started == ['u1']
    # Process died → backoff 30 s, then restart.
    rc._procs['u1']['proc'].rc = 1
    st = rc.reconcile([cam], now=1020)
    assert st['u1']['state'] == 'error' and started == ['u1']
    rc.reconcile([cam], now=1051)
    assert started == ['u1', 'u1']
    # Turned off → stopped.
    cam.capture_settings = {'record': {'on': False}}
    st = rc.reconcile([cam], now=1060)
    assert clean == ['u1'] and st['u1'] == {'state': 'stopped', 'reason': 'off'}
    # Camera deleted while recording → stopped.
    cam.capture_settings = {'record': {'on': True}}
    rc.reconcile([cam], now=1070)
    rc.reconcile([], now=1080)
    assert clean[-1] == 'u1' and 'u1' not in rc._procs


def test_auth_failure_is_not_retried_until_settings_change(clean, monkeypatch):
    calls = []

    def deny(cam, rec, now):
        calls.append(1)
        raise rc.SourceUnavailable('auth:auth_failed', fatal=True)
    monkeypatch.setattr(rc, '_start', deny)
    cam = _cam(capture_settings={'record': {'on': True}})
    st = rc.reconcile([cam], now=0)
    rc.reconcile([cam], now=10_000)
    assert len(calls) == 1 and st['u1']['fatal'] is True
    cam.capture_settings = {'record': {'on': True, 'profile': 'main'}}
    rc.reconcile([cam], now=10_001)
    assert len(calls) == 2


def test_apply_capture_form(monkeypatch):
    from aot.aot_flask.utils import utils_camera as uc
    cam = _cam()
    form = {'still_save': '', 'still_interval_value': '15', 'still_interval_unit': 'min',
            'timelapse_on': 'y', 'timelapse_interval_value': '2', 'timelapse_interval_unit': 'min',
            'record_on': 'y', 'record_segment_value': '5', 'record_profile': 'main'}
    uc.apply_capture_form(cam, form)
    cs = cam.capture_settings
    assert cs['still'] == {'save': False, 'interval': 900}
    assert cs['timelapse_interval'] == 120
    assert cs['record'] == {'on': True, 'segment': 300, 'profile': 'main'}
    assert cam.timelapse_started and cam.timelapse_interval == 120
    # Interval empty → no automatic photos; timelapse off → cleared.
    uc.apply_capture_form(cam, dict(form, still_interval_value='', timelapse_on=''))
    assert cam.capture_settings['still']['interval'] is None
    assert not cam.timelapse_started


def test_scrub_removes_credentials():
    line = 'Error opening input file rtsp://admin:p%40ss!@192.168.1.10:554/stream2.'
    assert rc._scrub(line) == 'Error opening input file rtsp://192.168.1.10:554/stream2.'
    assert rc._scrub('http://h/x') == 'http://h/x'


def test_still_schedule_takes_one_photo_per_slot(monkeypatch):
    """Daemon photo interval: first slot after start is skipped, then one photo per slot."""
    import contextlib
    import logging
    from aot import aot_daemon
    cams = [SimpleNamespace(unique_id='u1', is_activated=True, capture_settings={'still': {'interval': 60}}),
            SimpleNamespace(unique_id='u2', is_activated=False, capture_settings={'still': {'interval': 60}}),
            SimpleNamespace(unique_id='u3', is_activated=True, capture_settings={})]

    class _Sess:
        def query(self, _m):
            return SimpleNamespace(all=lambda: cams)
    monkeypatch.setattr(aot_daemon, 'session_scope', lambda *_a, **_k: contextlib.nullcontext(_Sess()))
    shots = []

    class _T:
        def __init__(self, target, args, daemon=None):
            self.args = args

        def start(self):
            shots.append(self.args)

        def is_alive(self):
            return False
    monkeypatch.setattr(aot_daemon.threading, 'Thread', _T)
    import threading
    me = SimpleNamespace(still_slots={}, logger=logging.getLogger('t'),
                         _capture_threads={}, _capture_skip_warned=set(),
                         _capture_lock=threading.Lock())
    me._start_capture = lambda k, u: aot_daemon.DaemonController._start_capture(me, k, u)
    for now in (6000, 6030, 6061, 6100, 6125):
        aot_daemon.DaemonController.check_still_schedule(me, now)
    assert shots == [('photo', 'u1'), ('photo', 'u1')]
