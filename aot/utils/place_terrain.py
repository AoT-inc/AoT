# coding=utf-8
"""Terrain summary of a drawn place (site, zone, plot) from the server DEM.

The map renders 3D terrain, but AI lookups only saw a flat outline (center, bbox, horizontal
area), so a slope site read as flat ground. This module samples the active DEM
(`dem_sampler`) inside the polygon and returns a small, values-only summary:

    {"state": "ready", "cell_m": 3.9,
     "elevation_m": {"min": 12, "mean": 201, "max": 387}, "relief_m": 375,
     "slope_deg": 27.9, "slope_max_deg": 41.2, "aspect": "N", "aspect_deg": 356,
     "surface_area_m2": 121400}

Rules (same as the water-circuit terrain work, `water_terrain.py`):
- The request path never downloads tiles. It reads the derived cache only; on a miss it
  returns {"state": "warming"} and queues one background job per process.
- No DEM configured -> None (callers add nothing; the answer stays as before).
- Unreadable samples are never filled with 0. Some missing -> "partial"; all missing -> not
  stored, retried on a later request.
- Cache is derived and regenerable (no migration):
    <AOT_LOCAL_DIR>/place_terrain_cache/<key>.json
    key = hash(geometry, sampler.version, RULES_VERSION)

Small plots: a plot smaller than SMALL_PLOT_CELLS DEM cells is mostly interpolation of a few
pixels, so `plot_terrain` answers with its enclosing zone (or site) instead, marked
{"basis": "zone"|"site"}. Without `basis` the values are the place's own.

Geometry: local equirectangular metres around the centroid (error < 0.1 % for places of a
few km). Grid spacing h = max(DEM cell, sqrt(area / MAX_NODES)), slope by central
differences at each grid node inside the polygon (neighbours may lie just outside it).
Aspect is the downslope azimuth of the mean gradient (0 = N, clockwise); below
FLAT_DEG it is "flat".
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

logger = logging.getLogger(__name__)

RULES_VERSION = 'grid-max(cell,sqrt(A/400))-cdiff/v1'
MAX_NODES = 400
FLAT_DEG = 2.0
JOB_BUDGET_S = 120.0
RETRY_AFTER_S = 60.0
KEEP_FILES = 2000
SMALL_PLOT_CELLS = 9        # below 3 x 3 DEM cells a plot borrows its zone's terrain
EARTH_R = 6371008.8
_DIRS = ('N', 'NE', 'E', 'SE', 'S', 'SW', 'W', 'NW')

STATE_WARMING, STATE_PARTIAL, STATE_READY = 'warming', 'partial', 'ready'


# ── geometry ────────────────────────────────────────────────────────────────

def _geometry(feature_or_geometry):
    g = feature_or_geometry
    if isinstance(g, dict) and g.get('type') == 'Feature':
        g = g.get('geometry')
    if not isinstance(g, dict) or g.get('type') not in ('Polygon', 'MultiPolygon'):
        return None
    return g


def _local_polygon(geom):
    """GeoJSON polygon -> (shapely polygon in local metres, (lng0, lat0), scale)."""
    from shapely.geometry import shape
    poly = shape(geom)
    if poly.is_empty or poly.area <= 0:
        return None
    if not poly.is_valid:
        poly = poly.buffer(0)
        if poly.is_empty:
            return None
    c = poly.centroid
    lng0, lat0 = c.x, c.y
    kx = math.radians(1.0) * EARTH_R * math.cos(math.radians(lat0))
    ky = math.radians(1.0) * EARTH_R
    from shapely.affinity import affine_transform
    local = affine_transform(poly, [kx, 0, 0, ky, -lng0 * kx, -lat0 * ky])
    return local, (lng0, lat0), (kx, ky)


# ── pure computation ────────────────────────────────────────────────────────

def summarize(feature_or_geometry, sampler, fetch=False, deadline=None) -> Optional[dict]:
    """Terrain summary of one polygon. None if the geometry is not a polygon.

    `fetch=False` reads cached tiles only (what the request path may do). Returns a dict
    whose `state` is ready/partial, or {"state": None} when not a single sample was readable.
    """
    geom = _geometry(feature_or_geometry)
    if geom is None:
        return None
    lp = _local_polygon(geom)
    if lp is None:
        return None
    poly, (lng0, lat0), (kx, ky) = lp
    from shapely.geometry import Point
    from shapely.prepared import prep

    area = float(poly.area)
    try:        # read one sample first: the sampler learns the served tile size, so cell_m is right
        sampler.elevation(lng0, lat0, fetch=fetch, _deadline=deadline) if deadline is not None \
            else sampler.elevation(lng0, lat0, fetch=fetch)
    except Exception:                                       # noqa: BLE001
        pass
    try:
        cell = float(sampler.cell_m(lat0))
    except Exception:                                       # noqa: BLE001
        cell = 10.0
    h = max(cell, math.sqrt(area / MAX_NODES))
    minx, miny, maxx, maxy = poly.bounds
    pp = prep(poly)
    i0, i1 = int(math.floor(minx / h)), int(math.ceil(maxx / h))
    j0, j1 = int(math.floor(miny / h)), int(math.ceil(maxy / h))
    inside = [(i, j) for i in range(i0, i1 + 1) for j in range(j0, j1 + 1)
              if pp.contains(Point(i * h, j * h))]
    if not inside:                       # smaller than one grid step: use the centroid
        inside = [(0, 0)]

    memo = {}

    def z(i, j):
        k = (i, j)
        if k not in memo:
            lng = lng0 + (i * h) / kx
            lat = lat0 + (j * h) / ky
            try:
                memo[k] = sampler.elevation(lng, lat, fetch=fetch, _deadline=deadline) \
                    if deadline is not None else sampler.elevation(lng, lat, fetch=fetch)
            except Exception:                               # noqa: BLE001
                memo[k] = None
        return memo[k]

    elevs, slopes, inv_cos, gxs, gys = [], [], [], [], []
    missing = 0
    for (i, j) in inside:
        if deadline is not None and time.time() >= deadline:
            break
        zc = z(i, j)
        if zc is None:
            missing += 1
            continue
        elevs.append(zc)
        g = []
        for (a, b), (c, d) in (((i + 1, j), (i - 1, j)), ((i, j + 1), (i, j - 1))):
            za, zb = z(a, b), z(c, d)
            if za is not None and zb is not None:
                g.append((za - zb) / (2 * h))
            elif za is not None:
                g.append((za - zc) / h)
            elif zb is not None:
                g.append((zc - zb) / h)
            else:
                g.append(None)
        if None in g:
            continue
        gx, gy = g
        gxs.append(gx)
        gys.append(gy)
        mag = math.hypot(gx, gy)
        slopes.append(math.degrees(math.atan(mag)))
        inv_cos.append(math.sqrt(1.0 + mag * mag))

    missing = len(inside) - len(elevs)          # unread centres + nodes skipped by the deadline
    if not elevs:
        return {"state": None}

    out = {"state": STATE_READY if not missing else STATE_PARTIAL,
           "cell_m": round(cell, 1),
           "elevation_m": {"min": round(min(elevs)), "mean": round(sum(elevs) / len(elevs)),
                           "max": round(max(elevs))},
           "relief_m": round(max(elevs) - min(elevs))}
    if slopes:
        s_sorted = sorted(slopes)
        out["slope_deg"] = round(sum(slopes) / len(slopes), 1)
        out["slope_max_deg"] = round(s_sorted[min(len(s_sorted) - 1, int(0.95 * len(s_sorted)))], 1)
        mgx, mgy = sum(gxs) / len(gxs), sum(gys) / len(gys)
        if math.degrees(math.atan(math.hypot(mgx, mgy))) < FLAT_DEG:
            out["aspect"] = "flat"
        else:
            az = (math.degrees(math.atan2(-mgx, -mgy)) + 360.0) % 360.0   # downslope, 0 = N
            out["aspect"] = _DIRS[int((az + 22.5) // 45) % 8]
            out["aspect_deg"] = round(az)
        out["surface_area_m2"] = round(area * sum(inv_cos) / len(inv_cos))
    if missing:
        out["unread_points"] = missing
    return out


# ── derived cache ───────────────────────────────────────────────────────────

def cache_root():
    local = os.environ.get('AOT_LOCAL_DIR')
    if local:
        return os.path.join(local, 'place_terrain_cache')
    from aot.config import DATABASE_PATH
    return os.path.join(DATABASE_PATH, 'place_terrain_cache')


def cache_key(geom, sampler) -> str:
    raw = json.dumps(geom, sort_keys=True, separators=(',', ':')) + '|' + \
        str(getattr(sampler, 'version', '')) + '|' + RULES_VERSION
    return hashlib.sha1(raw.encode('utf-8')).hexdigest()[:24]


def read_entry(key, root=None):
    path = os.path.join(root or cache_root(), key + '.json')
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def write_entry(key, entry, root=None):
    root = root or cache_root()
    try:
        os.makedirs(root, exist_ok=True)
        path = os.path.join(root, key + '.json')
        tmp = '%s.%d.tmp' % (path, threading.get_ident())
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(entry, fh, separators=(',', ':'))
        os.replace(tmp, path)
        _prune(root)
    except OSError as exc:
        logger.warning('[place-terrain] cache write failed: %s', type(exc).__name__)


def _prune(root, keep=KEEP_FILES):
    try:
        names = [n for n in os.listdir(root) if n.endswith('.json')]
        if len(names) <= keep:
            return
        rows = sorted((os.stat(os.path.join(root, n)).st_mtime, n) for n in names)
        for _mt, n in rows[:len(rows) - keep]:
            try:
                os.remove(os.path.join(root, n))
            except OSError:
                pass
    except OSError:
        pass


def build(geom, sampler, key, root=None, budget_s=JOB_BUDGET_S) -> Optional[dict]:
    """Background job: download what is needed, summarise, store. Nothing readable -> None."""
    entry = summarize(geom, sampler, fetch=True, deadline=time.time() + budget_s)
    if not entry or not entry.get('state'):
        return None
    write_entry(key, entry, root)
    return entry


# ── request path ────────────────────────────────────────────────────────────

_POOL = None
_POOL_LOCK = threading.Lock()
_PENDING = {}            # key -> queued_at


def _schedule(key, geom, sampler, root):
    global _POOL
    with _POOL_LOCK:
        at = _PENDING.get(key)
        if at is not None and time.time() - at < RETRY_AFTER_S:
            return
        _PENDING[key] = time.time()
        if _POOL is None:
            _POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix='place-terrain')
    _POOL.submit(_run, key, geom, sampler, root)


def _run(key, geom, sampler, root):
    try:
        if build(geom, sampler, key, root) is not None:
            with _POOL_LOCK:
                _PENDING.pop(key, None)
    except Exception:                                       # noqa: BLE001
        logger.exception('[place-terrain] background job failed')


def _sampler():
    try:
        from aot.utils import dem_sampler
        return dem_sampler.get_sampler()
    except Exception:                                       # noqa: BLE001 — same as no DEM
        logger.debug('[place-terrain] no sampler', exc_info=True)
        return None


def terrain_for(feature_or_geometry, sampler=None, root=None, schedule=True) -> Optional[dict]:
    """Request-path entry. Never downloads tiles.

    None: no DEM, or not a polygon (callers add nothing). Cached -> the summary.
    Miss -> {"state": "warming"} and one background job is queued.
    """
    geom = _geometry(feature_or_geometry)
    if geom is None:
        return None
    sampler = sampler or _sampler()
    if sampler is None:
        return None
    key = cache_key(geom, sampler)
    entry = read_entry(key, root)
    if entry:
        return entry
    if schedule:
        _schedule(key, geom, sampler, root)
    return {"state": STATE_WARMING}


def plot_terrain(feature_or_geometry, parent_of=None, sampler=None, root=None) -> Optional[dict]:
    """`terrain_for` for a plot; a plot below SMALL_PLOT_CELLS DEM cells uses its parent's.

    `parent_of()` -> (parent feature, 'zone'|'site') or None; called only for small plots.
    The parent is used only when its summary is ready/partial; otherwise the plot's own
    (or warming) answer stands, so nothing gets worse than before.
    """
    sampler = sampler or _sampler()
    own = terrain_for(feature_or_geometry, sampler=sampler, root=root)
    if own is None or parent_of is None:
        return own
    lp = _local_polygon(_geometry(feature_or_geometry))
    if lp is None:
        return own
    poly, (_lng0, lat0), _k = lp
    cell = own.get('cell_m')
    if not cell:
        try:
            cell = float(sampler.cell_m(lat0))
        except Exception:                                   # noqa: BLE001
            return own
    if poly.area >= SMALL_PLOT_CELLS * cell * cell:
        return own
    try:
        got = parent_of()
    except Exception:                                       # noqa: BLE001
        logger.debug('[place-terrain] parent lookup failed', exc_info=True)
        got = None
    if not got or not got[0]:
        return own
    parent = terrain_for(got[0], sampler=sampler, root=root)
    if not parent or parent.get('state') not in (STATE_READY, STATE_PARTIAL):
        return own
    return dict(parent, basis=got[1] or 'zone')
