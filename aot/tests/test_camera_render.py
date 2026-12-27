# coding=utf-8
"""Timelapse → video render: gate, frame selection, never in the caller, no final file unless ffmpeg succeeds."""
import os
import subprocess
import sys
import time
from types import SimpleNamespace as NS

import pytest

from aot.utils import camera_capacity as cc
from aot.utils import camera_render as cr


@pytest.fixture
def cam(tmp_path, monkeypatch):
    monkeypatch.setattr(cr, 'STATE_DIR', str(tmp_path / 'state'))
    tl, vid = tmp_path / 'tl', tmp_path / 'vid'
    tl.mkdir(); vid.mkdir()
    c = NS(id=7, unique_id='u-render', name='Gate cam', path_still=None, path_timelapse=str(tl),
           path_video=str(vid), library='ip_camera')
    monkeypatch.setattr(cr, 'ffmpeg_path', lambda: sys.executable)
    monkeypatch.setattr(cr, 'tz_of', lambda uid: __import__('datetime').timezone.utc)
    monkeypatch.setattr(cr.camera_retention, 'capture_allowed', lambda p=None: True)
    monkeypatch.setenv(cc.TIER_ENV, 'mid')
    monkeypatch.setattr(cc, 'stage_name', lambda: 'normal')
    # two frames on 2026-11-01 (UTC), one on the next day
    for name, ts in (('Timelapse-7-a.jpg', 1793491200), ('Timelapse-7-b.jpg', 1793491260),
                     ('Timelapse-7-c.jpg', 1793491200 + 86400)):
        p = tl / name
        p.write_bytes(b'x')
        os.utime(p, (ts, ts))
    return c


def _day(ts):
    return time.strftime('%Y-%m-%d', time.gmtime(ts))


def test_frames_of_day(cam):
    day = _day(1793491200)
    assert len(cr.frames_of_day(cam, day)) == 2


@pytest.mark.parametrize('tier,stage', [('low', 'normal'), ('mid', 'watch'), ('mid', 'overload')])
def test_refused_when_system_is_busy_or_small(cam, monkeypatch, tier, stage):
    monkeypatch.setenv(cc.TIER_ENV, tier)
    monkeypatch.setattr(cc, 'stage_name', lambda: stage)
    called = []
    r = cr.start(cam, _day(1793491200), popen=lambda *a, **k: called.append(1))
    assert r == {'ok': False, 'reason': 'heavy'} and not called


def test_no_frames_and_ffmpeg_missing(cam, monkeypatch):
    assert cr.start(cam, '2020-01-01')['reason'] == 'no_frames'
    monkeypatch.setattr(cr, 'ffmpeg_path', lambda: None)
    assert cr.start(cam, _day(1793491200))['reason'] == 'ffmpeg'


def test_success_returns_before_the_job_ends_and_moves_file(cam, monkeypatch):
    day = _day(1793491200)
    # a stand-in "ffmpeg" that takes a moment and writes the .part file (last argument)
    code = "import sys,time; time.sleep(1); open(sys.argv[-1],'wb').write(b'mp4')"

    def fake_popen(cmd, **kw):
        return subprocess.Popen([sys.executable, '-c', code, cmd[-1]], **kw)

    t0 = time.time()
    r = cr.start(cam, day, popen=fake_popen)
    assert r['ok'] and r['frames'] == 2 and time.time() - t0 < 0.9      # did not wait for the job
    assert cr.status(cam.unique_id)['state'] == 'running'
    assert cr.start(cam, day, popen=fake_popen)['reason'] == 'busy'
    final = os.path.join(cam.path_video, cr.out_name(cam, day))
    for _ in range(50):
        if cr.status(cam.unique_id)['state'] != 'running':
            break
        time.sleep(0.2)
    assert cr.status(cam.unique_id)['state'] == 'done'
    assert os.path.exists(final) and not os.path.exists(final + '.part')
    assert cr.start(cam, day, popen=fake_popen)['reason'] == 'exists'


def test_failed_job_leaves_no_file(cam):
    day = _day(1793491200)

    def bad_popen(cmd, **kw):
        return subprocess.Popen([sys.executable, '-c', "open(__import__('sys').argv[1],'wb').write(b'half'); raise SystemExit(1)",
                                 cmd[-1]], **kw)

    assert cr.start(cam, day, popen=bad_popen)['ok']
    for _ in range(50):
        if cr.status(cam.unique_id)['state'] != 'running':
            break
        time.sleep(0.2)
    assert cr.status(cam.unique_id)['state'] == 'failed'
    assert os.listdir(cam.path_video) == []


