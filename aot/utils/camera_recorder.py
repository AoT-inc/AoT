# coding=utf-8
"""Continuous recording of a camera's stream into video files (ffmpeg, no re-encoding).

The daemon calls ``reconcile_in_thread`` every few seconds. For each camera it compares what
should run (camera activated, 'Save recording' on, stream source known, ffmpeg present, disk not
nearly full) with what runs, and starts or stops one ffmpeg process per camera.

- ffmpeg copies the video track (``-c copy -an``): almost no CPU, so it works on a Raspberry Pi.
  Audio is dropped: VIGI audio (G.711) does not fit MP4.
- Files are fragmented MP4 cut every ``segment`` seconds:
  ``Video-<id>-<name>-<start>-NNNNN.mp4`` in the camera's video folder. Fragmented MP4 stays
  playable even when ffmpeg is killed mid-file. ``camera_retention`` cleans them like other videos.
- VIGI/ONVIF open through the same auth guard as the live view (``rtsp_access.authorize`` /
  ``resolve_stream_url``), so a wrong password latches once instead of locking the camera.
- A failing recorder restarts with backoff (30 s doubling to 10 min). An auth failure stops
  retries until the settings change.
- The stream URL holds the camera password and goes on ffmpeg's command line (no other way).
  It is never logged; logs use the redacted URL.

State for the settings modal is written to ``PATH_CAMERAS/.recording.json``.
"""
import json
import logging
import os
import shutil
import signal
import subprocess
import threading
import time

from aot.utils.timekit import FARM, to_tz, utc_now

logger = logging.getLogger('aot.camera_recorder')

DEFAULT_SEGMENT_S = 600
SEGMENT_BOUNDS = (60, 3600)
PROFILES = ('sub', 'main')
BACKOFF_MIN_S = 30
BACKOFF_MAX_S = 600
STOP_GRACE_S = 5
STATE_NAME = '.recording.json'
#: Camera libraries whose stream ffmpeg can open.
SUPPORTED_LIBRARIES = ('vigi', 'onvif', 'ip_camera')

_lock = threading.Lock()
_procs = {}            # uid -> {'proc', 'started', 'sig'}
_fails = {}            # uid -> {'count', 'next_try', 'error', 'fatal', 'sig'}
_held = set()          # uids held back by the capacity policy (logged on change only)


class SourceUnavailable(Exception):
    def __init__(self, reason, fatal=False):
        super().__init__(reason)
        self.reason = reason
        self.fatal = fatal


# ── settings ──────────────────────────────────────────────────────────────────

def settings_of(camera):
    """{'on': bool, 'segment': seconds, 'profile': 'sub'|'main'}."""
    raw = (camera.capture_settings or {}).get('record') or {}
    try:
        seg = float(raw.get('segment') or DEFAULT_SEGMENT_S)
    except (TypeError, ValueError):
        seg = DEFAULT_SEGMENT_S
    seg = int(max(SEGMENT_BOUNDS[0], min(SEGMENT_BOUNDS[1], seg)))
    profile = raw.get('profile') if raw.get('profile') in PROFILES else 'sub'
    return {'on': bool(raw.get('on')), 'segment': seg, 'profile': profile}


def ffmpeg_path():
    return shutil.which('ffmpeg')


def supported(camera):
    """None when the camera type can record, else a reason key for the UI."""
    if camera.library not in SUPPORTED_LIBRARIES:
        return 'type'
    if camera.library == 'ip_camera':
        url = (camera.url_stream or '').strip().lower()
        if not url.startswith(('rtsp://', 'rtsps://', 'http://', 'https://')):
            return 'url'
    return None


# ── stream source ─────────────────────────────────────────────────────────────

def _redact(url):
    from aot.camera_drivers.vigi.streams import redact
    return redact(url)


