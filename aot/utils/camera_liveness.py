# coding=utf-8
"""One online / offline answer for every kind of camera.

Only some cameras report their own state (driver cameras: auth latch; cameras of a child AoT: link
status). For the rest the answer comes from how old the newest frame the system holds is:

- signals: the last scheduled photo (``Camera.still_last_ts``) and, for driver cameras, the newest live frame
  written to the shared frame file while someone watches.
- ``online``   the newest signal is fresh.
- ``offline``  a photo schedule exists and the newest signal is older than three intervals (min 2 min),
               or the driver reports a failed / locked login.
- ``unknown``  no schedule and nothing fresh: a camera nobody watches simply has no recent frame, which is
               not the same as being down. Never reported as offline.
- ``inactive`` the camera is switched off.
"""
import os

from aot.utils.timekit import utc_now

MIN_FRESH_S = 120.0
FRAMES_PER_WINDOW = 3


def _still_interval(camera):
    try:
        return float(((camera.capture_settings or {}).get('still') or {}).get('interval') or 0)
    except (TypeError, ValueError):
        return 0.0


def _frame_file_ts(camera):
    if camera.library not in ('vigi', 'onvif'):
        return None
    try:
        from aot.camera_drivers.frames import LatestFrameFile
        return os.stat(LatestFrameFile.path_for(camera.unique_id)).st_mtime
    except Exception:                                           # noqa: BLE001 — no frame file yet
        return None


def evaluate(camera, now=None, auth_state=None, frame_ts=None):
    """{'state', 'age' (seconds or None), 'source'}. ``now`` is epoch seconds."""
    now = utc_now().timestamp() if now is None else now
    if not camera.is_activated:
        return {'state': 'inactive', 'age': None, 'source': None}
    if auth_state in ('failed', 'locked'):
        return {'state': 'offline', 'age': None, 'source': 'auth'}
    signals = []
    if camera.still_last_ts:
        signals.append((float(camera.still_last_ts), 'still'))
    if frame_ts is None:
        frame_ts = _frame_file_ts(camera)
    if frame_ts:
        signals.append((float(frame_ts), 'frame'))
    interval = _still_interval(camera)
    limit = max(MIN_FRESH_S, FRAMES_PER_WINDOW * interval)
    if not signals:
        return {'state': 'offline' if interval >= 1 else 'unknown', 'age': None, 'source': None}
    ts, source = max(signals)
    age = max(0.0, now - ts)
    if age <= limit:
        state = 'online'
    else:
        state = 'offline' if interval >= 1 else 'unknown'
    return {'state': state, 'age': int(age), 'source': source}