def test_lost_process_is_reported_failed(cam):
    cr._write(cam.unique_id, state='running', pid=99999999, part=os.path.join(cam.path_video, 'x.part'))
    assert cr.status(cam.unique_id)['state'] == 'failed'


def test_ffmpeg_command_scales_to_policy_edge():
    cmd = cr.ffmpeg_cmd('/usr/bin/ffmpeg', 'l.txt', 'o.part', 1280)
    assert 'scale=w=1280:h=1280:force_original_aspect_ratio=decrease:force_divisible_by=2' in cmd
    assert cmd[-1] == 'o.part' and '-threads' in cmd


def test_frames_of_day_follow_camera_clock_across_dst_fall_back(cam, monkeypatch):
    """New York 2026-11-01 has 25 hours: frames at 01:30 EDT and 01:30 EST are both on that day."""
    import pytz
    ny = pytz.timezone('America/New_York')
    monkeypatch.setattr(cr, 'tz_of', lambda uid: ny)
    first = 1793511000                                   # 2026-11-01 05:30 UTC = 01:30 EDT
    for name, ts in (('Timelapse-7-d.jpg', first), ('Timelapse-7-e.jpg', first + 3600),
                     ('Timelapse-7-f.jpg', first + 86400)):
        p = os.path.join(cam.path_timelapse, name)
        open(p, 'wb').write(b'x')
        os.utime(p, (ts, ts))
    names = sorted(os.path.basename(p) for p in cr.frames_of_day(cam, '2026-11-01'))
    assert names == ['Timelapse-7-c.jpg', 'Timelapse-7-d.jpg', 'Timelapse-7-e.jpg']   # f is 2026-11-02 00:30 EST


def test_real_shell_wrapper_moves_file_and_survives_lost_worker(cam, monkeypatch, tmp_path):
    """With the real popen the shell, not the web worker, puts the finished file in place."""
    fake = tmp_path / 'fakeffmpeg'
    fake.write_text('#!/bin/sh\nsleep 1\nfor a; do last="$a"; done\necho mp4 > "$last"\n')
    fake.chmod(0o755)
    monkeypatch.setattr(cr, 'ffmpeg_path', lambda: str(fake))
    day = _day(1793491200)
    assert cr.start(cam, day)['ok']
    # simulate the worker having been recycled: drop the bookkeeping thread's chance to finish
    monkeypatch.setattr(cr, '_finish', lambda *a, **k: None)
    final = os.path.join(cam.path_video, cr.out_name(cam, day))
    for _ in range(50):
        if os.path.exists(final):
            break
        time.sleep(0.2)
    assert os.path.exists(final) and not os.path.exists(final + '.part')
    time.sleep(0.3)
    assert cr.status(cam.unique_id)['state'] in ('running', 'done')
    cr._write(cam.unique_id, **dict(cr.status(cam.unique_id), state='running', pid=99999999))
    assert cr.status(cam.unique_id)['state'] == 'done'      # promoted, not "lost"


def test_two_starts_cannot_both_run(cam):
    day = _day(1793491200)
    procs = []

    def slow(cmd, **kw):
        p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(2)'], **kw)
        procs.append(p)
        return p

    assert cr.start(cam, day, popen=slow)['ok']
    assert cr.start(cam, day, popen=slow)['reason'] == 'busy'
    assert len(procs) == 1
    procs[0].wait()


def test_state_writes_from_two_threads_do_not_collide(cam):
    """The request thread (status) and the job thread (_finish) both write one camera's state file.
    A temp name shared by the whole process made one rename fail with FileNotFoundError."""
    import json
    import threading
    uid = cam.unique_id
    errors = []
    gate = threading.Barrier(2)

    def writer(tag):
        gate.wait()
        for i in range(300):
            try:
                cr._write(uid, state='running', tag=tag, i=i)
            except Exception as exc:                            # noqa: BLE001
                errors.append(exc)
                return

    threads = [threading.Thread(target=writer, args=(t,)) for t in ('a', 'b')]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    with open(cr._state_path(uid)) as f:
        assert json.load(f)['state'] == 'running'
    assert [n for n in os.listdir(cr.STATE_DIR) if n.endswith('.tmp')] == []    # no temp left behind