def source_url(camera, profile):
    """(url with credentials, redacted url). Raises SourceUnavailable."""
    if camera.library in ('vigi', 'onvif'):
        from aot.camera_drivers import frames as F
        from aot.camera_drivers import runtime
        from aot.camera_drivers import secrets as S
        from aot.camera_drivers.auth_guard import AuthGuard
        from aot.camera_drivers.db_store import DbAuthStore
        cfg = runtime.load_config(camera.unique_id)
        if cfg is None:
            raise SourceUnavailable('not_configured', fatal=True)
        guard, cred = AuthGuard(DbAuthStore()), cfg['credential']
        if cfg['vendor'] == 'onvif':
            from aot.camera_drivers.onvif import sources as onvif_src
            try:
                url, _codec = onvif_src.resolve_stream_url(
                    camera.unique_id, cred, cfg['host'], cfg['openapi_port'], guard, S.fp_key(), profile)
            except F.SourceError as exc:
                raise SourceUnavailable(str(exc), fatal=getattr(exc, 'fatal', False))
            full = onvif_src.with_credentials(url, cred.username, cred.password)
            return full, _redact(full)
        from aot.camera_drivers.vigi import rtsp_access, streams
        try:
            rtsp_access.authorize(guard, camera.unique_id, cred, cfg['host'], cfg['rtsp_port'],
                                  S.fp_key(), profile)
        except rtsp_access.RtspDenied as exc:
            raise SourceUnavailable('auth:' + exc.reason, fatal=exc.fatal)
        url = streams.rtsp_url(cfg['host'], cfg['rtsp_port'], profile)
        return streams.with_credentials(url, cred.username, cred.password), url
    if camera.library == 'ip_camera':
        url = (camera.url_stream or '').strip()
        if camera.auth_username and '@' not in url.split('://', 1)[-1].split('/', 1)[0]:
            from aot.camera_drivers.vigi.streams import with_credentials
            url = with_credentials(url, camera.auth_username, camera.auth_password or '')
        return url, _redact(url)
    raise SourceUnavailable('type', fatal=True)


# ── ffmpeg ────────────────────────────────────────────────────────────────────

def output_pattern(camera, folder, now=None):
    start = to_tz(now or utc_now(), FARM).strftime('%Y-%m-%d_%H-%M-%S')
    name = f'Video-{camera.id}-{camera.name}-{start}'.replace(' ', '_').replace('/', '_').replace('%', '_')
    return os.path.join(folder, name + '-%05d.mp4')


def ffmpeg_cmd(ffmpeg, url, pattern, segment):
    cmd = [ffmpeg, '-nostdin', '-hide_banner', '-loglevel', 'error']
    if url.lower().startswith('rtsp'):
        cmd += ['-rtsp_transport', 'tcp']
    cmd += ['-i', url, '-map', '0:v:0', '-c', 'copy', '-an',
            '-f', 'segment', '-segment_time', str(int(segment)), '-reset_timestamps', '1',
            '-segment_format', 'mp4',
            '-segment_format_options', 'movflags=+frag_keyframe+empty_moov+default_base_moof',
            pattern]
    return cmd


def _signature(camera, rec):
    """What, if changed, needs a restart."""
    from aot.utils.camera_retention import camera_dirs
    return (rec['profile'], rec['segment'], camera_dirs(camera)['video'], camera.name,
            camera.url_stream, camera.auth_username)


def _start(camera, rec, now):
    from aot.utils.camera_retention import camera_dirs
    ffmpeg = ffmpeg_path()
    folder = camera_dirs(camera)['video']
    os.makedirs(folder, exist_ok=True)
    url, shown = source_url(camera, rec['profile'])
    cmd = ffmpeg_cmd(ffmpeg, url, output_pattern(camera, folder), rec['segment'])
    _kill_stale(camera.unique_id)
    # stderr goes to a small file, not a pipe: a full pipe would block ffmpeg. ffmpeg prints the
    # input URL (with the password) on errors, so the file is owner-only and scrubbed when read.
    log = os.fdopen(os.open(_log_path(camera.unique_id), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'wb')
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=log, start_new_session=True)
    finally:
        log.close()
    try:
        with open(_pid_path(camera.unique_id), 'w') as f:
            f.write(str(proc.pid))
    except OSError:
        pass
    logger.info('[camera_recorder] %s: recording %s into %s', camera.name, shown, folder)
    return {'proc': proc, 'started': now, 'sig': _signature(camera, rec), 'shown': shown}


def _stop(uid, reason=''):
    entry = _procs.pop(uid, None)
    if not entry:
        return
    proc = entry['proc']
    if proc.poll() is None:
        try:
            proc.send_signal(signal.SIGINT)        # ffmpeg closes the current file cleanly
            proc.wait(timeout=STOP_GRACE_S)
        except subprocess.TimeoutExpired:
            proc.kill()
        except OSError:
            pass
    _scrub_log(uid)
    logger.info('[camera_recorder] %s: stopped %s', uid, reason)


