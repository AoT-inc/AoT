# coding=utf-8
"""Camera sharing gate for device-link (``scope='device'``) API keys.

A parent AoT is linked to this instance with a ``device`` key. That key must see only
the cameras someone switched on for sharing (``camera.share_view`` /
``camera.share_control``). Everything else behaves as before: session users and
``full`` / ``readonly`` keys are not touched by this module.

Cost: the key row is looked up at most once per request (memoised on ``flask.g``), and
only by code that asks. Requests without key credentials (browser sessions) never
query. The request guard in ``app.py`` stores the row it already found for
state-changing methods, so those cost nothing extra.
"""
import logging

from flask import g, has_request_context, request

logger = logging.getLogger(__name__)

_UNSET = object()
_G_ROW = '_aot_api_key_row'


def remember_key_row(row):
    """Called by the request guard with the key row it resolved (or None)."""
    if has_request_context():
        setattr(g, _G_ROW, row)


def api_key_row():
    """The active ``UserAPIKey`` row this request authenticated with, or None.

    Same candidate order as the request guard and ``load_user_from_request``.
    """
    if not has_request_context():
        return None
    cached = getattr(g, _G_ROW, _UNSET)
    if cached is not _UNSET:
        return cached
    row = None
    try:
        from aot.aot_flask.app import _raw_api_keys_from_request
        from aot.databases.models.user_api_key import UserAPIKey
        for raw in _raw_api_keys_from_request(request):
            row = UserAPIKey.find_active(raw)
            if row is not None:
                break
    except Exception:
        # Could not read the key: treat the caller as a device link (the narrow side).
        logger.exception("camera_share: key lookup failed; treating as device link")
        setattr(g, _G_ROW, _FAILED)
        return _FAILED
    setattr(g, _G_ROW, row)
    return row


class _FailedKey(object):
    """Stand-in row for a failed lookup: narrow, never wider."""
    is_device_link = True
    scope = 'device'
    id = None
    unique_id = 'unknown'


_FAILED = _FailedKey()


def key_scope():
    """'device' | 'full' | 'readonly' | ... for key-authenticated requests, else None."""
    row = api_key_row()
    return getattr(row, 'scope', None) if row is not None else None


def is_device_link_request():
    row = api_key_row()
    return bool(row is not None and row.is_device_link)


def share_allows(camera, need='view'):
    """Share flag check on the camera row (control implies view)."""
    if camera is None:
        return False
    view = bool(getattr(camera, 'share_view', False))
    if need == 'control':
        return view and bool(getattr(camera, 'share_control', False))
    return view


def device_link_denies(camera, need='view'):
    """True when this request is a device-link key and the camera is not shared enough.

    False for session users and ``full`` / ``readonly`` keys (unchanged behaviour).
    """
    if not is_device_link_request():
        return False
    return not share_allows(camera, need)


# ---------------------------------------------------------------------------
# What a shared camera looks like to a parent (manifest block + /api/cameras/shared)
# ---------------------------------------------------------------------------
#: Libraries a parent never receives (loop rule: a parent's own proxy rows must not re-export).
UNSHAREABLE_LIBRARIES = ('remote_aot',)
_DRIVER_LIBRARIES = ('vigi', 'onvif')


def shareable(camera):
    return camera is not None and getattr(camera, 'library', None) not in UNSHAREABLE_LIBRARIES


def capabilities(camera):
    """Sorted list drawn from still, timelapse, record, stream, ptz, presets, events."""
    caps = ['still', 'timelapse']
    try:
        from aot.utils import camera_recorder
        if camera_recorder.supported(camera) is None:
            caps.append('record')
    except Exception:
        logger.debug('record capability check failed', exc_info=True)
    try:
        import importlib.util
        if importlib.util.find_spec('aot.aot_flask.camera.camera_%s' % camera.library):
            caps.append('stream')
    except Exception:
        pass
    if camera.library in _DRIVER_LIBRARIES:
        try:
            from aot.camera_drivers import capabilities as C
            from aot.databases.models import CameraDriver
            row = CameraDriver.query.filter_by(camera_id=camera.unique_id).first()
            found = C.Capabilities.from_json(row.capabilities) if row and row.capabilities \
                else C.Capabilities()
            if found.has(C.PTZ_PAN_TILT) or found.has(C.PTZ_ZOOM):
                caps.append('ptz')
            if found.has(C.PTZ_PRESET):
                caps.append('presets')
            if found.has(C.EVENTS_PUSH) or (row is not None and row.events_enabled):
                caps.append('events')
        except Exception:
            logger.debug('driver capability read failed', exc_info=True)
    order = ('still', 'timelapse', 'record', 'stream', 'ptz', 'presets', 'events')
    return [c for c in order if c in caps]


def viewers_left(camera_id, lim=None):
    """How many more MJPEG viewers fit on this camera right now, over all workers (never negative)."""
    try:
        from aot.utils import camera_viewers
        return camera_viewers.left(camera_id, lim)
    except Exception:
        return 0


