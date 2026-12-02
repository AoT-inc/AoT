"""Timelapse start must fill the schedule the daemon reads, and the daemon must
skip a camera that was started without one instead of raising every loop."""
import contextlib
import logging
import threading
from types import SimpleNamespace

from aot.aot_flask.utils import utils_camera


def _camera(**kw):
    base = dict(
        id=1, unique_id='cam-1', capture_settings={},
        timelapse_started=False, timelapse_paused=False,
        timelapse_start_time=None, timelapse_end_time=None,
        timelapse_interval=None, timelapse_next_capture=None,
        timelapse_capture_number=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_start_fills_schedule_with_saved_interval():
    cam = _camera(capture_settings={'timelapse_interval': 300})
    interval = utils_camera.timelapse_start(cam, 1000.0)
    assert interval == 300
    assert cam.timelapse_started and not cam.timelapse_paused
    assert cam.timelapse_interval == 300
    assert cam.timelapse_next_capture == 1000.0
    assert cam.timelapse_capture_number == 0
    assert cam.timelapse_end_time is None  # runs until stopped


def test_start_request_values_win_and_duration_sets_end():
    cam = _camera(capture_settings={'timelapse_interval': 300})
    utils_camera.timelapse_start(cam, 1000.0, interval='30', duration=3600)
    assert cam.timelapse_interval == 30
    assert cam.timelapse_end_time == 4600.0


def test_invalid_interval_falls_back_to_default():
    cam = _camera()
    for bad in (None, '', 'abc', 0, -5, 0.5, float('nan')):
        assert utils_camera.parse_timelapse_interval(bad) is None
    assert utils_camera.timelapse_start(cam, 0.0, interval='abc') == 60.0


def test_clear_resets_schedule():
    cam = _camera()
    utils_camera.timelapse_start(cam, 1000.0, interval=10, duration=100)
    utils_camera.timelapse_clear(cam)
    assert not cam.timelapse_started
    assert cam.timelapse_interval is None and cam.timelapse_next_capture is None


# ---- daemon loop ----

class _Query:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _Session:
    def __init__(self, rows):
        self.rows = rows

    def query(self, _model):
        return _Query(self.rows)

    def commit(self):
        pass


def _run_daemon(monkeypatch, cams, now):
    from aot import aot_daemon
    session = _Session(cams)
    monkeypatch.setattr(aot_daemon, 'session_scope',
                        lambda _p: contextlib.nullcontext(session))
    captured = []

    class _Thread:
        def __init__(self, target, args, daemon=None):
            self.args = args

        def start(self):
            captured.append(self.args)

        def is_alive(self):
            return False

    monkeypatch.setattr(aot_daemon.threading, 'Thread', _Thread)
    errors = []
    log = logging.getLogger('test_timelapse')
    stub = SimpleNamespace(
        _capture_threads={}, _capture_skip_warned=set(), _capture_lock=threading.Lock(),
        logger=SimpleNamespace(
            debug=log.debug, error=errors.append, warning=lambda *a: None,
            exception=lambda m: errors.append(m)))
    stub._start_capture = lambda k, u: aot_daemon.DaemonController._start_capture(stub, k, u)
    aot_daemon.DaemonController.check_all_timelapses(stub, now)
    return captured, errors


def test_daemon_captures_first_frame_then_every_interval(monkeypatch):
    cam = _camera()
    utils_camera.timelapse_start(cam, 1000.0, interval=60)
    captured, errors = _run_daemon(monkeypatch, [cam], 1000.5)
    assert captured == [('timelapse', 'cam-1')]
    assert cam.timelapse_capture_number == 1
    assert cam.timelapse_next_capture == 1060.0
    captured, errors = _run_daemon(monkeypatch, [cam], 1030.0)
    assert captured == []  # not due yet
    captured, errors = _run_daemon(monkeypatch, [cam], 1060.2)
    assert captured == [('timelapse', 'cam-1')] and not errors
    assert cam.timelapse_capture_number == 2


def test_daemon_stops_at_end_time(monkeypatch):
    cam = _camera()
    utils_camera.timelapse_start(cam, 1000.0, interval=60, duration=100)
    captured, _ = _run_daemon(monkeypatch, [cam], 1200.0)
    assert captured == [] and not cam.timelapse_started


def test_daemon_skips_started_camera_without_schedule(monkeypatch):
    # Old start path set only the flag; the loop used to raise TypeError every pass.
    cam = _camera(timelapse_started=True)
    captured, errors = _run_daemon(monkeypatch, [cam], 1000.0)
    assert captured == [] and errors == []
