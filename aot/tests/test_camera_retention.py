# coding=utf-8
"""Camera file cleanup rules (aot/utils/camera_retention.py)."""
import os
from types import SimpleNamespace

import pytest

from aot.utils import camera_retention as cr

DAY = cr.DAY_S
NOW = 1_800_000_000.0


def _cam(tmp_path, **kw):
    base = dict(id=3, unique_id='cam-uid', name='Front Door', path_still='', path_timelapse='',
                path_video='', still_last_file=None, timelapse_last_file=None, capture_settings={})
    base.update(kw)
    return SimpleNamespace(**base)


def _touch(path, age_days, size=10):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as f:
        f.write(b'x' * size)
    t = NOW - age_days * DAY
    os.utime(path, (t, t))
    return path


@pytest.fixture
def cams_root(tmp_path, monkeypatch):
    root = tmp_path / 'cameras'
    root.mkdir()
    monkeypatch.setattr('aot.config.PATH_CAMERAS', str(root))
    return root


def test_retention_missing_means_keep_all(tmp_path):
    rules = cr.retention_of(_cam(tmp_path))
    assert rules == {'still_days': None, 'timelapse_days': None, 'video_days': None, 'max_mb': None}


def test_parse_form_units_and_bounds():
    out = cr.parse_form({'still_keep_value': '90', 'still_keep_unit': 'd',
                         'timelapse_keep_value': '', 'timelapse_keep_unit': 'd',
                         'video_keep_value': '36', 'video_keep_unit': 'h',
                         'retention_max_gb': '0.001'})
    assert out == {'still_days': 90, 'timelapse_days': None, 'video_days': 1.5,
                   'max_mb': cr.MAX_MB_BOUNDS[0]}
    assert cr.parse_form({'name': 'a'}) is None
    bad = cr.parse_form({'timelapse_keep_value': '-3', 'timelapse_keep_unit': 'd', 'retention_max_gb': ''})
    assert bad['timelapse_days'] is None and bad['max_mb'] is None


def test_duration_helpers():
    assert cr.duration_s('15', 'min') == 900
    assert cr.duration_s('x', 'min') is None and cr.duration_s('5', 'week') is None
    assert cr.split_duration(900, ('h', 'min', 's')) == (15, 'min')
    assert cr.split_duration(5400, ('h', 'min', 's')) == (90, 'min')
    assert cr.split_duration(None) == ('', 'd')


def test_age_deletes_old_keeps_newest_and_last_file(tmp_path, cams_root):
    cam = _cam(tmp_path, capture_settings={'retention': {'timelapse_days': 30}},
               timelapse_last_file='Timelapse-3-Front_Door-a-img-00001.jpg')
    d = cams_root / 'cam-uid' / 'timelapse'
    last = _touch(str(d / 'Timelapse-3-Front_Door-a-img-00001.jpg'), 60)   # protected by name
    old = _touch(str(d / 'Timelapse-3-Front_Door-a-img-00002.jpg'), 40)
    new = _touch(str(d / 'Timelapse-3-Front_Door-a-img-00003.jpg'), 1)
    s = cr.clean_camera(cam, NOW)
    assert s['deleted'] == 1
    assert os.path.exists(last) and os.path.exists(new) and not os.path.exists(old)
    assert s['timelapse']['count'] == 2


def test_newest_kept_even_when_all_are_old(tmp_path, cams_root):
    cam = _cam(tmp_path, capture_settings={'retention': {'still_days': 7}})
    d = cams_root / 'cam-uid' / 'still'
    a = _touch(str(d / 'Still-3-Front_Door-1.jpg'), 30)
    b = _touch(str(d / 'Still-3-Front_Door-2.jpg'), 20)
    cr.clean_camera(cam, NOW)
    assert not os.path.exists(a) and os.path.exists(b)


def test_custom_folder_only_own_files(tmp_path, cams_root):
    shared = tmp_path / 'home'
    cam = _cam(tmp_path, path_still=str(shared), capture_settings={'retention': {'still_days': 7}})
    other_cam = _touch(str(shared / 'Still-4-Back-1.jpg'), 100)
    user_file = _touch(str(shared / 'notes.jpg'), 100)
    nested = _touch(str(shared / 'sub' / 'Still-3-Front_Door-0.jpg'), 100)
    mine_old = _touch(str(shared / 'Still-3-Front_Door-1.jpg'), 100)
    _touch(str(shared / 'Still-3-Front_Door-2.jpg'), 1)
    outside = _touch(str(tmp_path / 'outside' / 'Still-3-Front_Door-9.jpg'), 100)
    os.symlink(outside, str(shared / 'Still-3-Front_Door-link.jpg'))
    s = cr.clean_camera(cam, NOW)
    assert s['deleted'] == 1 and not os.path.exists(mine_old)
    for p in (other_cam, user_file, nested, outside):
        assert os.path.exists(p)