def limits_for(camera_id):
    from aot.utils import camera_capacity
    lim = camera_capacity.limits()
    fps = lim['fps'] if lim['reencode'] else camera_capacity.SNAPSHOT_FPS
    return {'tier': lim['tier'], 'stream_fps_cap': fps,
            'viewers_left': viewers_left(camera_id, lim)}


def item_for(camera, can_operate):
    """One camera as the parent sees it. No paths, URLs, credentials or custom options."""
    return {
        'id': camera.unique_id,
        'name': camera.name or '',
        'type': camera.camera_type or '',
        'view': True,
        'control': bool(getattr(camera, 'share_control', False)
                        and can_operate(camera.unique_id)),
        'caps': capabilities(camera),
        'limits': limits_for(camera.unique_id),
    }


def shared_items(can_operate):
    from aot.databases.models import Camera
    rows = Camera.query.filter(Camera.share_view.is_(True)).order_by(Camera.id).all()
    # Scope has no "see but not touch" step: a camera the caller cannot operate is not listed.
    return [item_for(c, can_operate) for c in rows
            if shareable(c) and can_operate(c.unique_id)]


# ---------------------------------------------------------------------------
# Rate limits (in memory, per API-key row; a leaked key cannot fan out unbounded)
# ---------------------------------------------------------------------------
import threading
import time

_rate_lock = threading.Lock()
_rate_last = {}
_media_slots = {}
SNAPSHOT_MIN_INTERVAL_S = 0.5     # 2 requests per second per key per camera
_MAX_ENTRIES = 512                # every in-memory dict here is bounded


def _key_id():
    """Bucket owner: the API-key row id, or the logged-in user for session requests."""
    row = api_key_row()
    ident = getattr(row, 'id', None) if row is not None else None
    if ident is not None:
        return ('key', ident)
    try:
        from flask_login import current_user
        uid = getattr(current_user, 'id', None)
    except Exception:
        uid = None
    return ('user', uid) if uid is not None else ('anonymous', None)


def mask_userinfo(url):
    """`scheme://user:pass@host/...` -> `scheme://host/...`. Other text is returned unchanged."""
    if not url or '://' not in str(url):
        return url
    scheme, rest = str(url).split('://', 1)
    head, sep, tail = rest.partition('/')
    if '@' in head:
        head = head.rsplit('@', 1)[1]
    return '%s://%s%s%s' % (scheme, head, sep, tail)


def snapshot_interval():
    """Seconds between snapshots for one key and camera: 0.5 s, slower under pressure."""
    try:
        from aot.utils import camera_capacity
        return max(SNAPSHOT_MIN_INTERVAL_S, 1.0 / max(1, camera_capacity.limits()['fps']))
    except Exception:
        return SNAPSHOT_MIN_INTERVAL_S


def rate_allows(camera_id, interval):
    """Leaky bucket of size one. Returns 0 when allowed, else the seconds to wait."""
    key = (_key_id(), camera_id)
    now = time.monotonic()
    with _rate_lock:
        last = _rate_last.get(key)
        if last is not None and now - last < interval:
            return interval - (now - last)
        _rate_last[key] = now
        if len(_rate_last) > _MAX_ENTRIES:              # forget old entries, then the oldest
            for k in [k for k, v in _rate_last.items() if now - v > 60]:
                _rate_last.pop(k, None)
            while len(_rate_last) > _MAX_ENTRIES:
                _rate_last.pop(min(_rate_last, key=_rate_last.get), None)
    return 0


READ_MIN_INTERVAL_S = 0.25      # status / media list / events: 4 requests per second


def read_rate_wait(camera_id, what):
    """Seconds to wait before the next `what` read (0 = go). Separate bucket per endpoint."""
    return rate_allows('%s:%s' % (what, camera_id), READ_MIN_INTERVAL_S)


def media_slot_acquire():
    """One media download at a time per key. True when taken; call `media_slot_release` after."""
    with _rate_lock:
        if len(_media_slots) > _MAX_ENTRIES:            # drop idle semaphores
            for k in [k for k, s in _media_slots.items() if s._value == 1]:
                _media_slots.pop(k, None)
        sem = _media_slots.setdefault(_key_id(), threading.BoundedSemaphore(1))
        return sem, sem.acquire(blocking=False)


_scan_cache = {}
SCAN_TTL_S = 3.0


