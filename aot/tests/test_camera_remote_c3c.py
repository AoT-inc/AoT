# coding=utf-8
"""C3c — fixes for the defects the live experiment found (2026-11-29, VIGI behind a child AoT).

1 + 6  one upstream per camera across worker processes; the same offline state from every worker
2      a child under pressure slows the stream down instead of refusing it
3      one media listing (not one per kind) and one honest retry
5      the frame-rate cap is real on the shared stream
"""
import os
import time
from unittest import mock

import pytest

from aot.aot_flask.access import camera_share
from aot.aot_flask.camera import camera_remote_aot as rem
from aot.aot_flask.camera import remote_shared as shared
from aot.tests.camera_remote_support import JPEG, FakeClient, _cam, stop_relay_threads
from aot.tests.camera_share_support import (add_camera, hdr, make_world,  # noqa: F401
                                            share_app, write_still)


@pytest.fixture(autouse=True)
def _clean():
    rem.reset_state_for_tests()
    stop_relay_threads(('live', 'rc1'))
    rem._owned.clear()
    yield
    stop_relay_threads(('live', 'rc1'))
    rem._owned.clear()
    rem.reset_state_for_tests()


# ------------------------------------------------------------------ 5: frame-rate cap

def _run_cap(rate_hz, cap, seconds=10):
    t = [0.0]
    parts = []

    def source():
        for i in range(int(rate_hz * seconds)):
            t[0] = i / float(rate_hz)
            yield i

    for part in camera_share.cap_parts(source(), cap, clock=lambda: t[0]):
        parts.append(part)
    return len(parts) / float(seconds)


def test_cap_parts_holds_a_25fps_source_to_the_cap():
    fps = _run_cap(25, 15)
    assert 13.5 <= fps <= 15.5          # was ~25 before the cap existed
    assert _run_cap(25, 1) <= 1.3
    assert _run_cap(10, 15) == 10       # a slow source is untouched


def test_cap_parts_closes_the_source_so_the_viewer_slot_frees():
    closed = []

    def source():
        try:
            for i in range(1000):
                yield i
        finally:
            closed.append(True)

    gen = camera_share.cap_parts(source(), 15)
    next(gen)
    gen.close()
    assert closed == [True]


# ------------------------------------------------------------------ 2: no refusal under pressure

def test_overload_slows_the_stream_instead_of_refusing_it(share_app):    # noqa: F811
    from aot.utils import camera_capacity
    keys = make_world(share_app)
    add_camera(share_app, 'cam-v', share_view=True, library='opencv')
    got = {}

    class One(object):
        @classmethod
        def set_camera_options(cls, cam):
            pass

        def __init__(self, unique_id=None):
            pass

    def parts(_viewer):
        for i in range(500):
            yield b'--frame\r\n%d' % i

    lim = dict(camera_capacity.LIMITS['low']['overload'], tier='low', stage='overload')
    with mock.patch.object(camera_capacity, 'limits', return_value=lim), \
            mock.patch('aot.aot_flask.camera.camera_opencv.Camera', One), \
            mock.patch('aot.aot_flask.routes_general.gen', parts):
        resp = share_app.test_client().get('/api/cameras/shared/cam-v/stream',
                                           headers=hdr(keys['device']))
        got['code'] = resp.status_code
        got['n'] = len(list(resp.response))
        resp.close()
    assert got['code'] == 200                 # was 429 'live stream paused; use snapshots'
    assert got['n'] <= 2                      # snapshot rate (1/s): a burst of 500 parts keeps only the first


# ------------------------------------------------------------------ 3: one listing, one retry

class _MediaClient(object):
    host = 'child'

    def __init__(self, rows, fail_first=None, reject_multi=False):
        self.rows = rows
        self.calls = []
        self.fail_first = fail_first
        self.reject_multi = reject_multi

    def shared_media(self, cid, kind=None, start=None, end=None, limit=None, read_timeout=None):
        from aot.utils.remote_aot_client import RemoteAoTResponseError
        self.calls.append(kind)
        if self.reject_multi and kind and ',' in kind:
            err = RemoteAoTResponseError('bad kind')
            err.status, err.code, err.payload, err.retry_after = 400, 'bad_request', {}, None
            raise err
        if self.fail_first and len(self.calls) == 1:
            err = RemoteAoTResponseError('media rate limit')
            err.status, err.code, err.payload, err.retry_after = 429, 'rate_limited', {}, 1.0
            raise err
        kinds = kind.split(',') if kind else None
        return {'media': [r for r in self.rows if kinds is None or r['kind'] in kinds]}


