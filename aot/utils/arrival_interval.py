# coding=utf-8
"""How often a series **actually** receives values — measured, not configured.

## Why this exists

Every freshness decision used to start from `Input.period`. That number is
only right for inputs that poll on it. For listener inputs (MQTT Subscribe,
ChirpStack, Matter) values arrive whenever the device sends them, and the
period field is either hidden (a default of 15 or 60 s the user never saw) or
unused. Modules with their own period option (KMA, Ecowitt, SenseCAP) leave
`Input.period` at 15 s. Every reader then guessed "late" from a wrong number:
the map widget greyed out healthy values, and the lookback window was too
short, so values vanished and showed "—" after a reload.

The arrival times are already in InfluxDB. This module reads the newest few
points of each series and takes the median gap — the system knows the cadence
instead of guessing it.

## Rules

- Median, not mean or max: one retransmission burst or one outage should not
  redefine the cadence.
- At least `MIN_GAPS` gaps, else "unknown" (None). Unknown falls back to the
  configured period in `measurement_freshness.expected_interval`.
- Results are cached per process for `CACHE_TTL_S`, misses included, so a dead
  sensor does not cost a query on every 30 s poll.
- Two windows: a short one covers fast sensors cheaply; only series with too
  few points there are asked again over the long window. A 15 s sensor never
  scans 14 days.
- The newest point is returned too. A reader whose LAST window came back empty
  can still show that value — dimmed, never hidden.
- A series silent for longer than the long window has no cadence left to
  measure, but it still has a last value. One LAST query over
  `LAST_SEEN_WINDOW_S` finds it, so a sensor that stopped weeks ago shows its
  last value dimmed instead of "—". Only those series are asked, and the
  answer is cached like any other.
"""

import logging
import statistics
import threading
import time
from typing import Dict, Iterable, Optional, Tuple

logger = logging.getLogger(__name__)

SAMPLES = 6                     # points per series → up to 5 gaps
MIN_GAPS = 2
SHORT_WINDOW_S = 6 * 3600
LONG_WINDOW_S = 14 * 86400
LAST_SEEN_WINDOW_S = 400 * 86400   # last value of a long-silent series
CACHE_TTL_S = 600
MIN_GAP_S = 1.0                 # channels written in one burst are not a cadence

Key = Tuple[str, str, str, Optional[str]]
Observation = Tuple[Optional[float], Optional[list]]   # (interval_s, [ts, value])

_cache: Dict[Key, Tuple[float, Observation]] = {}
_lock = threading.Lock()


def interval_from_times(times: Iterable[float]) -> Optional[float]:
    """Median gap (s) between consecutive arrival times, or None if too few."""
    ts = sorted(float(t) for t in times if t is not None)
    gaps = [b - a for a, b in zip(ts, ts[1:]) if (b - a) >= MIN_GAP_S]
    if len(gaps) < MIN_GAPS:
        return None
    return float(statistics.median(gaps))


def _observe(points) -> Observation:
    if not points:
        return None, None
    return interval_from_times(p[0] for p in points), list(points[-1])


def observe(specs, query=None, last_query=None) -> Dict[Key, Observation]:
    """Observed (interval_s, newest point) for each `(unit, device_id, channel, measure)`.

    `query` is injectable for tests; it defaults to
    `influx.query_recent_points_bulk(specs, past_sec, n) -> (points, ok)`.
    `last_query` finds the last value of series with no point in the long
    window: `influx.query_last_values_bulk_status(specs, past_sec) -> (values, ok)`.
    It defaults to Influx only when `query` does too; an injected `query`
    without `last_query` skips that step.
    A failed query is not cached — the next poll tries again.
    """
    from aot.utils.influx import bulk_key
    if query is None:
        from aot.utils.influx import query_recent_points_bulk as query
        if last_query is None:
            from aot.utils.influx import query_last_values_bulk_status as last_query

    keys = {}
    for s in specs:
        if s and s[0] and s[1]:
            keys[bulk_key(*s)] = s
    if not keys:
        return {}

    now = time.monotonic()
    out: Dict[Key, Observation] = {}
    missing = []
    with _lock:
        for k, s in keys.items():
            hit = _cache.get(k)
            if hit and hit[0] > now:
                out[k] = hit[1]
            else:
                missing.append(s)
    if not missing:
        return out

    fresh: Dict[Key, Observation] = {}
    points, ok = query(missing, SHORT_WINDOW_S, SAMPLES)
    if not ok:
        return out
    retry = []
    for s in missing:
        k = bulk_key(*s)
        pts = points.get(k) or []
        if len(pts) >= MIN_GAPS + 1:
            fresh[k] = _observe(pts)
        else:
            retry.append(s)
    if retry:
        points2, ok2 = query(retry, LONG_WINDOW_S, SAMPLES)
        if ok2:
            silent = []
            for s in retry:
                k = bulk_key(*s)
                pts = points2.get(k) or []
                if pts or last_query is None:
                    fresh[k] = _observe(pts)
                else:
                    silent.append(s)
            if silent:
                last, ok3 = last_query(silent, LAST_SEEN_WINDOW_S)
                if ok3:
                    for s in silent:
                        k = bulk_key(*s)
                        hit = last.get(k)
                        fresh[k] = (None, list(hit) if hit else None)

    expires = time.monotonic() + CACHE_TTL_S
    with _lock:
        for k, obs in fresh.items():
            _cache[k] = (expires, obs)
    out.update(fresh)
    return out


def clear_cache():
    with _lock:
        _cache.clear()