def cached_files(camera, kinds):
    """`camera_media.list_files` for a few seconds: polling /media, /status and /snapshot must
    not rescan the folder every call. Keyed by camera + kinds; bounded."""
    from aot.tools.data_tools import camera_media
    key = (camera.unique_id, tuple(kinds))
    now = time.monotonic()
    with _rate_lock:
        hit = _scan_cache.get(key)
        if hit and now - hit[0] < SCAN_TTL_S:
            return hit[1]
    files = camera_media.list_files(camera, kinds)
    with _rate_lock:
        _scan_cache[key] = (now, files)
        if len(_scan_cache) > _MAX_ENTRIES:
            for k in sorted(_scan_cache, key=lambda k: _scan_cache[k][0])[:len(_scan_cache) - _MAX_ENTRIES // 2]:
                _scan_cache.pop(k, None)
    return files


def _reset_for_tests():
    with _rate_lock:
        _rate_last.clear()
        _media_slots.clear()
        _scan_cache.clear()


# ---------------------------------------------------------------------------
# Snapshot, media and events (read-only; nothing here starts a capture)
# ---------------------------------------------------------------------------

def snapshot_source(camera):
    """Newest picture without capturing: (path, kind, mtime_ns, size) or None.

    Candidates: the driver's LatestFrameFile (written at most once a second while a hub runs)
    and the newest still / timelapse frame. The newer file wins.
    """
    import os
    cands = []
    try:
        from aot.camera_drivers.frames import LatestFrameFile
        p = LatestFrameFile.path_for(camera.unique_id)
        if os.path.isfile(p):
            st = os.stat(p)
            cands.append((st.st_mtime_ns, st.st_size, p, 'live'))
    except Exception:
        pass
    try:
        from aot.tools.data_tools import camera_media
        files = cached_files(camera, ('still', 'timelapse'))
        if files:
            ts, kind, path, size = files[-1]
            st = os.stat(path)
            cands.append((st.st_mtime_ns, st.st_size, path, kind))
    except Exception:
        logger.debug('snapshot scan failed', exc_info=True)
    if not cands:
        return None
    mtime_ns, size, path, kind = max(cands, key=lambda c: c[0])
    return path, kind, mtime_ns, size


def cap_parts(parts, fps, clock=time.monotonic):
    """Pass MJPEG parts through, dropping those that arrive sooner than 1/fps after the last one
    sent (no re-encode). The part that follows a gap is the freshest one, never an old one.
    A generator that is closed closes `parts` too, so the viewer slot is freed."""
    gap = 1.0 / max(0.1, float(fps))
    due = None                                   # time the next part may go out
    try:
        for part in parts:
            now = clock()
            # A quarter gap of slack keeps the average at the cap even when the source rate is
            # not a multiple of it (25 fps source, 15 cap: 15, not 12.5).
            if due is not None and now < due - gap * 0.25:
                continue
            due = max((due if due is not None else now) + gap, now - gap)
            yield part
    finally:
        close = getattr(parts, 'close', None)
        if close:
            close()


def etag_of(mtime_ns, size):
    return '"%d-%d"' % (mtime_ns, size)


def etag_matches(header, etag):
    """True when an If-None-Match header names `etag` (weak validators and lists accepted)."""
    if not header:
        return False
    if header.strip() == '*':
        return True
    return any(part.strip().lstrip('W/') == etag for part in header.split(','))


def parse_media_window(from_text, to_text):
    """(start, end) UTC instants from the `from` / `to` query values; either may be None.

    Reuses `camera_media.parse_window`; wall-clock text without an offset is read on the farm
    clock (DST exact). Raises ValueError when a value is not understood.
    """
    from aot.tools.data_tools import camera_media
    from aot.utils.timekit import utc_now
    from datetime import datetime, timezone
    if not from_text and not to_text:
        return None, None
    start = datetime.fromtimestamp(0, tz=timezone.utc)
    if from_text:
        start, _ = camera_media.parse_window('%s/%s' % (from_text, from_text))
    if to_text:
        _, end = camera_media.parse_window('%s/%s' % (to_text, to_text))
    else:
        end = utc_now()
    return start, end


def media_listing(camera, kinds, start, end, limit):
    """Newest-first [{ref, ts, kind, bytes}]; refs are `camera:<uid>/<name>` (no paths)."""
    from aot.tools.data_tools import camera_media
    from aot.utils.timekit import iso_utc
    from datetime import datetime, timezone
    out = []
    for mtime, kind, path, size in reversed(cached_files(camera, kinds)):
        when = datetime.fromtimestamp(mtime, tz=timezone.utc)
        if start is not None and when < start:
            continue
        if end is not None and when > end:
            continue
        out.append({'ref': camera_media.frame_ref(camera, path), 'ts': iso_utc(when),
                    'kind': kind, 'bytes': int(size)})
        if len(out) >= limit:
            break
    return out


def events_after(camera, after, limit):
    """CameraEvent rows with id > after (oldest first) and the next cursor."""
    from aot.databases.models import CameraEvent
    from aot.utils.timekit import iso_utc
    rows = (CameraEvent.query.filter(CameraEvent.camera_id == camera.unique_id,
                                     CameraEvent.id > after)
            .order_by(CameraEvent.id).limit(limit).all())
    items = [{'id': r.id, 'kind': r.kind, 'enhanced': r.enhanced or '',
              'camera_time': iso_utc(r.camera_time_utc) if r.camera_time_utc else None,
              'received_at': iso_utc(r.received_at_utc)} for r in rows]
    return items, (items[-1]['id'] if items else after)
