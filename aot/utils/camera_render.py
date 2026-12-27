# coding=utf-8
"""Render one day of a camera's timelapse frames into an MP4 (a heavy job).

- Gate: ``camera_capacity.limits()['heavy_ok']`` (tier × pressure stage). Refused otherwise, never queued.
- Not in the request thread: the request only starts ffmpeg (low priority, one thread) and returns; a
  small daemon thread waits for it and moves the finished file into place.
- One render at a time on this host (a state file per camera, checked for a live pid).
- The result is written to the camera's *video* folder as ``Video-<id>-<name>-timelapse-<day>.mp4``, so the
  records viewer lists it with the recordings and the usual retention rules apply to it.
- A half-written file is only ever ``*.part``; a render that died leaves no final file.
"""
import fcntl
import json
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time

from aot.utils import camera_capacity, camera_retention
from aot.utils.camera_recorder import ffmpeg_path
from aot.utils.timekit import to_tz, tz_of

logger = logging.getLogger(__name__)

FPS = 24
#: Most frames one render takes (a 1-second timelapse makes 86,400 a day).
MAX_FRAMES = 20000
STATE_DIR = os.path.join(tempfile.gettempdir(), 'aot_camera_render_%d' % os.getuid())


def _state_path(uid):
    return os.path.join(STATE_DIR, '%s.json' % uid)


def _write(uid, **data):
    # The request thread (status) and the job thread (_finish) of one process both write this file, so
    # the temp name must be unique per call: a name shared by the process lets one thread's rename take
    # the other's temp file away (FileNotFoundError, and the state update is lost).
    os.makedirs(STATE_DIR, exist_ok=True)
    path = _state_path(uid)
    fd, tmp = tempfile.mkstemp(dir=STATE_DIR, prefix=os.path.basename(path) + '.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def status(uid):
    """{'state': 'idle'|'running'|'done'|'failed', ...}. A running job whose process is gone is failed."""
    try:
        with open(_state_path(uid)) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {'state': 'idle'}
    if data.get('state') == 'running' and not _pid_alive(data.get('pid')):
        # The job's own shell moves the finished file into place, so a render that outlived a recycled
        # worker is still complete: the final file exists and the .part does not.
        final = data.get('final')
        if final and os.path.exists(final) and not os.path.exists(data.get('part') or ''):
            data.update(state='done', finished=time.time())
        else:
            data.update(state='failed', reason='lost')
        _write(uid, **data)
        leftovers = [os.path.join(STATE_DIR, '%s.list' % uid)]
        if data['state'] == 'failed' and data.get('part'):
            leftovers.append(data['part'])
        for leftover in leftovers:
            try:
                os.unlink(leftover)
            except OSError:
                pass
    return data


def _any_running():
    try:
        names = os.listdir(STATE_DIR)
    except OSError:
        return False
    return any(n.endswith('.json') and status(n[:-5]).get('state') == 'running' for n in names)


def out_name(camera, day):
    name = f'Video-{camera.id}-{camera.name}-timelapse-{day}'.replace(' ', '_').replace('/', '_').replace('%', '_')
    return name + '.mp4'


def frames_of_day(camera, day):
    tz = tz_of(camera.unique_id)
    return [p for mtime, _s, p in camera_retention.own_files(camera, 'timelapse')
            if to_tz(mtime, tz).strftime('%Y-%m-%d') == day]


def ffmpeg_cmd(ffmpeg, list_file, out_part, edge):
    cmd = [ffmpeg, '-nostdin', '-hide_banner', '-loglevel', 'error', '-y',
           '-f', 'concat', '-safe', '0', '-i', list_file,
           '-vf', 'scale=w=%d:h=%d:force_original_aspect_ratio=decrease:force_divisible_by=2' % (edge, edge),
           '-r', str(FPS), '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '28', '-pix_fmt', 'yuv420p',
           '-threads', '1', '-movflags', '+faststart', '-an', '-f', 'mp4', out_part]
    nice = shutil.which('nice')
    return [nice, '-n', '10'] + cmd if nice else cmd


def start(camera, day, popen=subprocess.Popen):
    """Start a render of ``day`` (YYYY-MM-DD, camera clock). {'ok': True, ...} or {'ok': False, 'reason': key}.

    Reasons: ffmpeg, heavy (not allowed at this capacity), busy, disk, no_frames, exists.
    The check "nothing else runs" and the start happen under one file lock, so two requests (or two
    workers) cannot both start.
    """
    ffmpeg = ffmpeg_path()
    if not ffmpeg:
        return {'ok': False, 'reason': 'ffmpeg'}
    lim = camera_capacity.limits()
    if not lim['heavy_ok']:
        return {'ok': False, 'reason': 'heavy'}
    folder = camera_retention.camera_dirs(camera)['video']
    final = os.path.join(folder, out_name(camera, day))
    if os.path.exists(final):
        return {'ok': False, 'reason': 'exists'}
    if not camera_retention.capture_allowed(folder):
        return {'ok': False, 'reason': 'disk'}
    frames = frames_of_day(camera, day)[:MAX_FRAMES]       # own_files is oldest first
    if not frames:
        return {'ok': False, 'reason': 'no_frames'}
    os.makedirs(folder, exist_ok=True)
    os.makedirs(STATE_DIR, exist_ok=True)
    fd = os.open(os.path.join(STATE_DIR, '.lock'), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if _any_running():
            return {'ok': False, 'reason': 'busy'}
        list_file = os.path.join(STATE_DIR, '%s.list' % camera.unique_id)
        with open(list_file, 'w') as f:
            for p in frames:
                f.write("file '%s'\nduration %.6f\n" % (p.replace("'", "'\\''"), 1.0 / FPS))
        part = final + '.part'
        cmd = ffmpeg_cmd(ffmpeg, list_file, part, lim['edge'])
        # The shell only moves the finished file into place after ffmpeg succeeds, so the result survives
        # a recycled web worker. Paths travel as arguments/environment, never inside the script text.
        proc = popen(['sh', '-c', '"$@" && mv -f -- "$AOT_RENDER_PART" "$AOT_RENDER_FINAL"', 'sh'] + cmd,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                     env=dict(os.environ, AOT_RENDER_PART=part, AOT_RENDER_FINAL=final))
        info = dict(state='running', pid=proc.pid, day=day, frames=len(frames), started=time.time(),
                    part=part, final=final, name=os.path.basename(final))
        _write(camera.unique_id, **info)
    finally:
        os.close(fd)
    threading.Thread(target=_finish, args=(camera.unique_id, proc, info, final, list_file), daemon=True).start()
    return {'ok': True, 'frames': len(frames), 'name': info['name']}


def _finish(uid, proc, info, final, list_file):
    try:
        err = proc.communicate()[1] or b''
        if proc.returncode == 0 and (os.path.exists(info['part']) or os.path.exists(final)):
            if os.path.exists(info['part']):
                os.replace(info['part'], final)
            _write(uid, **dict(info, state='done', finished=time.time()))
        else:
            logger.warning('[%s] timelapse render failed (%s): %s', uid, proc.returncode,
                           err.decode('utf-8', 'replace')[-300:])
            _write(uid, **dict(info, state='failed', reason='ffmpeg'))
            try:
                os.unlink(info['part'])
            except OSError:
                pass
    except Exception:                                           # noqa: BLE001
        logger.exception('[%s] timelapse render bookkeeping failed', uid)
    finally:
        try:
            os.unlink(list_file)
        except OSError:
            pass
