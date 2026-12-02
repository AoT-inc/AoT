# coding=utf-8
"""VIGI·ONVIF live streams follow the configured fps (clamped by the capacity policy).

The frame hub hands over every frame the camera sends (a VIGI sub stream is ~23 fps); before
this the adapters forwarded all of them and one viewer used ~1.5 MB/s (measured 2026-11-29).
"""
import importlib
import threading
from types import SimpleNamespace

import pytest


class _Hub:
    dead_reason = None

    def __init__(self):
        self.subs = {}

    def subscribe(self, cb, rate_hz=None, want='jpeg'):
        self.subs[len(self.subs) + 1] = cb
        return len(self.subs)

    def unsubscribe(self, token):
        self.subs.pop(token, None)


@pytest.mark.parametrize('lib', ['vigi', 'onvif'])
def test_frames_are_limited_to_stream_interval(lib, monkeypatch):
    mod = importlib.import_module('aot.aot_flask.camera.camera_' + lib)
    hub = _Hub()
    clock = {'t': 100.0}
    monkeypatch.setattr(mod.runtime, 'live_hub', lambda uid: hub)
    monkeypatch.setattr(mod.F, 'LatestFrameFile', lambda uid: (lambda frame: None))
    monkeypatch.setattr(mod.time, 'monotonic', lambda: clock['t'])
    monkeypatch.setattr(mod.Camera, 'should_stop', staticmethod(lambda uid: False))
    seen = []
    monkeypatch.setattr(mod.BaseCamera, 'stream_interval',
                        staticmethod(lambda fps: seen.append(fps) or 0.2))
    monkeypatch.setitem(mod.Camera.camera_options, 'cam1', SimpleNamespace(stream_fps=5))

    out = []
    done = threading.Event()

    def consume():
        for jpeg in mod.Camera.frames('cam1'):
            if jpeg is None:           # no frame for 1 s: the feed below is finished
                break
            out.append(jpeg)
        done.set()

    worker = threading.Thread(target=consume, daemon=True)
    worker.start()
    for _ in range(200):               # wait for the subscription
        if hub.subs:
            break
        threading.Event().wait(0.01)
    on_frame = hub.subs[1]
    # 1 second of a 20 fps camera, each frame handed over only after the last was handled
    for i in range(20):
        clock['t'] = 100.0 + i * 0.05
        on_frame(SimpleNamespace(jpeg=b'f%d' % i))
        threading.Event().wait(0.02)
    assert done.wait(5)
    assert 4 <= len(out) <= 6, out     # ~5 fps, not 20
    assert out[0] == b'f0'             # the first frame is not delayed
    assert set(seen) == {5}            # the camera's own setting is what gets clamped
    assert not hub.subs                # both subscriptions released
