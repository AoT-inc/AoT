# coding=utf-8
"""Approximate areas for the anonymous statistics report (ingest v2, ``basic.areas``).

A *site* is a top-level GeoShape of type 'site' that contains at least one Input or Output.
Containment uses the existing membership resolver (``aot.space.device_membership.device_ids_in_area``:
position markers, bindings and container members), not a new geometry test. Each site is reduced to
the geohash-5 cell (about 5 km) of its centroid; only ``{cell, sites}`` leaves the server. Raw
coordinates, names and ids never do. The snap is deterministic (no jitter).

Needs a Flask app context (the resolver uses the models' ``.query``).
"""
import logging
import re
from collections import Counter

logger = logging.getLogger("aot.stats")

PRECISION = 5
MAX_AREAS = 20
MAX_SITES_PER_AREA = 1000
_BASE32 = '0123456789bcdefghjkmnpqrstuvwxyz'
CELL_RE = re.compile(r'^[0-9bcdefghjkmnpqrstuvwxyz]{5}$')


def geohash_encode(lat, lon, precision=PRECISION):
    """Standard geohash of (lat, lon). Raises ValueError outside the valid range."""
    lat, lon = float(lat), float(lon)
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        raise ValueError('coordinate out of range')
    lat_r, lon_r = [-90.0, 90.0], [-180.0, 180.0]
    out, bits, bit, even = [], 0, 0, True
    while len(out) < precision:
        rng, val = (lon_r, lon) if even else (lat_r, lat)
        mid = (rng[0] + rng[1]) / 2
        if val >= mid:
            bits = (bits << 1) | 1
            rng[0] = mid
        else:
            bits <<= 1
            rng[1] = mid
        even = not even
        bit += 1
        if bit == 5:
            out.append(_BASE32[bits])
            bits, bit = 0, 0
    return ''.join(out)


def build_areas(cells):
    """['wydm9', ...] one entry per qualifying site -> contract list (<= 20, distinct cells)."""
    counts = Counter(c for c in cells if isinstance(c, str) and CELL_RE.match(c))
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:MAX_AREAS]
    return [{'cell': c, 'sites': min(n, MAX_SITES_PER_AREA)} for c, n in ranked]


def _site_cell(site_shape):
    from shapely.geometry import shape as shapely_shape
    from aot.space.device_membership import _feature
    geom = _feature(site_shape).get('geometry') or {}
    if geom.get('type') not in ('Polygon', 'MultiPolygon'):
        return None
    g = shapely_shape(geom)
    if g.is_empty:
        return None
    c = g.centroid
    return geohash_encode(c.y, c.x)


def site_cells():
    """One geohash-5 cell per top-level site that holds an Input or Output (app context)."""
    from aot.databases.models import GeoShape, Input, Output
    from aot.space.device_membership import device_ids_in_area
    from aot.utils import geo_hierarchy as gh

    rows = GeoShape.query.filter(GeoShape.type.in_(('site', 'zone'))).all()
    parents = gh.build_geo_parent_map(rows, use_cache=False)
    cells = []
    for s in rows:
        if s.type != 'site' or parents.get(s.id) is not None:
            continue
        try:
            ids = device_ids_in_area(s.unique_id, include_references=False)
            if not ids:
                continue
            ids = list(ids)
            has = (Input.query.filter(Input.unique_id.in_(ids)).first() is not None
                   or Output.query.filter(Output.unique_id.in_(ids)).first() is not None)
            if not has:
                continue
            cell = _site_cell(s)
        except Exception:
            logger.debug("Skipping a site for the area list", exc_info=True)
            continue
        if cell:
            cells.append(cell)
    return cells


def load_areas():
    """Contract-shaped ``basic.areas`` list (possibly empty). Never raises."""
    try:
        return build_areas(site_cells())
    except Exception:
        logger.debug("Could not compute statistics areas", exc_info=True)
        return []
