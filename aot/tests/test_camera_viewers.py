# coding=utf-8
"""Viewer slots are counted over all gunicorn workers (leases in a shared directory)."""
import os
import subprocess
import sys
import time

import pytest

from aot.utils import camera_capacity as cc
from aot.utils import camera_viewers as cv

# the child exits right after acquiring, so its lease is "dead pid" — the parent test keeps it alive
# by holding the process: sleep until the parent has counted it.
_CHILD = ("import sys, time; from aot.utils import camera_viewers as cv; "
          "cv.ROOT = sys.argv[1]; cv.acquire(sys.argv[2]); print('ok', flush=True); time.sleep(float(sys.argv[3]))")


@pytest.fixture(autouse=True)
def _root(monkeypatch, tmp_path):
    monkeypatch.setattr(cv, 'ROOT', str(tmp_path / 'reg'))
    monkeypatch.setenv(cc.TIER_ENV, 'mid')                     # 4 total, 3 per camera


def _spawn_viewers(reg, cam, n, hold=30):
    procs = []
    for _ in range(n):
        p = subprocess.Popen([sys.executable, '-c', _CHILD, reg, cam, str(hold)],
                             stdout=subprocess.PIPE, text=True)
        assert p.stdout.readline().strip() == 'ok'
        procs.append(p)
    return procs


def test_other_process_viewers_count_and_dead_process_slots_are_reclaimed(tmp_path):
    """Viewers held by other processes (workers) count; when a worker dies its slots free at once."""
    reg = str(tmp_path / 'reg')
    procs = _spawn_viewers(reg, 'camA', 3)
    try:
        with pytest.raises(cc.ViewerLimitExceeded) as e:               # per-camera cap (3) reached
            cv.acquire('camA')
        assert e.value.scope == 'camera'
        cv.acquire('camB')                                             # 4th overall
        with pytest.raises(cc.ViewerLimitExceeded) as e:
            cv.acquire('camC')
        assert e.value.scope == 'total'
    finally:
        for p in procs:
            p.kill()
            p.wait()
    # the leases are still fresh (heartbeat) but their processes are gone: not counted, files removed
    assert cv.counts()[1].get('camA', 0) == 0
    cv.acquire('camA')


def test_two_registries_do_not_see_each_other(tmp_path, monkeypatch):
    """Two installs (or a test run) on one host use different directories."""
    monkeypatch.setattr(cv, 'ROOT', None)
    monkeypatch.setenv(cv.ENV_DIR, str(tmp_path / 'one'))
    cv.acquire('camA')
    cv.acquire('camA')
    assert cv.counts()[0] == 2
    monkeypatch.setenv(cv.ENV_DIR, str(tmp_path / 'two'))
    assert cv.counts()[0] == 0
    monkeypatch.delenv(cv.ENV_DIR)
    derived = cv.root()
    monkeypatch.setattr('aot.config.INSTALL_DIRECTORY', '/somewhere/else')
    assert cv.root() != derived and 'aot-viewers-' in cv.root()


def test_release_and_stale():
    a = cv.acquire('camA')
    assert cv.counts()[0] == 1
    cv.release(a)
    assert cv.counts()[0] == 0
    b = cv.acquire('camA')
    old = time.time() - cv.STALE_S - 1
    os.utime(b, (old, old))
    assert cv.counts()[0] == 0                                 # a viewer that stopped refreshing is gone
    cv.touch(b)
    assert cv.counts()[0] == 1


def test_left_and_purge():
    lim = cc.limits(stage='normal', tier_name='mid')
    cv.acquire('camA')
    assert cv.left('camA', lim) == 2 and cv.left('camB', lim) == 3
    dead = cv.acquire('camA')
    old = time.time() - cv.PURGE_S - 1
    os.utime(dead, (old, old))
    cv.counts()
    assert not os.path.exists(dead)


def test_vigi_stream_obeys_fps_cap(monkeypatch):
    """The hub delivers every camera frame; a local VIGI viewer still gets at most the policy rate."""
    import threading
    from types import SimpleNamespace
    from aot.aot_flask.camera import camera_vigi as cvg
    monkeypatch.setenv(cc.TIER_ENV, 'mid')                     # fps cap 10 (normal stage)
    monkeypatch.setattr(cc, 'stage_name', lambda: 'normal')
    callbacks = []
    hub = SimpleNamespace(dead_reason=None, subscribe=lambda cb: callbacks.append(cb) or len(callbacks),
                          unsubscribe=lambda t: None)
    monkeypatch.setattr(cvg.runtime, 'live_hub', lambda uid: hub)
    monkeypatch.setattr(cvg.F, 'LatestFrameFile', lambda uid: (lambda frame: None))
    cvg.Camera.camera_options['v1'] = SimpleNamespace(stream_fps=30)
    cvg.BaseCamera.running['v1'] = True
    cvg.BaseCamera.last_access['v1'] = time.time()
    got = []

    def feed():
        t0 = time.monotonic()
        while time.monotonic() - t0 < 1.0:                     # 50 fps for one second
            callbacks[0](SimpleNamespace(jpeg=b'j'))
            time.sleep(0.02)
        cvg.BaseCamera.running['v1'] = False

    it = cvg.Camera.frames('v1')
    first = next(it)                                           # subscribes; may be None (no frame yet)
    threading.Thread(target=feed, daemon=True).start()
    for f in it:
        if f:
            got.append(f)
    assert 5 <= len(got) <= 12, len(got)
