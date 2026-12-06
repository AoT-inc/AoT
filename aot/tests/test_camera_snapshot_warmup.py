# coding=utf-8
"""Photo warm-up (camera photo setting `still.warmup`): the first seconds after a stream connects
can be grey, so a photo waits that long. Fake sources and clocks — no camera, no sleeping."""
import os
import time
from types import SimpleNamespace

import pytest

from aot.camera_drivers import frames as F
from aot.camera_drivers.vigi import snapshot as vigi_snap

GREY = b'\xff\xd8grey'
GOOD = b'\xff\xd8good'


class Clock:
    def __init__(self, t=0.0):
        self.t = t

    def __call__(self):
        return self.t


class TimedSource(F.FrameSource):
    """Grey frames for the first `grey_s` seconds of fake time, then good ones. Each read takes `step` s."""

    def __init__(self, clock, grey_s=2.0, step=0.5, stop_after=None):
        self.clock, self.grey_s, self.step, self.stop_after = clock, grey_s, step, stop_after
        self.reads = 0
        self.opened = self.closed = False

    def open(self):
        self.opened = True

    def read(self):
        if self.stop_after is not None and self.reads >= self.stop_after:
            return None
        self.reads += 1
        self.clock.t += self.step
        return F.Frame(None, self.reads, GREY if self.clock.t <= self.grey_s else GOOD)

    def close(self):
        self.closed = True


# ------------------------------------------------------------------ setting
@pytest.mark.parametrize('cs, want', [
    (None, 0), ({}, 0), ({'still': {}}, 0), ({'still': {'warmup': 3}}, 3.0),
    ({'still': {'warmup': '2.5'}}, 2.5), ({'still': {'warmup': -4}}, 0.0),
    ({'still': {'warmup': 999}}, float(F.WARMUP_MAX_S)), ({'still': {'warmup': 'x'}}, 0),
    ({'still': {'warmup': float('nan')}}, 0), ({'still': None}, 0),
])
def test_still_warmup_reads_and_clamps(cs, want):
    assert F.still_warmup(cs) == want


# ------------------------------------------------------------------ reading past the warm-up
def test_no_warmup_takes_the_first_frame_as_before():
    clock = Clock()
    src = TimedSource(clock)
    assert F.read_after_warmup(src, 0, monotonic=clock) == GREY
    assert src.reads == 1


def test_warmup_drops_frames_until_the_time_passed():
    clock = Clock()
    src = TimedSource(clock, grey_s=2.0, step=0.5)
    assert F.read_after_warmup(src, 3, monotonic=clock) == GOOD
    assert clock.t >= 3


def test_stream_that_stops_during_warmup_gives_nothing_not_a_grey_frame():
    clock = Clock()
    src = TimedSource(clock, grey_s=10, step=0.5, stop_after=2)
    assert F.read_after_warmup(src, 5, monotonic=clock) is None


# ------------------------------------------------------------------ hub stamps the connection time
def test_hub_stamps_frames_with_the_time_the_connection_opened():
    class Src(F.FrameSource):
        def __init__(self):
            self.i = 0

        def open(self):
            pass

        def read(self):
            if self.i >= 2:
                time.sleep(0.01)
                return None
            self.i += 1
            return F.Frame(None, self.i, GOOD)

        def close(self):
            pass

    got = []
    hub = F.FrameHub(Src, idle_stop_s=0.05, sleep=lambda s: None, wall=lambda: 1234.5)
    token = hub.subscribe(got.append)
    end = time.time() + 3
    while len(got) < 2 and time.time() < end:
        time.sleep(0.01)
    hub.unsubscribe(token)
    hub.stop()
    assert got and all(f.opened_at == 1234.5 for f in got)


# ------------------------------------------------------------------ newest-frame file
def _write(tmp_path, opened_at):
    F.LatestFrameFile('c1', directory=str(tmp_path), min_interval=0)(F.Frame(None, 1, GOOD, opened_at=opened_at))


def test_frame_file_from_a_young_connection_is_skipped(tmp_path):
    now = time.time()
    _write(tmp_path, now - 1)
    assert F.LatestFrameFile.read_fresh('c1', directory=str(tmp_path), warmup=5) is None
    assert F.LatestFrameFile.read_fresh('c1', directory=str(tmp_path)) == GOOD          # no warm-up: as before


def test_frame_file_from_a_warm_connection_is_used(tmp_path):
    _write(tmp_path, time.time() - 60)
    assert F.LatestFrameFile.read_fresh('c1', directory=str(tmp_path), warmup=5) == GOOD


