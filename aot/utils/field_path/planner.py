# coding=utf-8
"""Boustrophedon coverage planner for a multirotor inside a plot polygon.

All planning happens in the local metric plane of `plot_geometry.local_frame`
(the one projection the geo code uses); input and output are WGS84 lon/lat.

Safety model
------------
- An autopilot does not fly the polyline: it rounds pass-through waypoints by
  roughly its acceptance radius (about 2 m by default on ArduCopter and PX4).
  The contract is therefore stated for the rounded track: every leg, and every
  corner cut by up to `CORNER_M` along both legs, stays `margin_m` away from the
  plot edge, holes and exclusions.
- `fence` is built so that this usually holds: boundary shrunk by `margin_m`,
  holes and exclusions grown by `margin_m + CORNER_M`, and reflex plot corners
  (where a turn also has the obstacle on its inside) rounded off by the same.
- `_path_is_unsafe` then measures the finished lon/lat path against the original
  plot and exclusions, not against `fence`. A failure is a `block` check, never
  a silently altered path.
- Offsets use mitre joins: round joins are polygon approximations whose chords
  pass closer to the obstacle than the requested distance.
"""
import hashlib
import heapq
import json
import math
import time
import warnings

import numpy as np
import shapely
from shapely import affinity
from shapely.geometry import LineString, Point, Polygon, shape as to_shape
from shapely.ops import transform, unary_union

from aot.space.plot_geometry import local_frame

SCHEMA = 1

MIN_MARGIN_M = 2.0
CORNER_M = 2.0
MAX_SWATHS = 2000
MAX_FENCE_VERTICES = 800
# Plot plus exclusions, counted on the raw GeoJSON before any geometry is built.
MAX_INPUT_VERTICES = 2000
TIME_BUDGET_S = 10.0
MAX_EXCLUSIONS = 50
MIN_SWATH_M = 0.5
# Slack for "is inside" predicates, and for measuring the finished path (which
# also carries the 1e-7 degree output rounding). Far below MIN_MARGIN_M.
EPS_M = 0.05
TOLERANCE_M = 0.1
# A reflex corner flatter than this moves a CORNER_M cut by less than TOLERANCE_M.
FLAT_TURN_RAD = math.radians(4)
# Flight-time model, fitted to 16 ArduCopter 4.6 SITL flights over real plots
# (3-9 m/s): acceleration on each leg plus a settling time at each turn.
ACCEL_MPS2 = 3.0
TURN_S = 1.3
SPRAY_IN_NO_FLY_M2 = 1.0
SPRAY_OUTSIDE_RATIO = 0.02
LOW_COVERAGE = 0.90
MANY_WAYPOINTS = 700


class _OutOfTime(Exception):
    pass


class ParamError(ValueError):
    """A request parameter is missing or out of range. `field` names it."""

    def __init__(self, field):
        super().__init__(field)
        self.field = field


def _number(raw, field, low, high, default=None, optional=False):
    if raw is None or raw == '':
        if default is not None:
            return float(default)
        if optional:
            return None
        raise ParamError(field)
    if isinstance(raw, bool):
        raise ParamError(field)
    try:
        val = float(raw)
    except (TypeError, ValueError):
        raise ParamError(field)
    if not math.isfinite(val) or not low <= val <= high:
        raise ParamError(field)
    return val


def parse_params(raw):
    raw = raw or {}
    out = {
        'work_width_m': _number(raw.get('work_width_m'), 'work_width_m', 0.5, 100),
        'overlap_m': _number(raw.get('overlap_m'), 'overlap_m', 0, 99, default=0),
        'margin_m': _number(raw.get('margin_m'), 'margin_m', MIN_MARGIN_M, 100,
                            default=3),
        'angle_deg': _number(raw.get('angle_deg'), 'angle_deg', 0, 180,
                             optional=True),
        'altitude_m': _number(raw.get('altitude_m'), 'altitude_m', 1, 500,
                              optional=True),
        'speed_mps': _number(raw.get('speed_mps'), 'speed_mps', 0.5, 30,
                             default=5),
    }
    # A spacing near zero would ask for an unbounded number of lines.
    if out['work_width_m'] - out['overlap_m'] < 0.2:
        raise ParamError('overlap_m')
    return out