ROWS = [{'ref': 'a', 'ts': '2026-11-29T01:00:00+00:00', 'kind': 'still', 'bytes': 1},
        {'ref': 'b', 'ts': '2026-11-29T02:00:00+00:00', 'kind': 'timelapse', 'bytes': 1},
        {'ref': 'v', 'ts': '2026-11-29T03:00:00+00:00', 'kind': 'video', 'bytes': 1}]


def _list(client, **kw):
    cam = _cam()
    sleeps = []
    with mock.patch('aot.aot_flask.camera.camera_remote_aot._client', return_value=(client, 'r1')):
        rows = rem.list_media(cam, kind=('still', 'timelapse'), sleep=sleeps.append, **kw)
    return rows, sleeps


def test_both_kinds_are_listed_in_one_request():
    c = _MediaClient(ROWS)
    rows, _ = _list(c)
    assert c.calls == ['still,timelapse']             # was two calls 150 ms apart (one got a 429)
    assert sorted(r['ref'] for r in rows) == ['a', 'b']


def test_429_waits_for_retry_after_once_then_succeeds():
    c = _MediaClient(ROWS, fail_first=True)
    rows, sleeps = _list(c)
    assert len(rows) == 2 and c.calls == ['still,timelapse'] * 2
    assert sleeps == [1.0]                            # Retry-After, never longer than LIST_RETRY_MAX_S


def test_second_429_is_raised_not_looped():
    from aot.utils.remote_aot_client import RemoteAoTResponseError

    class Always(_MediaClient):
        def shared_media(self, *a, **k):
            self.calls.append(k.get('kind'))
            err = RemoteAoTResponseError('media rate limit')
            err.status, err.code, err.payload, err.retry_after = 429, 'rate_limited', {}, 9.0
            raise err

    c = Always(ROWS)
    with pytest.raises(RemoteAoTResponseError):
        _list(c)
    assert len(c.calls) == 2                          # one retry, nothing more


def test_old_child_without_multi_kind_falls_back_to_one_call_per_kind():
    c = _MediaClient(ROWS, reject_multi=True)
    rows, _ = _list(c)
    assert c.calls == ['still,timelapse', 'still', 'timelapse']
    assert sorted(r['ref'] for r in rows) == ['a', 'b']


def test_child_media_endpoint_accepts_a_kind_list(share_app):         # noqa: F811
    keys = make_world(share_app)
    add_camera(share_app, 'cam-m', share_view=True, library='opencv')
    for kind, name in (('still', 'Still-1.jpg'), ('timelapse', 'Timelapse-1.jpg'), ('video', 'Video-1.mp4')):
        write_still(share_app, 'cam-m', name=name, kind=kind)
    camera_share._reset_for_tests()
    h = hdr(keys['device'])
    c = share_app.test_client()
    both = c.get('/api/cameras/shared/cam-m/media?kind=still,timelapse', headers=h)
    assert both.status_code == 200
    assert {m['kind'] for m in both.get_json()['media']} == {'still', 'timelapse'}
    camera_share._reset_for_tests()
    bad = c.get('/api/cameras/shared/cam-m/media?kind=still,nope', headers=h)
    assert bad.status_code == 400


# ------------------------------------------------------------------ 6: the same state from every worker