def test_frame_file_with_unknown_connection_time_is_skipped_when_warmup_is_set(tmp_path):
    _write(tmp_path, None)
    assert F.LatestFrameFile.read_fresh('c1', directory=str(tmp_path), warmup=5) is None
    os.remove(F.LatestFrameFile.path_for('c1', str(tmp_path)) + '.opened')
    assert F.LatestFrameFile.read_fresh('c1', directory=str(tmp_path), warmup=5) is None
    assert F.LatestFrameFile.read_fresh('c1', directory=str(tmp_path)) == GOOD


# ------------------------------------------------------------------ VIGI / ONVIF snapshot
def test_vigi_snapshot_waits_past_grey_frames(tmp_path):
    clock = Clock()
    src = TimedSource(clock, grey_s=2.0, step=0.5)
    out = vigi_snap.take_snapshot('w1', lambda: src, directory=str(tmp_path), warmup=3, monotonic=clock)
    assert out == GOOD and src.closed


def test_vigi_snapshot_skips_young_frame_file_and_opens_the_stream(tmp_path):
    F.LatestFrameFile('w2', directory=str(tmp_path), min_interval=0)(
        F.Frame(None, 1, GREY, opened_at=time.time()))
    clock = Clock()
    src = TimedSource(clock, grey_s=1.0, step=0.5)
    assert vigi_snap.take_snapshot('w2', lambda: src, directory=str(tmp_path), warmup=2,
                                   monotonic=clock) == GOOD
    assert src.opened


def test_onvif_snapshot_rtsp_fallback_waits_past_grey_frames(tmp_path):
    from aot.camera_drivers.auth_guard import InMemoryAuthStore
    from aot.tests.fixtures.onvif_mock import MockOnvifServer
    from aot.tests import test_onvif_live as L
    clock = Clock()
    src = TimedSource(clock, grey_s=2.0, step=0.5)
    L.OS._url_cache.clear()
    with MockOnvifServer() as srv:
        guard = L.verified(srv, InMemoryAuthStore())
        out = L.OS.take_snapshot(L.CID, L.CRED, '127.0.0.1', srv.port, guard, L.KEY, lambda: src,
                                 directory=str(tmp_path), warmup=3, monotonic=clock)
    L.OS._url_cache.clear()
    assert out == GOOD


# ------------------------------------------------------------------ plain stream-URL cameras (cv2)
class FakeCap:
    def __init__(self, clock, grey_s=2.0, step=0.5):
        self.clock, self.grey_s, self.step, self.reads = clock, grey_s, step, 0

    def read(self):
        self.reads += 1
        self.clock.t += self.step
        return True, ('grey' if self.clock.t <= self.grey_s else 'good')


def test_cv2_capture_reads_past_warmup():
    from aot.devices.camera import read_cv2_after_warmup
    clock = Clock()
    cap = FakeCap(clock)
    assert read_cv2_after_warmup(cap, 0, monotonic=clock) == (True, 'grey')
    assert read_cv2_after_warmup(FakeCap(clock), 3, monotonic=clock) == (True, 'good')


# ------------------------------------------------------------------ settings form
def _cam(cs=None):
    return SimpleNamespace(capture_settings=cs or {}, timelapse_started=False, timelapse_interval=None)


def test_form_saves_clamps_and_clears_the_wait():
    from aot.aot_flask.utils import utils_camera as uc
    cam = _cam({'still': {'save': True, 'interval': 300}})
    uc.apply_capture_form(cam, {'still_warmup_value': '3', 'still_warmup_unit': 's'})
    assert cam.capture_settings['still'] == {'save': True, 'interval': 300, 'warmup': 3.0}
    uc.apply_capture_form(cam, {'still_warmup_value': '90', 'still_warmup_unit': 's'})
    assert cam.capture_settings['still']['warmup'] == float(F.WARMUP_MAX_S)
    uc.apply_capture_form(cam, {'still_warmup_value': '', 'still_warmup_unit': 's'})
    assert 'warmup' not in cam.capture_settings['still']
    uc.apply_capture_form(cam, {})                                   # field absent: untouched
    assert cam.capture_settings['still'] == {'save': True, 'interval': 300}


def test_form_shows_the_wait_as_a_plain_number():
    from aot.aot_flask.utils import utils_camera as uc
    assert uc._warmup_text({'still': {'warmup': 3.0}}) == '3'
    assert uc._warmup_text({'still': {'warmup': 2.5}}) == '2.5'
    assert uc._warmup_text({}) == ''