def geometry_hash(geometry):
    blob = json.dumps(geometry, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(blob.encode('utf-8')).hexdigest()[:16]


def _raw_positions(geometry):
    """(vertex count, smallest lon, largest lon) of a GeoJSON geometry, without
    building it. Malformed input counts as empty and is refused later."""
    count, low, high = 0, math.inf, -math.inf
    stack = [geometry.get('coordinates') if isinstance(geometry, dict) else None]
    while stack:
        item = stack.pop()
        if not isinstance(item, (list, tuple)) or not item:
            continue
        if isinstance(item[0], (int, float)):
            count += 1
            low, high = min(low, item[0]), max(high, item[0])
        else:
            stack.extend(item)
        if count > MAX_INPUT_VERTICES:
            break
    return count, low, high


def _single_polygon(geometry):
    """GeoJSON geometry -> (shapely Polygon in lon/lat, None) or (None, code)."""
    if not isinstance(geometry, dict) or geometry.get('type') not in (
            'Polygon', 'MultiPolygon'):
        return None, 'no_geometry'
    try:
        geom = to_shape(geometry)
    except Exception:
        return None, 'invalid_geometry'
    if geom.geom_type == 'MultiPolygon':
        if len(geom.geoms) != 1:
            return None, 'multiple_parts'
        geom = geom.geoms[0]
    if geom.is_empty or not geom.is_valid:
        return None, 'invalid_geometry'
    return shapely.force_2d(geom), None


def _polygons(geom):
    if geom.is_empty:
        return []
    if geom.geom_type == 'Polygon':
        return [geom]
    return [g for part in getattr(geom, 'geoms', []) for g in _polygons(part)]


def _lines(geom):
    if geom.is_empty:
        return []
    if geom.geom_type == 'LineString':
        return [geom]
    return [g for part in getattr(geom, 'geoms', []) for g in _lines(part)]


def _auto_angle(fence):
    # Same rule and angle convention (east = 0, counter-clockwise) as bed splitting.
    from aot.aot_flask.geo.plot_split import _longest_edge_angle
    with warnings.catch_warnings():
        warnings.filterwarnings('ignore', category=RuntimeWarning,
                                message='.*oriented_envelope.*')
        rect = fence.minimum_rotated_rectangle
    angle = _longest_edge_angle(rect) if hasattr(rect, 'exterior') else None
    return (angle or 0.0) % 180.0


def _swaths(fence, angle, width, spacing, margin):
    """Parallel work lines clipped to the fence -> ([[(x, y), (x, y)]], skipped)."""
    flat = affinity.rotate(fence, -angle, origin=(0, 0))
    minx, miny, maxx, maxy = flat.bounds
    height = maxy - miny
    # Outermost lines sit so their swath reaches the plot edge, which is
    # `margin` outside the fence.
    inset = min(max(width / 2.0 - margin, EPS_M), height / 2.0)
    lo, hi = miny + inset, maxy - inset
    count = 1 if hi - lo < 1e-6 else int(math.ceil((hi - lo) / spacing - 1e-9)) + 1
    if count > MAX_SWATHS:
        return None, 0
    out, skipped = [], 0
    for y in np.linspace(lo, hi, count):
        cut = flat.intersection(LineString([(minx - 1, y), (maxx + 1, y)]))
        for piece in _lines(cut):
            if piece.length < MIN_SWATH_M:
                skipped += 1
                continue
            xs = [c[0] for c in piece.coords]
            seg = affinity.rotate(LineString([(min(xs), y), (max(xs), y)]),
                                  angle, origin=(0, 0))
            out.append(list(seg.coords))
    if len(out) > MAX_SWATHS:
        return None, 0
    return out, skipped


def _order(swaths):
    """Greedy nearest-endpoint order; on a convex field this is the usual zigzag."""
    ends = np.asarray(swaths, dtype=float)          # (n, 2 ends, xy)
    left = np.ones(len(swaths), dtype=bool)
    out = [swaths[0]]
    left[0] = False
    here = ends[0][1]
    for _ in range(len(swaths) - 1):
        idx = np.flatnonzero(left)
        d = np.linalg.norm(ends[idx] - here, axis=2)
        k, end = np.unravel_index(np.argmin(d), d.shape)
        i = idx[k]
        seg = swaths[i] if end == 0 else swaths[i][::-1]
        out.append(seg)
        left[i] = False
        here = np.asarray(seg[1], dtype=float)
    return out


class _Router:
    """Shortest connection between two points that stays inside the fence."""

    def __init__(self, cover, deadline):
        self.cover = cover
        self.deadline = deadline
        shapely.prepare(cover)
        self.nodes = None

    def _visible(self, a, b):
        if math.dist(a, b) < 1e-9:
            return True
        return self.cover.covers(LineString([a, b]))

    def route(self, a, b):
        a, b = tuple(a), tuple(b)
        if time.monotonic() > self.deadline:
            raise _OutOfTime
        if self._visible(a, b):
            return [a, b]
        if self.nodes is None:
            self.nodes = []
            for poly in _polygons(self.fence):
                for ring in [poly.exterior, *poly.interiors]:
                    self.nodes.extend(tuple(c) for c in ring.coords[:-1])
            self.edges = {}
        pts = self.nodes + [a, b]
        src, dst = len(pts) - 2, len(pts) - 1
        n = len(self.nodes)
        dist = {src: 0.0}
        prev = {}
        heap = [(0.0, src)]
        done = set()
        while heap:
            d, u = heapq.heappop(heap)
            if u in done:
                continue
            done.add(u)
            if time.monotonic() > self.deadline:
                raise _OutOfTime
            if u == dst:
                path = [u]
                while path[-1] != src:
                    path.append(prev[path[-1]])
                return [pts[i] for i in reversed(path)]
            for v in range(len(pts)):
                if v in done:
                    continue
                step = math.dist(pts[u], pts[v])
                if d + step >= dist.get(v, math.inf):
                    continue
                key = (u, v) if u < v else (v, u)
                if u < n and v < n:
                    ok = self.edges.get(key)
                    if ok is None:
                        ok = self.edges[key] = self._visible(pts[u], pts[v])
                else:
                    ok = self._visible(pts[u], pts[v])
                if ok:
                    dist[v] = d + step
                    prev[v] = u
                    heapq.heappush(heap, (d + step, v))
        return None


def _reflex_corners(polygon):
    """Exterior vertices of `polygon` that point into it by more than a flat turn."""
    ring = shapely.geometry.polygon.orient(Polygon(polygon.exterior), 1.0).exterior
    pts = list(ring.coords)[:-1]
    out = []
    for i, v in enumerate(pts):
        a, b = pts[i - 1], pts[(i + 1) % len(pts)]
        ux, uy, wx, wy = v[0] - a[0], v[1] - a[1], b[0] - v[0], b[1] - v[1]
        turn = math.atan2(ux * wy - uy * wx, ux * wx + uy * wy)
        if turn < -FLAT_TURN_RAD:
            out.append(v)
    return out


def _obstacle_clearances(boundary, excl, margin, corner=CORNER_M):
    """The fence: where waypoints may be placed."""
    mitre = dict(join_style='mitre', mitre_limit=2.0)
    solid = Polygon(boundary.exterior)
    fence = solid.buffer(-margin, **mitre)
    inner = [Polygon(r) for r in boundary.interiors] + list(excl)
    keep_out = [p.buffer(margin + corner, **mitre) for p in inner]
    if corner:
        keep_out += [Point(v).buffer(margin + corner, quad_segs=4)
                     for v in _reflex_corners(boundary)]
    if keep_out:
        fence = fence.difference(unary_union(keep_out))
    return fence


def _path_is_unsafe(points, boundary, excl, margin):
    """Measure the finished path against the original plot and exclusions.

    `points` are the output waypoints in the metric plane. True if a leg, or a
    corner cut by up to CORNER_M, comes closer than `margin`.
    """
    allowed = boundary.buffer(-(margin - TOLERANCE_M), join_style='round',
                              quad_segs=16)
    if excl:
        allowed = allowed.difference(unary_union(
            [p.buffer(margin - TOLERANCE_M, quad_segs=16) for p in excl]))
    shapely.prepare(allowed)

    def along(a, b):
        d = math.dist(a, b)
        t = min(CORNER_M, d) / d if d else 0
        return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)

    for a, b in zip(points, points[1:]):
        if not allowed.covers(LineString([a, b])):
            return True
    for before, v, after in zip(points, points[1:], points[2:]):
        p, q = along(v, before), along(v, after)
        cut = Polygon([p, v, q])
        if cut.area < 1e-9:
            cut = LineString([p, v, q])
        if not allowed.covers(cut):
            return True
    return False