def test_size_cap_timelapse_first(tmp_path, cams_root):
    mb = 1024 * 1024
    cam = _cam(tmp_path, capture_settings={'retention': {'max_mb': 10}})
    base = cams_root / 'cam-uid'
    s1 = _touch(str(base / 'still' / 'Still-3-Front_Door-1.jpg'), 50, 4 * mb)
    s2 = _touch(str(base / 'still' / 'Still-3-Front_Door-2.jpg'), 40, 4 * mb)
    t1 = _touch(str(base / 'timelapse' / 'Timelapse-3-Front_Door-a-img-00001.jpg'), 1, 2 * mb)
    t2 = _touch(str(base / 'timelapse' / 'Timelapse-3-Front_Door-a-img-00002.jpg'), 0.5, 2 * mb)
    # 12 MB > 10 MB: the oldest timelapse frame goes first, newest of each kind stays.
    s = cr.clean_camera(cam, NOW)
    assert not os.path.exists(t1)
    assert all(os.path.exists(p) for p in (s1, s2, t2))
    assert s['total_bytes'] == 10 * mb


def test_shared_video_folder_skipped(tmp_path, cams_root):
    vd = tmp_path / 'vids'
    a = _cam(tmp_path, path_video=str(vd), capture_settings={'retention': {'video_days': 1}})
    b = _cam(tmp_path, id=4, unique_id='b', name='Back', path_video=str(vd))
    old = _touch(str(vd / 'Video-Front_Door-1.h264'), 10)
    _touch(str(vd / 'Video-Front_Door-2.h264'), 0)
    shared = cr.shared_video_dirs([a, b])
    cr.clean_camera(a, NOW, shared)
    assert os.path.exists(old)
    cr.clean_camera(a, NOW, set())
    assert not os.path.exists(old)


def test_delete_cap_per_run(tmp_path):
    files = {'timelapse': [(NOW - 100 * DAY + i, 1, f'/x/{i:06d}') for i in range(cr.MAX_DELETES_PER_RUN + 50)]}
    out = cr.plan(files, {'timelapse_days': 1}, NOW)
    assert len(out) == cr.MAX_DELETES_PER_RUN
    assert out[0] == '/x/000000'


@pytest.mark.parametrize('tz', ['Asia/Seoul', 'America/New_York', 'Europe/Berlin'])
def test_age_independent_of_process_timezone(tmp_path, cams_root, monkeypatch, tz):
    # mtime is a UTC instant; the process TZ (and DST) must not change the result.
    monkeypatch.setenv('TZ', tz)
    if hasattr(__import__('time'), 'tzset'):
        __import__('time').tzset()
    files = {'still': [(NOW - 7 * DAY - 1, 1, '/a'), (NOW - 7 * DAY + 1, 1, '/b'), (NOW, 1, '/c')]}
    assert cr.plan(files, {'still_days': 7}, NOW) == ['/a']


def test_disk_guard_thresholds():
    gb = 1 << 30
    assert cr.disk_low(0.5 * gb, 100 * gb)          # under 1 GiB
    assert cr.disk_low(4 * gb, 100 * gb)            # under 5 %
    assert not cr.disk_low(6 * gb, 100 * gb)
    assert not cr.disk_low(None, None)              # unknown → do not stop capture


def test_orphans_and_delete_camera_files(tmp_path, cams_root):
    live = _touch(str(cams_root / 'live' / 'still' / 'Still-1-A-1.jpg'), 1)
    fn = _touch(str(cams_root / 'func' / 'still' / 'Still-x.jpg'), 1)
    gone = _touch(str(cams_root / 'gone' / 'timelapse' / 'Timelapse-9-Z-a-img-00001.jpg'), 1, 7)
    stray = _touch(str(cams_root / 'gone' / 'timelapse' / 'keep.txt'), 1)
    orphans = cr.find_orphans({'live', 'func'})
    assert orphans == [{'id': 'gone', 'files': 1, 'bytes': 7}]
    assert cr.delete_orphans({'live', 'func'}) == 1
    assert not os.path.exists(gone) and os.path.exists(stray)
    assert os.path.exists(live) and os.path.exists(fn)

    cam = _cam(tmp_path, unique_id='live', id=1, name='A')
    assert cr.delete_camera_files(cam) == 1
    assert not os.path.exists(cams_root / 'live')
