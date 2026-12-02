# coding=utf-8
from types import SimpleNamespace as NS

from aot.utils import camera_liveness as lv


def cam(**kw):
    base = dict(unique_id='c1', library='ip_camera', is_activated=True, still_last_ts=None, capture_settings={})
    base.update(kw)
    return NS(**base)


def test_inactive_and_auth():
    assert lv.evaluate(cam(is_activated=False), now=1000)['state'] == 'inactive'
    assert lv.evaluate(cam(), now=1000, auth_state='locked')['state'] == 'offline'


def test_scheduled_camera_goes_offline_after_three_intervals():
    c = cam(still_last_ts=1000.0, capture_settings={'still': {'interval': 300}})
    assert lv.evaluate(c, now=1000 + 899)['state'] == 'online'
    r = lv.evaluate(c, now=1000 + 901)
    assert r['state'] == 'offline' and r['age'] == 901
    assert lv.evaluate(cam(capture_settings={'still': {'interval': 300}}), now=5)['state'] == 'offline'


def test_unscheduled_camera_is_unknown_not_offline():
    c = cam(still_last_ts=1000.0)
    assert lv.evaluate(c, now=1050)['state'] == 'online'
    assert lv.evaluate(c, now=9000)['state'] == 'unknown'
    assert lv.evaluate(cam(), now=9000)['state'] == 'unknown'


def test_newest_signal_wins():
    c = cam(still_last_ts=100.0)
    r = lv.evaluate(c, now=1000, frame_ts=990.0)
    assert r['state'] == 'online' and r['source'] == 'frame' and r['age'] == 10