def _flight_legs(points, speed):
    """Timing of each leg of `points` (metres).

    One dict per leg: `wait` seconds settling at its first point, `v` the
    speeds [start, peak, end] in m/s, `s` seconds spent moving.
    """
    corner = [0.0] * len(points)
    wait = [0.0] * len(points)
    for i in range(1, len(points) - 1):
        (ax, ay), (bx, by), (cx, cy) = points[i - 1:i + 2]
        turn = abs(math.atan2((bx - ax) * (cy - by) - (by - ay) * (cx - bx),
                              (bx - ax) * (cx - bx) + (by - ay) * (cy - by)))
        corner[i] = speed * max(0.0, math.cos(turn))
        if turn > FLAT_TURN_RAD:
            wait[i] = TURN_S
    legs = []
    for i in range(1, len(points)):
        length = math.dist(points[i - 1], points[i])
        u, w, a = corner[i - 1], corner[i], ACCEL_MPS2
        peak = moving = 0.0
        if length >= 1e-6:
            peak = min(speed, math.sqrt(max((2 * a * length + u * u + w * w) / 2,
                                            u * u, w * w)))
            cruise = length - (2 * peak * peak - u * u - w * w) / (2 * a)
            moving = (2 * peak - u - w) / a + max(0.0, cruise) / peak
        legs.append({'wait': wait[i - 1], 'v': [u, peak, w], 's': moving})
    return legs