def _pid_path(uid):
    from aot.config import PATH_CAMERAS
    return os.path.join(PATH_CAMERAS, f'.ffmpeg-{uid}.pid')


def _kill_stale(uid):
    """A recorder left by a daemon that died (ffmpeg runs in its own session) would record twice."""
    try:
        with open(_pid_path(uid)) as f:
            pid = int(f.read().strip() or 0)
    except (OSError, ValueError):
        return
    if pid <= 0 or any(e['proc'].pid == pid for e in _procs.values()):
        return
    try:
        with open(f'/proc/{pid}/cmdline', 'rb') as f:
            if b'ffmpeg' not in f.read():
                return
    except OSError:
        return                                  # not running (or no /proc): nothing to stop
    try:
        os.kill(pid, signal.SIGINT)
        time.sleep(1)
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def _log_path(uid):
    from aot.config import PATH_CAMERAS
    os.makedirs(PATH_CAMERAS, exist_ok=True)
    return os.path.join(PATH_CAMERAS, f'.ffmpeg-{uid}.log')


def _stderr_tail(uid):
    try:
        with open(_log_path(uid), 'rb') as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 2048))
            data = f.read()
    except OSError:
        data = b''
    text = (data or b'').decode('utf-8', 'replace').strip().splitlines()
    _scrub_log(uid)
    return _scrub(text[-1])[:200] if text else ''


def _scrub(text):
    """Remove user:password@ from every URL in a line of ffmpeg output."""
    import re
    return re.sub(r'([a-zA-Z][a-zA-Z0-9+.-]*://)[^/@\s]*@', r'\1', text)


def _scrub_log(uid):
    """Rewrite the ffmpeg log without credentials (the process has exited)."""
    path = _log_path(uid)
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as f:
            clean = _scrub(f.read())
        with open(path, 'w', encoding='utf-8') as f:
            f.write(clean)
    except OSError:
        pass


# ── reconcile ─────────────────────────────────────────────────────────────────

def desired(camera, disk_ok, have_ffmpeg):
    """(should_run, reason_if_not)."""
    if camera.library == 'remote_aot':
        return False, 'type'     # a child AoT records its own streams
    rec = settings_of(camera)
    if not rec['on']:
        return False, 'off'
    if not camera.is_activated:
        return False, 'inactive'
    why = supported(camera)
    if why:
        return False, why
    if not have_ffmpeg:
        return False, 'no_ffmpeg'
    if not disk_ok:
        return False, 'disk_low'
    return True, None


def _capacity_hold(cameras, have_ffmpeg, disk_ok):
    """Set of uids that want to run but exceed the recorder cap (camera_capacity). Fails open."""
    try:
        from aot.utils import camera_capacity
        wanting = [((getattr(c, 'id', 0) or 0, c.name or ''), c.unique_id)
                   for c in cameras if desired(c, disk_ok, have_ffmpeg)[0]]
        _allowed, held = camera_capacity.select_recorders(
            wanting, {u for u, e in _procs.items() if e['proc'].poll() is None})
        lim = camera_capacity.limits()
    except Exception:                                           # noqa: BLE001 — fail open
        logger.debug('[camera_recorder] capacity check failed', exc_info=True)
        return set()
    if set(held) != _held:
        _held.clear()
        _held.update(held)
        if held:
            logger.warning('[camera_recorder] recorder cap %d (tier %s, stage %s): holding back %s',
                           lim['recorders'], lim['tier'], lim['stage'], ', '.join(sorted(held)))
        else:
            logger.info('[camera_recorder] no cameras held back by the recorder cap')
    return set(held)


