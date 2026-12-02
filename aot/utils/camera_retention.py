# coding=utf-8
"""Camera file cleanup and disk guard (design .local/plans/2026-11-28_camera_storage_design.md, option B).

## Rules

- Per camera, per kind (still / timelapse / video): keep N days (``None`` = keep all).
- Per camera: optional size cap over all three kinds. Over the cap the oldest files go first,
  timelapse frames before stills before videos.
- Never deleted: the newest file of each kind, and ``still_last_file`` / ``timelapse_last_file``
  (the web, widget, API and AI read those).
- Only files this camera wrote: a regular file (not a symlink) directly inside the camera's folder
  whose name starts with the camera's own prefix (``Still-<id>-``, ``Timelapse-<id>-``,
  ``Video-<name>-``). A custom folder such as ``/home/aot`` never loses an unrelated file.
  Videos carry no camera id, so they are skipped when another camera uses the same video folder.
- Age is the file mtime (a UTC instant), so time zones and DST do not matter.
- Disk guard: below ``GUARD_FREE_BYTES`` or ``GUARD_FREE_RATIO`` free, ``camera_record`` takes no new
  pictures. The guard never deletes anything by itself.

Settings live in ``Camera.capture_settings['retention']``. A camera without that key (cameras made
before this feature) keeps everything — upgrade deletes nothing. New cameras get ``DEFAULTS``.

The hourly run writes a summary to ``PATH_CAMERAS/.storage.json`` (not the DB: the daemon writing
``capture_settings`` could overwrite a setting the user is saving at the same moment).
"""
import json
import logging
import os
import shutil
import threading
import time

from aot.utils.timekit import utc_now

logger = logging.getLogger('aot.camera_retention')

KINDS = ('still', 'timelapse', 'video')
#: Cap order: what goes first when a camera is over its size cap.
CAP_ORDER = ('timelapse', 'still', 'video')
DAY_S = 86400
#: Defaults for new cameras (days; MB).
DEFAULTS = {'still_days': 90, 'timelapse_days': 30, 'video_days': 7, 'max_mb': 5 * 1024}
MAX_MB_BOUNDS = (10, 10 * 1024 * 1024)
#: Deletes per camera per run; the rest waits for the next hour (keeps SD card I/O smooth).
MAX_DELETES_PER_RUN = 2000
GUARD_FREE_BYTES = 1 << 30
GUARD_FREE_RATIO = 0.05
GUARD_CACHE_S = 60
MAX_DEFER_S = 12 * 3600
SUMMARY_NAME = '.storage.json'

_run_lock = threading.Lock()
_guard_cache = {'at': 0.0, 'ok': True, 'free': None, 'total': None}


# ── settings ──────────────────────────────────────────────────────────────────

def _days(value):
    """Keep period in days (float: 6 hours = 0.25), or None = keep all."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v != v or v <= 0:                                        # NaN or not positive
        return None
    return min(v, 100 * 365.0)


def retention_of(camera):
    """{still_days, timelapse_days, video_days, max_mb}; None = keep all / no cap."""
    raw = (camera.capture_settings or {}).get('retention') or {}
    out = {f'{k}_days': _days(raw.get(f'{k}_days')) for k in KINDS}
    out['max_mb'] = parse_max_mb(raw.get('max_mb'))
    return out


def parse_max_mb(value):
    """MB as int within bounds, or None (no cap)."""
    try:
        v = int(float(value))
    except (TypeError, ValueError):
        return None
    if v <= 0:
        return None
    return max(MAX_MB_BOUNDS[0], min(MAX_MB_BOUNDS[1], v))


#: Units the settings form offers next to a number (seconds per unit).
UNITS = {'s': 1, 'min': 60, 'h': 3600, 'd': DAY_S}


def duration_s(value, unit):
    """Seconds from a number and a unit key, or None when empty/invalid/not positive."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v != v or v <= 0 or unit not in UNITS:
        return None
    return v * UNITS[unit]


def split_duration(seconds, units=('d', 'h', 'min', 's')):
    """(value, unit) that shows seconds as a whole number of the largest fitting unit; ('', units[0]) if None."""
    if not seconds:
        return '', units[0]
    for u in units:
        n = seconds / UNITS[u]
        if n >= 1 and abs(n - round(n)) < 1e-9:
            return int(round(n)), u
    u = units[-1]
    return round(seconds / UNITS[u], 3), u


