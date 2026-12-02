# coding=utf-8
"""Camera capacity policy: tier detection, limit table, clamps, viewer cap, recorder cap."""
import os
import threading
import time
from types import SimpleNamespace

import pytest

from aot.aot_flask.camera.base_camera import BaseCamera, CameraEvent
from aot.utils import camera_capacity as cc


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv(cc.TIER_ENV, raising=False)
    cc._reset_for_tests()
    yield
    cc._reset_for_tests()


@pytest.mark.parametrize('env,expected', [
    ({'host_pi_model': 'Raspberry Pi Zero 2 W Rev 1.0', 'cpu_cores': 4, 'mem_total_gb': 0.4}, 'low'),
    ({'pi_model': 'Raspberry Pi 3 Model B Plus Rev 1.3', 'cpu_cores': 4, 'mem_total_gb': 0.9}, 'low'),
    ({'host_pi_model': 'Raspberry Pi 4 Model B Rev 1.4', 'cpu_cores': 4, 'mem_total_gb': 3.7}, 'mid'),
    ({'host_pi_model': 'Raspberry Pi 5 Model B Rev 1.0', 'cpu_cores': 4, 'mem_total_gb': 7.8}, 'mid'),
    ({'host_pi_model': 'Raspberry Pi 4 Model B', 'cpu_cores': 4, 'mem_total_gb': 1.0}, 'low'),
    ({'cpu_cores': 2, 'mem_total_gb': 4.0}, 'mid'),
    ({'cpu_cores': 1, 'mem_total_gb': 8.0}, 'low'),
    ({'cpu_cores': 8, 'mem_total_gb': 16.0}, 'high'),
    ({'cpu_cores': 8, 'mem_total_gb': 4.0}, 'mid'),      # container memory limit
    ({'cpu_cores': 8, 'mem_total_gb': None}, 'high'),
])
def test_classify(env, expected):
    assert cc.classify(env) == expected


def test_tier_env_override_and_cache(monkeypatch):
    calls = []
    from aot.utils import system_environment
    monkeypatch.setattr(system_environment, 'detect',
                        lambda: calls.append(1) or {'cpu_cores': 2, 'mem_total_gb': 4})
    assert cc.tier() == 'mid' and cc.tier() == 'mid'
    assert len(calls) == 1
    monkeypatch.setenv(cc.TIER_ENV, 'low')
    assert cc.tier() == 'low'


def test_detection_error_fails_open(monkeypatch):
    from aot.utils import system_environment
    monkeypatch.setattr(system_environment, 'detect', lambda: 1 / 0)
    assert cc.tier() == 'high'


def test_table_tightens_with_stage():
    for t in cc.TIERS:
        n, w, o = (cc.limits(stage=s, tier_name=t) for s in cc.STAGES)
        for key in ('fps', 'edge', 'viewers', 'per_cam', 'recorders'):
            assert n[key] >= w[key] >= o[key] >= 1, (t, key)
    # more capable tiers never allow less
    for s in cc.STAGES:
        for key in ('fps', 'edge', 'viewers', 'recorders'):
            assert (cc.LIMITS['low'][s][key] <= cc.LIMITS['mid'][s][key]
                    <= cc.LIMITS['high'][s][key])
    assert cc.limits(stage='overload', tier_name='low')['heavy_ok'] is False


def test_stage_read_from_pressure(monkeypatch):
    from aot.utils import resource_pressure as rp
    monkeypatch.setattr(rp, 'peek', lambda: {'stage': rp.STAGE_OVERLOAD})
    assert cc.stage_name() == 'overload'
    monkeypatch.setattr(rp, 'peek', lambda: None)
    assert cc.stage_name() == 'normal'
    monkeypatch.setattr(rp, 'peek', lambda: 1 / 0)
    assert cc.stage_name() == 'normal'


def test_fps_clamp_and_snapshot_rate():
    lim = cc.limits(stage='normal', tier_name='mid')
    assert cc.stream_fps(30, lim) == lim['fps']
    assert cc.stream_fps(2, lim) == 2
    assert cc.stream_fps(None, lim) == 5
    over = cc.limits(stage='overload', tier_name='mid')       # reencode False
    assert cc.stream_fps(10, over) == cc.SNAPSHOT_FPS


