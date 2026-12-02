# coding=utf-8
"""Live stream (/video_feed) must not end under a connected viewer.

2026-11-28: the dashboard camera widget froze after a while. Two server causes:
- a new viewer replaced the shared CameraEvent, so viewers already streaming waited
  on an event nobody set and their streams ended within FRAME_WAIT_TIMEOUT;
- a viewer waiting through a source reconnect did not count as a viewer, so a stall
  longer than IDLE_TIMEOUT stopped the camera thread and ended the stream.
"""
import threading
import time

import pytest

from aot.aot_flask.camera.base_camera import BaseCamera


class _Fake(BaseCamera):
    stall = threading.Event()

    @staticmethod
    def frames(unique_id):
        while True:
            time.sleep(0.05)
            yield None if _Fake.stall.is_set() else b'\xff\xd8jpg\xff\xd9'


@pytest.fixture
def uid(monkeypatch):
    monkeypatch.setattr(_Fake, 'FRAME_WAIT_TIMEOUT', 3)
    # get_frame marks the camera watched once per wait slice (up to 1 s); an idle limit
    # equal to the slice made the stall test fail under load (~1 in 3 runs, 2026-11-30).
    monkeypatch.setattr(_Fake, 'IDLE_TIMEOUT', 2)
    _Fake.stall.clear()
    u = 'stream-test-%d' % time.time_ns()
    yield u
    BaseCamera.stop(u)
    t = BaseCamera.thread.get(u)
    if t is not None:
        t.join(timeout=5)
    for d in (BaseCamera.running, BaseCamera.last_access, BaseCamera.thread,
              BaseCamera.event, BaseCamera.frame):
        d.pop(u, None)


def _watch(uid, seconds, out, key):
    cam = _Fake(unique_id=uid)
    t0, n = time.time(), 0
    while time.time() - t0 < seconds:
        if cam.get_frame(timeout=cam.FRAME_WAIT_TIMEOUT) is None:
            out[key] = ('ended', n)
            return
        n += 1
    out[key] = ('ok', n)


def test_second_viewer_does_not_end_first_stream(uid):
    out = {}
    first = threading.Thread(target=_watch, args=(uid, 5, out, 'first'))
    first.start()
    time.sleep(1)
    second = threading.Thread(target=_watch, args=(uid, 3, out, 'second'))
    second.start()
    first.join()
    second.join()
    assert out['first'][0] == 'ok' and out['second'][0] == 'ok'


def test_stall_longer_than_idle_timeout_keeps_viewer_and_thread(uid):
    """A waiting viewer keeps the camera watched, so frames resume on the same stream."""
    cam = _Fake(unique_id=uid)
    thread = BaseCamera.thread[uid]
    _Fake.stall.set()
    assert cam.get_frame(timeout=3.5) is None          # 3.5 s > IDLE_TIMEOUT (2 s)
    assert BaseCamera.thread[uid] is thread and thread.is_alive()
    _Fake.stall.clear()
    assert cam.get_frame(timeout=2) is not None


def test_viewer_arriving_while_thread_stops_restarts_it(uid):
    """The thread may end just after a new viewer saw it alive; the viewer restarts it."""
    _Fake(unique_id=uid)
    old = BaseCamera.thread[uid]
    BaseCamera.last_access[uid] = time.time() - 10     # idle: thread is about to stop
    old.join(timeout=3)
    assert not old.is_alive()
    cam = _Fake(unique_id=uid)
    assert cam.get_frame(timeout=2) is not None


def test_stream_parts_carry_content_length():
    from aot.aot_flask import routes_general

    class _One:
        FRAME_WAIT_TIMEOUT = 1
        sent = False

        def get_frame(self, timeout=None):
            if self.sent:
                return None
            self.sent = True
            return b'\xff\xd8abc\xff\xd9'

    parts = list(routes_general.gen(_One()))
    assert parts == [b'--frame\r\nContent-Type: image/jpeg\r\nContent-Length: 7\r\n\r\n'
                     b'\xff\xd8abc\xff\xd9\r\n']