def parse_form(req_form):
    """Retention dict from the settings form, or None when the form has no storage fields.

    Each kind has ``<kind>_keep_value`` + ``<kind>_keep_unit`` (empty value = keep all).
    """
    if 'timelapse_keep_value' not in req_form:
        return None
    out = {}
    for k in KINDS:
        sec = duration_s(req_form.get(f'{k}_keep_value'), req_form.get(f'{k}_keep_unit') or 'd')
        out[f'{k}_days'] = _days(sec / DAY_S) if sec else None
    gb = (req_form.get('retention_max_gb') or '').strip()
    try:
        out['max_mb'] = parse_max_mb(float(gb) * 1024) if gb else None
    except ValueError:
        out['max_mb'] = None
    return out


# ── folders and files ─────────────────────────────────────────────────────────

def camera_dirs(camera):
    """{kind: folder} — custom path or ``PATH_CAMERAS/<uid>/<kind>`` (same rule as camera_record)."""
    from aot.config import PATH_CAMERAS
    custom = {'still': camera.path_still, 'timelapse': camera.path_timelapse, 'video': camera.path_video}
    return {k: (custom[k] or os.path.join(PATH_CAMERAS, camera.unique_id, k)) for k in KINDS}


def _prefix(camera, kind):
    if kind == 'still':
        return f'Still-{camera.id}-'
    if kind == 'timelapse':
        return f'Timelapse-{camera.id}-'
    # Recordings carry the camera id (camera_recorder); older videos only the name.
    from aot.devices.camera import safe_name
    name = str(camera.name or '')
    # safe_name is what new files use; the plain space->_ form matches files from before it existed.
    return (f'Video-{camera.id}-', f'Video-{safe_name(name)}-', f"Video-{name}-".replace(' ', '_'))


def own_files(camera, kind, folder=None):
    """[(mtime, size, path)] oldest first — only this camera's regular files directly in the folder."""
    folder = folder or camera_dirs(camera)[kind]
    prefix = _prefix(camera, kind)
    if isinstance(prefix, str):
        prefix = (prefix,)
    out = []
    try:
        with os.scandir(folder) as entries:
            for e in entries:
                if not e.name.startswith(prefix):
                    continue
                try:
                    if e.is_symlink() or not e.is_file(follow_symlinks=False):
                        continue
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                out.append((st.st_mtime, st.st_size, e.path))
    except OSError:
        return []
    out.sort(key=lambda f: (f[0], f[2]))
    return out


def shared_video_dirs(cameras):
    """Real paths of video folders that more than one camera uses."""
    seen, shared = {}, set()
    for cam in cameras:
        real = os.path.realpath(camera_dirs(cam)['video'])
        if real in seen:
            shared.add(real)
        seen[real] = cam.unique_id
    return shared


# ── plan (pure) ───────────────────────────────────────────────────────────────

def plan(files, rules, now_ts, protected_names=()):
    """Paths to delete.

    files: {kind: [(mtime, size, path)] oldest first}. rules: ``retention_of`` dict.
    The newest file of each kind and any file named in protected_names are never returned.
    """
    protected = set(protected_names or ())
    keep = set()
    for kind in KINDS:
        lst = files.get(kind) or []
        if lst:
            keep.add(lst[-1][2])
        keep |= {p for _, _, p in lst if os.path.basename(p) in protected}

    doomed = []
    gone = set()
    for kind in KINDS:
        days = rules.get(f'{kind}_days')
        if not days:
            continue
        cutoff = now_ts - days * DAY_S
        for mtime, _size, path in files.get(kind) or []:
            if mtime >= cutoff:
                break
            if path not in keep:
                doomed.append(path)
                gone.add(path)

    cap = rules.get('max_mb')
    if cap:
        cap_bytes = cap * 1024 * 1024
        total = sum(s for k in KINDS for _, s, p in (files.get(k) or []) if p not in gone)
        for kind in CAP_ORDER:
            if total <= cap_bytes:
                break
            for _mtime, size, path in files.get(kind) or []:
                if total <= cap_bytes:
                    break
                if path in keep or path in gone:
                    continue
                doomed.append(path)
                gone.add(path)
                total -= size
    return doomed[:MAX_DELETES_PER_RUN]


def summarize(files, deleted=()):
    """{kind: {count, bytes, oldest, newest}, total_bytes} after deletion."""
    gone = set(deleted)
    out = {'total_bytes': 0}
    for kind in KINDS:
        lst = [f for f in (files.get(kind) or []) if f[2] not in gone]
        b = sum(f[1] for f in lst)
        out[kind] = {'count': len(lst), 'bytes': b,
                     'oldest': lst[0][0] if lst else None, 'newest': lst[-1][0] if lst else None,
                     'last_bytes': lst[-1][1] if lst else None}
        out['total_bytes'] += b
    return out