def reconcile(cameras, now=None):
    """Start/stop recorders to match settings → state dict {uid: {...}} (also written to disk)."""
    from aot.utils import camera_retention
    now = time.time() if now is None else now
    have_ffmpeg = bool(ffmpeg_path())
    disk_ok = camera_retention.capture_allowed()
    state = {}
    live = set()
    held = _capacity_hold(cameras, have_ffmpeg, disk_ok)
    for cam in cameras:
        uid = cam.unique_id
        live.add(uid)
        rec = settings_of(cam)
        run, why = desired(cam, disk_ok, have_ffmpeg)
        if run and uid in held:
            run, why = False, 'capacity'
        entry = _procs.get(uid)
        if entry and entry['proc'].poll() is not None:          # died
            err = _stderr_tail(uid)
            _procs.pop(uid, None)
            f = _fails.setdefault(uid, {'count': 0})
            f['count'] += 1
            f['error'] = err or 'exited'
            f['sig'] = entry['sig']
            f['next_try'] = now + min(BACKOFF_MAX_S, BACKOFF_MIN_S * 2 ** (f['count'] - 1))
            logger.warning('[camera_recorder] %s: ffmpeg exited (%s), retry in %ds',
                           cam.name, f['error'], int(f['next_try'] - now))
            entry = None
        if entry and (not run or entry['sig'] != _signature(cam, rec)):
            _stop(uid, why or 'settings changed')
            entry = None
        f = _fails.get(uid)
        if f and f.get('sig') not in (None, _signature(cam, rec)):
            _fails.pop(uid, None)                               # settings changed: try again now
            f = None
        if run and not entry:
            if f and (f.get('fatal') or now < f.get('next_try', 0)):
                pass
            else:
                try:
                    _procs[uid] = _start(cam, rec, now)
                    entry = _procs[uid]
                except SourceUnavailable as exc:
                    f = _fails.setdefault(uid, {'count': 0})
                    f['count'] += 1
                    f.update(error=exc.reason, fatal=exc.fatal, sig=_signature(cam, rec),
                             next_try=now + min(BACKOFF_MAX_S, BACKOFF_MIN_S * 2 ** (f['count'] - 1)))
                    logger.warning('[camera_recorder] %s: cannot open stream (%s)', cam.name, exc.reason)
                except OSError as exc:
                    f = _fails.setdefault(uid, {'count': 0})
                    f['count'] += 1
                    f.update(error=type(exc).__name__, next_try=now + BACKOFF_MAX_S)
                    logger.exception('[camera_recorder] %s: ffmpeg failed to start', cam.name)
        if entry and entry['proc'].poll() is None and now - entry['started'] > 120:
            _fails.pop(uid, None)                               # ran 2 min: count as healthy
        f = _fails.get(uid)
        if entry:
            state[uid] = {'state': 'recording', 'since': entry['started']}
        elif run and f:
            state[uid] = {'state': 'error', 'error': f.get('error'), 'fatal': bool(f.get('fatal')),
                          'next_try': None if f.get('fatal') else f.get('next_try')}
        else:
            state[uid] = {'state': 'stopped', 'reason': why}
    for uid in list(_procs):
        if uid not in live:
            _stop(uid, 'camera deleted')
    for uid in list(_fails):
        if uid not in live:
            _fails.pop(uid, None)
    _write_state(state, now, have_ffmpeg)
    return state


def stop_all():
    for uid in list(_procs):
        _stop(uid, 'daemon stopping')


# ── state file ────────────────────────────────────────────────────────────────

def _state_path():
    from aot.config import PATH_CAMERAS
    return os.path.join(PATH_CAMERAS, STATE_NAME)


_last_written = {'data': None}


def _write_state(state, now, have_ffmpeg):
    data = {'cameras': state, 'ffmpeg': have_ffmpeg}
    if data == _last_written['data']:
        return
    try:
        path = _state_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(dict(data, at=now), f)
        os.replace(tmp, path)
        _last_written['data'] = data
    except OSError:
        logger.debug('[camera_recorder] state write failed', exc_info=True)


def read_state():
    try:
        with open(_state_path(), encoding='utf-8') as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


# ── daemon entry ──────────────────────────────────────────────────────────────

_run_lock = threading.Lock()


def reconcile_in_thread():
    """Daemon entry: one reconcile pass in a thread (opening a stream can wait on the network)."""
    if _run_lock.locked():
        return None

    def _target():
        if not _run_lock.acquire(blocking=False):
            return
        try:
            from aot.config import AOT_DB_PATH
            from aot.databases.models import Camera
            from aot.databases.utils import session_scope
            with session_scope(AOT_DB_PATH) as s:
                cams = s.query(Camera).all()
                for c in cams:
                    s.expunge(c)
            with _lock:
                reconcile(cams)
        except Exception:                                       # noqa: BLE001 — the daemon keeps going
            logger.exception('[camera_recorder] reconcile failed')
        finally:
            _run_lock.release()

    t = threading.Thread(target=_target, name='camera_recorder', daemon=True)
    t.start()
    return t