def test_edge_uses_smaller_of_policy_and_camera_size():
    lim = cc.limits(stage='normal', tier_name='mid')           # 1280
    assert cc.stream_edge(1024, 768, lim) == 1024
    assert cc.stream_edge(4000, 3000, lim) == 1280
    assert cc.stream_edge(0, 0, lim) == 1280


def test_target_size():
    assert cc.target_size(2560, 1440, 1280) == (1280, 720)
    assert cc.target_size(640, 480, 1280) == (640, 480)
    w, h = cc.target_size(1001, 563, 500)
    assert max(w, h) <= 500 and w % 2 == 0 and h % 2 == 0


def test_viewer_check():
    lim = cc.limits(stage='normal', tier_name='low')           # 2 total, 2 per camera
    assert cc.viewer_check(1, 1, lim) is None
    assert cc.viewer_check(2, 2, lim).scope == 'camera'
    lim2 = cc.limits(stage='normal', tier_name='mid')          # 4 total, 3 per camera
    assert cc.viewer_check(1, 4, lim2).scope == 'total'
    assert cc.viewer_check(1, 4, lim2).status == 429


def test_base_camera_refuses_extra_viewer(monkeypatch, tmp_path):
    from aot.utils import camera_viewers as cv
    monkeypatch.setattr(cv, 'ROOT', str(tmp_path))
    monkeypatch.setenv(cc.TIER_ENV, 'low')                     # 2 per camera
    uid = 'cap-test-cam'
    first = cv.acquire(uid)
    cv.acquire(uid)                                            # two live viewers
    cam = BaseCamera.__new__(BaseCamera)
    cam.unique_id = uid
    with pytest.raises(cc.ViewerLimitExceeded):
        cam._check_viewer_limit()
    # a departed viewer (lease not refreshed) does not count
    old = time.time() - 60
    os.utime(first, (old, old))
    cam._check_viewer_limit()
    cam.release_viewer()


def test_select_recorders_order_and_stability():
    cands = [((3, 'c'), 'u3'), ((1, 'a'), 'u1'), ((2, 'b'), 'u2')]
    normal = cc.limits(stage='normal', tier_name='low')        # 2 recorders
    allowed, held = cc.select_recorders(cands, set(), normal)
    assert allowed == {'u1', 'u2'} and held == ['u3']
    # already running u3 keeps its slot ahead of lower ids
    allowed, held = cc.select_recorders(cands, {'u3'}, normal)
    assert allowed == {'u3', 'u1'} and held == ['u2']


def test_watch_never_stops_running_recorder_but_overload_does():
    cands = [((1, 'a'), 'u1'), ((2, 'b'), 'u2')]
    running = {'u1', 'u2'}
    watch = cc.limits(stage='watch', tier_name='low')
    base = cc.limits(stage='normal', tier_name='low')
    allowed, held = cc.select_recorders(cands, running, watch, base)
    assert allowed == running and not held
    over = cc.limits(stage='overload', tier_name='low')        # 1 recorder
    allowed, held = cc.select_recorders(cands, running, over, base)
    assert allowed == {'u1'} and held == ['u2']


def test_reconcile_holds_back_over_cap(monkeypatch, tmp_path):
    from aot.utils import camera_recorder as rec
    monkeypatch.setenv(cc.TIER_ENV, 'low')
    monkeypatch.setattr(rec, 'ffmpeg_path', lambda: '/bin/ffmpeg')
    monkeypatch.setattr(rec, '_write_state', lambda *a, **k: None)
    from aot.utils import camera_retention
    monkeypatch.setattr(camera_retention, 'capture_allowed', lambda: True)
    started = []
    monkeypatch.setattr(rec, '_start', lambda cam, r, now: started.append(cam.unique_id) or {
        'proc': SimpleNamespace(poll=lambda: None), 'started': now, 'sig': rec._signature(cam, r)})
    monkeypatch.setattr(rec, '_signature', lambda cam, r: ('s',))
    rec._procs.clear(); rec._fails.clear(); rec._held.clear()
    cams = [SimpleNamespace(id=i, unique_id='u%d' % i, name='c%d' % i, is_activated=True,
                            library='ip_camera', url_stream='rtsp://x/y',
                            capture_settings={'record': {'on': True}}) for i in (3, 1, 2)]
    try:
        state = rec.reconcile(cams, now=1000.0)
        assert sorted(started) == ['u1', 'u2']
        assert state['u3'] == {'state': 'stopped', 'reason': 'capacity'}
    finally:
        rec._procs.clear(); rec._fails.clear(); rec._held.clear()