# ── disk guard ────────────────────────────────────────────────────────────────

def disk_usage(path=None):
    """(free, total) bytes for the camera folder's disk, or (None, None)."""
    try:
        if path is None:
            from aot.config import PATH_CAMERAS
            path = PATH_CAMERAS
            while path and not os.path.exists(path):
                path = os.path.dirname(path)
        u = shutil.disk_usage(path)
        return u.free, u.total
    except Exception:                                           # noqa: BLE001
        return None, None


def disk_low(free, total):
    if free is None or not total:
        return False
    return free < GUARD_FREE_BYTES or free / total < GUARD_FREE_RATIO


def capture_allowed(path=None, now=None):
    """False when the disk is nearly full. Cached for ``GUARD_CACHE_S`` (one stat per minute)."""
    now = time.monotonic() if now is None else now
    if now - _guard_cache['at'] >= GUARD_CACHE_S or path is not None:
        free, total = disk_usage(path)
        _guard_cache.update(at=now, ok=not disk_low(free, total), free=free, total=total)
    return _guard_cache['ok']


# ── delete ────────────────────────────────────────────────────────────────────

def _remove(paths):
    n = 0
    for p in paths:
        try:
            os.remove(p)
            n += 1
        except FileNotFoundError:
            continue
        except OSError:
            logger.warning('[camera_retention] could not delete %s', p, exc_info=True)
    return n


def keep_only_latest(camera, kind, newest_name):
    """'Save' off: remove this camera's other files of the kind, keeping newest_name. Returns count."""
    files = own_files(camera, kind)
    return _remove([p for _, _, p in files if os.path.basename(p) != newest_name])


def collect(camera, shared_video=()):
    dirs = camera_dirs(camera)
    files = {}
    for kind in KINDS:
        if kind == 'video' and os.path.realpath(dirs['video']) in shared_video:
            files[kind] = []
            continue
        files[kind] = own_files(camera, kind, dirs[kind])
    return files


def clean_camera(camera, now_ts, shared_video=()):
    """Apply this camera's rules → summary dict (with 'deleted')."""
    files = collect(camera, shared_video)
    doomed = plan(files, retention_of(camera), now_ts,
                  (camera.still_last_file, camera.timelapse_last_file))
    deleted = _remove(doomed)
    s = summarize(files, doomed)
    s['deleted'] = deleted
    return s


def delete_camera_files(camera, cameras=()):
    """Remove this camera's own files (used when the camera is deleted with 'delete files').

    Then removes the default folders if they became empty. Returns the number of files removed.
    """
    from aot.config import PATH_CAMERAS
    shared = shared_video_dirs(list(cameras) + [camera]) if cameras else set()
    files = collect(camera, shared)
    n = _remove([p for k in KINDS for _, _, p in files[k]])
    base = os.path.join(PATH_CAMERAS, camera.unique_id)
    for kind in KINDS:
        _rmdir_quiet(os.path.join(base, kind))
    _rmdir_quiet(base)
    return n


def _rmdir_quiet(path):
    try:
        os.rmdir(path)              # only when empty
    except OSError:
        pass


# ── orphans (folders of deleted cameras) ──────────────────────────────────────

_OWN_PREFIXES = ('Still-', 'Timelapse-', 'Video-')


def _live_ids():
    from aot.databases.models import Camera, CustomController, Function
    ids = set()
    for model in (Camera, CustomController, Function):
        try:
            ids |= {r.unique_id for r in model.query.with_entities(model.unique_id).all()}
        except Exception:                                       # noqa: BLE001
            logger.debug('[camera_retention] id lookup failed for %s', model, exc_info=True)
            return None                                         # unsure → report no orphans
    return ids


def _orphan_files(folder):
    out = []
    for kind in KINDS:
        d = os.path.join(folder, kind)
        try:
            with os.scandir(d) as entries:
                for e in entries:
                    if not e.name.startswith(_OWN_PREFIXES):
                        continue
                    try:
                        if e.is_symlink() or not e.is_file(follow_symlinks=False):
                            continue
                        out.append((e.path, e.stat(follow_symlinks=False).st_size))
                    except OSError:
                        continue
        except OSError:
            continue
    return out