def test_offline_state_is_one_fact_for_every_worker():
    """Two workers = two module copies; here two readers of the same shared files."""
    from aot.utils.remote_aot_client import RemoteAoTUnreachable
    cam = _cam()
    c = FakeClient()
    with mock.patch('aot.aot_flask.camera.camera_remote_aot._client', return_value=(c, 'r1')):
        first = rem.snapshot(cam, now=100.0)
        assert first['data'] == JPEG
        c.snap_error = RemoteAoTUnreachable('down')
        down = rem.snapshot(cam, now=102.0)
        since = down['offline_since']
        assert down['error'] == 'offline' and since
        # another worker (fresh in-process state, same files) sees the same facts
        other = rem.snapshot_cached('rc1')
        assert other['offline_since'] == since and other['data'] == JPEG
        # a status call elsewhere does not invent a different start time
        assert rem._mark_offline('rc1', 999.0) == since


def test_the_lock_holder_alone_asks_the_child():
    cam = _cam()
    c = FakeClient()
    with mock.patch('aot.aot_flask.camera.camera_remote_aot._client', return_value=(c, 'r1')):
        with shared.Lock('rc1', 'snap') as other_worker:
            assert other_worker.held
            out = rem.snapshot(cam, now=50.0)      # lost the lock: serves the file, does not call
            assert c.snap_calls == 0 and out['data'] is None
        rem.snapshot(cam, now=51.0)
        assert c.snap_calls == 1


# ------------------------------------------------------------------ 1: one upstream across workers

def test_live_relay_one_upstream_for_two_workers(monkeypatch):
    """Worker A owns the upstream; worker B (lock taken) follows the shared frame file."""
    import threading
    cam = _cam()
    c = FakeClient()
    uid = cam.unique_id
    monkeypatch.setattr(rem, '_client', lambda camera: (c, 'r1'))
    monkeypatch.setattr(rem, 'load_camera_settings', lambda u, fallback=None: cam)
    BaseCamera = rem.BaseCamera
    out = {'owner': [], 'follower': []}
    # follower beat first so the owner publishes
    shared.touch(uid, 'watch.99999')
    stop = threading.Event()

    def beat():
        while not stop.is_set():
            shared.touch(uid, 'watch.99999')
            time.sleep(0.2)
    threading.Thread(target=beat, daemon=True).start()

    BaseCamera.running[uid] = True
    BaseCamera.last_access[uid] = time.time()
    owner = rem.Camera.frames(uid)
    t0 = time.time()
    while len(out['owner']) < 3 and time.time() - t0 < 5:
        BaseCamera.last_access[uid] = time.time()
        f = next(owner)
        if f:
            out['owner'].append(f)
    assert len(out['owner']) == 3 and c.stream_calls == 1
    # second "worker": cannot take the lock the first generator holds -> follows the file
    follower = rem.Camera._follow(uid)
    got = []
    t0 = time.time()
    while len(got) < 2 and time.time() - t0 < 5:
        BaseCamera.last_access[uid] = time.time()
        next(owner)                                   # owner keeps publishing
        f = next(follower)
        if f:
            got.append(f)
    stop.set()
    owner.close()
    follower.close()
    assert got and all(g == JPEG for g in got)
    assert c.stream_calls == 1                        # the follower never opened a connection


def test_follower_takes_over_when_the_owner_is_gone():
    uid = 'rc1'
    BaseCamera = rem.BaseCamera
    BaseCamera.running[uid] = True
    BaseCamera.last_access[uid] = time.time()
    with mock.patch.object(rem, 'TAKEOVER_TRY_S', 0.0):
        follower = rem.Camera._follow(uid)
        # no lock holder anywhere -> _follow returns so frames() can become the owner
        deadline = time.time() + 3
        ended = False
        while time.time() < deadline:
            try:
                next(follower)
            except StopIteration:
                ended = True
                break
    assert ended


def test_owner_stays_alive_for_a_following_worker_and_followers_do_not_hold_each_other():
    uid = 'rc1'
    BaseCamera = rem.BaseCamera
    BaseCamera.running[uid] = True
    BaseCamera.last_access[uid] = time.time() - 60          # no local viewer
    shared.touch(uid, 'watch.4242')                           # another worker is watching
    rem._owned.add(uid)
    assert rem.Camera.should_stop(uid) is False               # the owner keeps the connection
    rem._owned.discard(uid)
    BaseCamera.last_access[uid] = time.time() - 60
    assert rem.Camera.should_stop(uid) is True                # a follower never keeps itself alive