# ── wave-1 integration (C0 + C1) ─────────────────────────────────────────────

def test_retention_video_prefix_matches_safe_and_old_names():
    from aot.utils import camera_retention as cr
    from aot.devices.camera import safe_name
    cam = SimpleNamespace(id=7, name='밭 A/1 (북)')
    prefixes = cr._prefix(cam, 'video')
    assert f'Video-{safe_name(cam.name)}-' in prefixes            # new naming
    assert 'Video-7-' in prefixes
    plain = SimpleNamespace(id=1, name='front door')
    assert 'Video-front_door-' in cr._prefix(plain, 'video')      # old space->_ naming
    assert f'Video-{safe_name(plain.name)}-' in cr._prefix(plain, 'video')


def test_camera_ts_text_uses_farm_clock(monkeypatch):
    from aot.aot_flask.utils import utils_general as ug
    from aot.utils import timekit
    seen = []
    real = timekit.to_tz
    monkeypatch.setattr(timekit, 'to_tz', lambda v, w: seen.append(w) or real(v, w))
    text = ug._camera_ts_text(0)
    assert len(text) == 19 and seen == [timekit.FARM]


def test_widget_never_reads_camera_password():
    import pathlib
    src = pathlib.Path('aot/widgets/widget_camera.py').read_text(encoding='utf-8')
    assert 'auth_password' not in src
    assert 'urlObj.password' not in src and 'btoa(' not in src


def test_stage_does_not_shrink_viewer_caps():
    """Streams raise pressure themselves; the viewer caps must not follow the stage."""
    for t in cc.TIERS:
        base = cc.limits(stage='normal', tier_name=t)
        for s in ('watch', 'overload'):
            lim = cc.limits(stage=s, tier_name=t)
            assert lim['viewers'] == base['viewers'] and lim['per_cam'] == base['per_cam'], (t, s)
    # pressure still lowers the work per viewer
    assert (cc.limits(stage='overload', tier_name='mid')['fps']
            < cc.limits(stage='normal', tier_name='mid')['fps'])


def test_second_viewer_admitted_under_overload():
    lim = cc.limits(stage='overload', tier_name='mid')
    assert cc.viewer_check(1, 1, lim) is None


def test_video_feed_not_counted_as_web_latency():
    from aot.utils import web_latency as wl
    assert wl.is_excluded('/video_feed/uid', {'Accept': '*/*'})
    assert wl.is_excluded('/video_feed/uid', {'Sec-Fetch-Dest': 'image'})


def test_closed_generator_frees_slot():
    from aot.aot_flask.routes_general import gen
    uid = 'gen-slot-cam'
    BaseCamera.event[uid] = CameraEvent()
    BaseCamera.frame[uid] = b'x'
    try:
        cam = BaseCamera.__new__(BaseCamera)
        cam.unique_id = uid
        cam.FRAME_WAIT_TIMEOUT = 1
        import threading as _t
        from aot.aot_flask.camera.base_camera import get_ident
        BaseCamera.event[uid].events[get_ident()] = [_t.Event(), time.time()]
        BaseCamera.event[uid].events[get_ident()][0].set()
        g = gen(cam)
        next(g)                                      # viewer is now registered and served
        assert BaseCamera.event[uid].active_viewers() == 1
        g.close()                                    # client went away
        assert BaseCamera.event[uid].active_viewers() == 0
    finally:
        BaseCamera.event.pop(uid, None)
        BaseCamera.frame.pop(uid, None)


def test_shared_camera_stream_not_counted_as_web_latency():
    from aot.utils import web_latency as wl
    assert wl.is_excluded('/api/cameras/shared/uid/stream', {'Accept': 'application/vnd.aot.v1+json'})
    assert not wl.is_excluded('/api/cameras/shared/uid/status', {'Accept': 'application/vnd.aot.v1+json'})