def _flight_seconds(points, speed):
    """Seconds to fly `points` (metres). Length / speed is 1.3-3.6x too short."""
    return sum(leg['wait'] + leg['s'] for leg in _flight_legs(points, speed))


def _playback(segments, flown, speed):
    """What a browser needs to replay the flight: waypoints and timed legs."""
    work, last = [], None
    for seg in segments:
        for pt in seg['line']:
            if pt == last:
                continue
            if last is not None:
                work.append(seg['work_on'])
            last = pt
    return {
        'points': waypoints({'segments': segments}),
        'accel': ACCEL_MPS2,
        'legs': [{'work': on, 'wait': leg['wait'], 's': round(leg['s'], 2),
                  'v': [round(x, 2) for x in leg['v']]}
                 for on, leg in zip(work, _flight_legs(flown, speed))],
    }


def _check(code, severity, **detail):
    out = {'code': code, 'severity': severity}
    out.update(detail)
    return out


def plan_coverage(geometry, params, exclusions=()):
    """Plan a coverage path.

    geometry   : GeoJSON Polygon (or one-part MultiPolygon), lon/lat
    params     : output of `parse_params`
    exclusions : GeoJSON Polygons drawn for this job, lon/lat

    Returns the path model. A path that must not be used carries a check with
    severity 'block' (see `is_blocked`) and may have no segments.
    """
    result = {
        'schema': SCHEMA, 'source': 'aot',
        'geometry_hash': geometry_hash(geometry),
        'vehicle': {'kind': 'air', **params},
        'area': {'boundary': None, 'exclusions': []},
        'segments': [], 'stats': {}, 'checks': [],
    }
    checks = result['checks']
    deadline = time.monotonic() + TIME_BUDGET_S

    if len(exclusions) > MAX_EXCLUSIONS:
        checks.append(_check('too_complex', 'block'))
        return result
    vertices, low, high = 0, math.inf, -math.inf
    for raw in [geometry, *exclusions]:
        n, lo, hi = _raw_positions(raw)
        vertices, low, high = vertices + n, min(low, lo), max(high, hi)
        if vertices > MAX_INPUT_VERTICES:
            checks.append(_check('too_complex', 'block'))
            return result
    # The planar projection would turn such a plot into its complement.
    if vertices and high - low > 180:
        checks.append(_check('antimeridian', 'block'))
        return result

    boundary_ll, err = _single_polygon(geometry)
    if err:
        checks.append(_check(err, 'block'))
        return result
    excl_ll = []
    for raw in exclusions:
        poly, err = _single_polygon(raw)
        if err:
            checks.append(_check('invalid_exclusion', 'block'))
            return result
        excl_ll.append(poly)

    to_m, from_m, _lat0 = local_frame(shapely.geometry.mapping(boundary_ll))
    if to_m is None:
        checks.append(_check('invalid_geometry', 'block'))
        return result
    ox, oy = to_m(*boundary_ll.exterior.coords[0][:2])

    def fwd(x, y, z=None):
        x, y = to_m(np.asarray(x), np.asarray(y))
        return x - ox, y - oy

    def back(x, y):
        lon, lat = from_m(x + ox, y + oy)
        return [round(lon, 7), round(lat, 7)]

    def ring_ll(ring):
        return [[round(c[0], 7), round(c[1], 7)] for c in ring.coords]

    # What the vehicle's own geofence should hold: the real edges, no margin.
    holes_ll = [Polygon(r) for r in boundary_ll.interiors]
    result['area'] = {
        'boundary': ring_ll(boundary_ll.exterior),
        'exclusions': [ring_ll(p.exterior) for p in holes_ll + excl_ll],
    }

    boundary = transform(fwd, boundary_ll)
    excl = [transform(fwd, p) for p in excl_ll]
    margin = params['margin_m']
    fence = _obstacle_clearances(boundary, excl, margin)
    parts = [p for p in _polygons(fence) if p.area > 0.01]
    if not parts:
        checks.append(_check('no_area', 'block'))
        return result
    if len(parts) > 1:
        checks.append(_check('disconnected', 'block', parts=len(parts)))
        return result
    fence = parts[0]
    if shapely.get_num_coordinates(fence) > MAX_FENCE_VERTICES:
        checks.append(_check('too_complex', 'block'))
        return result

    angle = params['angle_deg']
    if angle is None:
        angle = _auto_angle(fence)
    width = params['work_width_m']
    swaths, skipped = _swaths(fence, angle, width,
                              width - params['overlap_m'], margin)
    if swaths is None:
        checks.append(_check('too_many_swaths', 'block'))
        return result
    if not swaths:
        checks.append(_check('no_area', 'block'))
        return result
    if skipped:
        checks.append(_check('short_swaths_skipped', 'warn', count=skipped))

    router = _Router(fence.buffer(EPS_M, join_style='mitre', mitre_limit=2.0),
                     deadline)
    router.fence = fence
    ordered = _order(swaths)
    segments = []
    for i, swath in enumerate(ordered):
        if i:
            try:
                link = router.route(ordered[i - 1][1], swath[0])
            except _OutOfTime:
                checks.append(_check('too_slow', 'block'))
                return result
            if link is None:
                checks.append(_check('no_route', 'block'))
                return result
            segments.append(('transit', link))
        segments.append(('swath', [tuple(p) for p in swath]))

    # End where the path began. A ground station's return-to-launch is a
    # straight line and would cross a no-fly area lying between the two ends.
    start, end = tuple(ordered[0][0]), tuple(ordered[-1][1])
    if math.dist(start, end) > TOLERANCE_M:
        try:
            home = router.route(end, start)
        except _OutOfTime:
            checks.append(_check('too_slow', 'block'))
            return result
        if home is None:
            checks.append(_check('no_route', 'block'))
            return result
        segments.append(('transit', home))

    out_segments = [
        {'kind': kind, 'work_on': kind == 'swath',
         'line': [back(x, y) for x, y in pts]}
        for kind, pts in segments]
    flown = [fwd(lon, lat) for lon, lat in waypoints({'segments': out_segments})]
    if _path_is_unsafe(flown, boundary, excl, margin):
        checks.append(_check('outside_fence', 'block'))
        return result

    work_len = sum(LineString(p).length for k, p in segments if k == 'swath')
    total_len = sum(LineString(p).length for _k, p in segments)
    no_fly = unary_union([Polygon(r) for r in boundary.interiors] + excl)
    target = boundary.difference(no_fly)
    work_lines = [LineString(p) for k, p in segments if k == 'swath']
    # Clearance is kept by the aircraft; the working width reaches further.
    band = unary_union([ln.buffer(width / 2.0, cap_style='flat')
                        for ln in work_lines])
    if band.intersection(no_fly).area > SPRAY_IN_NO_FLY_M2:
        checks.append(_check('spray_in_no_fly', 'warn'))
    outside = band.difference(Polygon(boundary.exterior)).area
    if outside > SPRAY_OUTSIDE_RATIO * target.area:
        checks.append(_check('spray_outside', 'warn'))
    sprayed = unary_union([ln.buffer(width / 2.0, cap_style='square')
                           for ln in work_lines])
    ratio = (sprayed.intersection(target).area / target.area) if target.area else 0
    if ratio < LOW_COVERAGE:
        checks.append(_check('low_coverage', 'warn'))

    result['segments'] = out_segments
    result['playback'] = _playback(out_segments, flown, params['speed_mps'])
    n_wp = len(waypoints(result))
    if n_wp > MANY_WAYPOINTS:
        checks.append(_check('many_waypoints', 'warn', count=n_wp))
    result['stats'] = {
        'angle_deg': round(angle, 1),
        'swaths': len(ordered),
        'waypoints': n_wp,
        'length_m': round(total_len, 1),
        'work_length_m': round(work_len, 1),
        'est_duration_s': int(round(_flight_seconds(flown, params['speed_mps']))),
        'covered_ratio': round(ratio, 3),
    }
    return result


def is_blocked(path):
    return any(c['severity'] == 'block' for c in path['checks'])


def waypoints(path):
    """Segment lines joined into one [lon, lat] list, shared endpoints once."""
    out = []
    for seg in path['segments']:
        for pt in seg['line']:
            if not out or out[-1] != pt:
                out.append(pt)
    return out
