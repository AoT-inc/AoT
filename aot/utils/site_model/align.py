# coding=utf-8
"""
Placement from two inputs pointed to on the map.

The model frame is +X east, +Z south, +Y up (metres). The map renderer
(``aot-map-model-3d.js``) turns the model about +Y by ``heading``: with
``u = x`` and ``v = -z`` a model point lands at

    east  = scale * (u cos h - v sin h)
    north = scale * (u sin h + v cos h)

from the origin, i.e. a positive heading is counter-clockwise seen from above.
``solve`` is the inverse of that.

@phase active
@stability experimental
"""
import math

_EARTH_A = 6378137.0
_EARTH_E2 = 6.69437999014e-3

MIN_MAP_DISTANCE_M = 2.0
MIN_MODEL_DISTANCE_M = 0.5
MAX_MAP_DISTANCE_M = 20000.0
SCALE_RANGE = (0.001, 1000.0)


class AlignError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def metres_per_degree(lat):
    s = math.sin(math.radians(lat))
    w = math.sqrt(1.0 - _EARTH_E2 * s * s)
    return (math.radians(1.0) * _EARTH_A * (1.0 - _EARTH_E2) / (w ** 3),
            math.radians(1.0) * _EARTH_A * math.cos(math.radians(lat)) / w)


def _wrap(degrees):
    return (degrees + 180.0) % 360.0 - 180.0


def solve(model_a, map_a, model_b, map_b):
    """``model_*`` = (x, z), ``map_*`` = (lat, lon) -> placement dict."""
    for lat, lon in (map_a, map_b):
        if not (math.isfinite(lat) and math.isfinite(lon) and abs(lat) < 89.0 and abs(lon) <= 180.0):
            raise AlignError('invalid_point')
    lat0 = (map_a[0] + map_b[0]) / 2.0
    per_lat, per_lon = metres_per_degree(lat0)
    # metres of B seen from A (the short way across the date line)
    east = _wrap(map_b[1] - map_a[1]) * per_lon
    north = (map_b[0] - map_a[0]) * per_lat
    du = model_b[0] - model_a[0]
    dv = -(model_b[1] - model_a[1])
    on_map, in_model = math.hypot(east, north), math.hypot(du, dv)
    if on_map < MIN_MAP_DISTANCE_M or in_model < MIN_MODEL_DISTANCE_M:
        raise AlignError('points_too_close')
    if on_map > MAX_MAP_DISTANCE_M:
        raise AlignError('points_too_far')
    scale = on_map / in_model
    if not SCALE_RANGE[0] <= scale <= SCALE_RANGE[1]:
        raise AlignError('bad_scale')
    angle = math.atan2(north, east) - math.atan2(dv, du)
    angle = math.atan2(math.sin(angle), math.cos(angle))
    c, s = math.cos(angle), math.sin(angle)
    # origin = A minus where A sits relative to the origin
    u, v = model_a[0], -model_a[1]
    off_east = scale * (u * c - v * s)
    off_north = scale * (u * s + v * c)
    return {
        'origin_lat': round(map_a[0] - off_north / per_lat, 8),
        'origin_lon': round(_wrap(map_a[1] - off_east / per_lon), 8),
        'heading': round(math.degrees(angle), 3),
        'scale': round(scale, 5),
    }
