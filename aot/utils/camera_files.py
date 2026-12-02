# coding=utf-8
"""List a camera's saved files by day for the recordings viewer (settings modal 'Records' tab, widget).

- Which files: ``camera_retention.own_files`` — only this camera's regular files directly in its
  folder (same rule cleanup uses), so a shared or custom folder never lists another camera's files.
- Days are split on the camera's own clock (``timekit.tz_of(camera)``), not the server's.
- Video segment times: a recording run is ``Video-<id>-<name>-<start>-NNNNN.mp4``. Segment 0 starts at
  ``<start>`` (farm clock, see ``camera_recorder.output_pattern``); segment k starts when segment k-1
  was last written (its mtime). Each segment ends at its own mtime. Photos and frames use the mtime.
- The newest video is marked ``recording`` while the recorder says it is recording and the file
  changed in the last two segment lengths — it is still growing and may not seek to the end yet.
"""
import os
import re
from datetime import datetime

from aot.utils.camera_retention import KINDS, own_files
from aot.utils.timekit import FARM, to_tz, tz_of, utc_now, wall_to_utc

#: Rows per day in one answer. A 1-second timelapse makes 86,400 frames a day.
MAX_ROWS = 1000
_RUN_RE = re.compile(r'^(?P<base>.+)-(?P<start>\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})-(?P<n>\d{5})\.mp4$')


def _run_start(name, farm_tz):
    """(run key, start epoch, index) from a recorder file name, or None."""
    m = _RUN_RE.match(name)
    if not m:
        return None
    try:
        wall = datetime.strptime(m.group('start'), '%Y-%m-%d_%H-%M-%S')
        start = wall_to_utc(wall, farm_tz).timestamp()
    except (ValueError, TypeError):
        return None
    return m.group('base') + '-' + m.group('start'), start, int(m.group('n'))


def _rows(kind, files, farm_tz):
    """[(start, end, size, name)] oldest first."""
    rows = []
    prev_end = {}
    for mtime, size, path in files:
        name = os.path.basename(path)
        start = mtime
        if kind == 'video':
            run = _run_start(name, farm_tz)
            if run:
                key, run_start, idx = run
                start = run_start if idx == 0 or key not in prev_end else prev_end[key]
                prev_end[key] = mtime
                start = min(start, mtime)
        rows.append((start, mtime, size, name))
    return rows


def list_files(camera, kind, day=None, now=None, recording=False, segment_s=None):
    """{'tz', 'days': [{day, count, bytes}] newest first, 'day', 'files': [...] newest first, 'truncated'}.

    ``day`` 'YYYY-MM-DD' on the camera clock; missing or unknown → the newest day with files.
    """
    if kind not in KINDS:
        raise ValueError(kind)
    tz = tz_of(camera.unique_id)
    rows = _rows(kind, own_files(camera, kind), tz_of(FARM))

    by_day = {}
    for row in rows:
        d = to_tz(row[0], tz).strftime('%Y-%m-%d')
        by_day.setdefault(d, []).append(row)
    days = [{'day': d, 'count': len(v), 'bytes': sum(r[2] for r in v)}
            for d, v in sorted(by_day.items(), reverse=True)]
    if day not in by_day:
        day = days[0]['day'] if days else None

    now_ts = (now or utc_now()).timestamp()
    newest_name = rows[-1][3] if rows else None
    live_window = 2 * float(segment_s or 60)
    picked = sorted(by_day.get(day, []), key=lambda r: (r[0], r[3]), reverse=True)
    files = []
    for start, end, size, name in picked[:MAX_ROWS]:
        files.append({
            'name': name,
            'start': to_tz(start, tz).isoformat(),
            'end': to_tz(end, tz).isoformat(),
            'start_text': to_tz(start, tz).strftime('%H:%M:%S'),
            'end_text': to_tz(end, tz).strftime('%H:%M:%S'),
            'seconds': max(0, int(round(end - start))) if kind == 'video' else None,
            'size': size,
            'recording': bool(kind == 'video' and recording and name == newest_name
                              and now_ts - end < live_window),
        })
    return {'kind': kind, 'tz': str(tz), 'days': days, 'day': day,
            'files': files, 'truncated': len(picked) > MAX_ROWS}