def find_orphans(live_ids=None):
    """[{id, files, bytes}] — folders in PATH_CAMERAS that no camera or Function owns."""
    from aot.config import PATH_CAMERAS
    live_ids = _live_ids() if live_ids is None else live_ids
    if live_ids is None:
        return []
    out = []
    try:
        with os.scandir(PATH_CAMERAS) as entries:
            names = [e.name for e in entries if e.is_dir(follow_symlinks=False)]
    except OSError:
        return []
    for name in sorted(names):
        if name in live_ids or name.startswith('.'):
            continue
        files = _orphan_files(os.path.join(PATH_CAMERAS, name))
        out.append({'id': name, 'files': len(files), 'bytes': sum(s for _, s in files)})
    return out


def delete_orphans(live_ids=None):
    """Remove our own files in orphan folders, then the folders if empty. Returns files removed."""
    from aot.config import PATH_CAMERAS
    live_ids = _live_ids() if live_ids is None else live_ids
    if live_ids is None:
        return 0
    n = 0
    for o in find_orphans(live_ids):
        folder = os.path.join(PATH_CAMERAS, o['id'])
        n += _remove([p for p, _ in _orphan_files(folder)])
        for kind in KINDS:
            _rmdir_quiet(os.path.join(folder, kind))
        _rmdir_quiet(folder)
    data = read_summary()
    if data:                        # the page reads orphans from the summary: refresh it now
        data['orphans'] = find_orphans(live_ids)
        try:
            _write_summary(data)
        except OSError:
            logger.debug('[camera_retention] summary write failed', exc_info=True)
    return n


# ── summary file ──────────────────────────────────────────────────────────────

def summary_path():
    from aot.config import PATH_CAMERAS
    return os.path.join(PATH_CAMERAS, SUMMARY_NAME)


def read_summary():
    try:
        with open(summary_path(), encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_summary(data):
    path = summary_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f'{path}.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f)
    os.replace(tmp, path)


def refresh_camera(camera):
    """Re-measure one camera without deleting (after a save or delete in the web app)."""
    cameras = type(camera).query.all()
    files = collect(camera, shared_video_dirs(cameras))
    data = read_summary()
    cams = data.setdefault('cameras', {})
    prev = cams.get(camera.unique_id) or {}
    s = summarize(files)
    s['at'] = utc_now().timestamp()
    s['deleted'] = 0
    s['last_run'] = prev.get('last_run')
    s['last_deleted'] = prev.get('last_deleted', 0)
    cams[camera.unique_id] = s
    try:
        _write_summary(data)
    except OSError:
        logger.debug('[camera_retention] summary write failed', exc_info=True)
    return s


# ── hourly run ────────────────────────────────────────────────────────────────

def run_once(force=False):
    """One cleanup pass over all cameras → summary dict (None when skipped). Needs an app context."""
    from aot.databases.models import Camera
    if not _run_lock.acquire(blocking=False):
        return None
    try:
        from aot.utils import resource_pressure
        if force:
            resource_pressure.clear_deferral('camera_retention')
        elif resource_pressure.should_defer('camera_retention', MAX_DEFER_S):
            return None
        now_ts = utc_now().timestamp()
        cameras = Camera.query.all()
        shared = shared_video_dirs(cameras)
        result = {'at': now_ts, 'cameras': {}}
        for cam in cameras:
            try:
                s = clean_camera(cam, now_ts, shared)
            except Exception:                                   # noqa: BLE001 — next camera
                logger.exception('[camera_retention] camera %s failed', cam.unique_id)
                continue
            s['at'] = now_ts
            s['last_run'] = now_ts
            s['last_deleted'] = s['deleted']
            result['cameras'][cam.unique_id] = s
            if s['deleted']:
                logger.info('[camera_retention] %s: deleted %d files', cam.name, s['deleted'])
        free, total = disk_usage()
        result['disk'] = {'free': free, 'total': total, 'low': disk_low(free, total)}
        result['orphans'] = find_orphans()
        try:
            _write_summary(result)
        except OSError:
            logger.warning('[camera_retention] summary write failed', exc_info=True)
        if result['disk']['low']:
            logger.warning('[camera_retention] disk nearly full (%s bytes free): new pictures stopped', free)
        return result
    finally:
        _run_lock.release()


def run_in_thread(app):
    """Daemon entry: runs ``run_once`` in a low-priority thread."""
    if _run_lock.locked():
        return None

    def _target():
        try:
            from aot.utils.fc_cal.job import lower_priority
            lower_priority()
            with app.app_context():
                run_once()
        except Exception:                                       # noqa: BLE001 — the daemon keeps going
            logger.exception('[camera_retention] run failed')

    t = threading.Thread(target=_target, name='camera_retention', daemon=True)
    t.start()
    return t
