# coding=utf-8
"""Camera aim -> ground footprint, and "which cameras see this place".

Pure geometry on top of `aot/space/camera_aim.py` (the aim a slot carries) and
`device_location.locate()`. The ground projection reuses the tangent-plane ENU
offset of `aot/utils/geo_photo_georef.py` (`_offset_to_lnglat`), so there is one
metre->degree convention.

Defaults (documented contract, S2/S3 rely on them):
  * hfov unknown            -> DEFAULT_HFOV_DEG (90), reported as `hfov_assumed: True`
  * vertical fov            -> hfov scaled by 3:4 (the camera frame is 4:3)
  * `max_range_m`           -> 30 m; nothing further than this is drawn
  * tilt < 0 and height > 0 -> ground trapezoid (near/far from the vertical fov);
                               a far ray at/above the horizon is capped at max_range
  * otherwise               -> sector (apex at the camera) of radius max_range
  * fitting-placed camera   -> footprint None, reason 'fitting_position_unknown'
    (a fitting entry has no coordinate of its own; Placement.point is the facility
    centre, so a footprint from it would be misleading)

@phase active
@stability experimental
"""
import math

from aot.utils.geo_photo_georef import _offset_to_lnglat

DEFAULT_HFOV_DEG = 90.0
DEFAULT_MAX_RANGE_M = 30.0
_ASPECT = 0.75
_SECTOR_STEPS = 8
_HORIZON_EPS_DEG = 0.5
COMPASS8 = ('N', 'NE', 'E', 'SE', 'S', 'SW', 'W', 'NW')


def compass8(heading_deg):
    """0..360 -> 'N' | 'NE' | ... (45-degree bins centred on the points)."""
    return COMPASS8[int(((float(heading_deg) % 360.0) + 22.5) // 45) % 8]


def _ring(lat, lng, pts):
    ring = []
    for e, n in pts:
        lo, la = _offset_to_lnglat(lat, lng, e, n)
        ring.append([round(lo, 7), round(la, 7)])
    ring.append(list(ring[0]))
    return ring


def _enu(heading_deg, along, across):
    """(along the heading, to its right) metres -> (east, north)."""
    h = math.radians(heading_deg)
    return (along * math.sin(h) + across * math.cos(h),
            along * math.cos(h) - across * math.sin(h))


def footprint(lat, lng, aim, hfov_deg, *, max_range_m=DEFAULT_MAX_RANGE_M):
    """GeoJSON Polygon geometry ([lng, lat] ring, closed) or None when aim is None."""
    if not aim or aim.get('heading_deg') is None or lat is None or lng is None:
        return None
    heading = float(aim['heading_deg'])
    hfov = float(hfov_deg) if hfov_deg else DEFAULT_HFOV_DEG
    rng = float(max_range_m)
    pan = aim.get('pan_range_deg')
    if pan:
        # PTZ: the reachable sector (base direction +- pan/2, widened by the lens).
        width = min(360.0, max(float(pan) + min(max(hfov, 1.0), 179.0), 1.0))
        steps = max(_SECTOR_STEPS, int(math.ceil(width / 15.0)))
        if width >= 360.0:
            pts = [_enu(heading, rng * math.cos(2 * math.pi * i / steps),
                        rng * math.sin(2 * math.pi * i / steps))
                   for i in range(steps)]
        else:
            h = math.radians(width / 2.0)
            pts = [(0.0, 0.0)] + [
                _enu(heading, rng * math.cos(-h + 2 * h * i / steps),
                     rng * math.sin(-h + 2 * h * i / steps))
                for i in range(steps + 1)]
        return {'type': 'Polygon', 'coordinates': [_ring(lat, lng, pts)]}
    hfov = min(max(hfov, 1.0), 179.0)
    tilt = float(aim.get('tilt_deg') or 0.0)
    height = float(aim.get('mount_height_m') or 0.0)
    half = math.radians(hfov / 2.0)
    pts = None
    if tilt < 0 and height > 0:
        vhalf = math.atan(math.tan(half) * _ASPECT)
        dep = math.radians(-tilt)
        near_dep, far_dep = min(dep + vhalf, math.radians(89.9)), dep - vhalf
        near = height / math.tan(near_dep)
        far = rng if far_dep <= math.radians(_HORIZON_EPS_DEG) \
            else min(height / math.tan(far_dep), rng)
        if near < far:
            def edge(d):
                w = math.hypot(d, height) * math.tan(half)
                return _enu(heading, d, -w), _enu(heading, d, w)
            nl, nr = edge(near)
            fl, fr = edge(far)
            pts = [nl, nr, fr, fl]
    if pts is None:
        pts = [(0.0, 0.0)]
        for i in range(_SECTOR_STEPS + 1):
            a = -half + (2 * half) * i / _SECTOR_STEPS
            pts.append(_enu(heading, rng * math.cos(a), rng * math.sin(a)))
    return {'type': 'Polygon', 'coordinates': [_ring(lat, lng, pts)]}


def aim_view(placement, hfov_deg, *, max_range_m=DEFAULT_MAX_RANGE_M):
    """{aim, aim_source, footprint, hfov_assumed[, footprint_reason]} for a Placement."""
    aim = getattr(placement, 'aim', None)
    out = {'aim': aim, 'aim_source': getattr(placement, 'aim_source', None),
           'footprint': None, 'hfov_assumed': not hfov_deg}
    pt = getattr(placement, 'point', None)
    if aim is None:
        out['footprint_reason'] = 'no_aim'
    elif pt is None:
        out['footprint_reason'] = 'no_position'
    elif placement.source != 'marker':
        out['footprint_reason'] = 'fitting_position_unknown' \
            if placement.source == 'fitting' else 'no_position'
    else:
        out['footprint'] = footprint(pt[0], pt[1], aim, hfov_deg,
                                     max_range_m=max_range_m)
    return out


def looking(aim):
    """Compact aim for MCP: {heading_deg, compass, tilt_deg[, pan_range_deg]} or None.

    For a PTZ slot `heading_deg` is the base direction and `pan_range_deg` how far
    it turns around it — the live PTZ position is not known here.
    """
    if not aim or aim.get('heading_deg') is None:
        return None
    out = {'heading_deg': aim['heading_deg'], 'compass': compass8(aim['heading_deg']),
           'tilt_deg': aim.get('tilt_deg', 0.0)}
    if aim.get('pan_range_deg'):
        out['pan_range_deg'] = aim['pan_range_deg']
    return out


def ptz_cameras(camera_uids):
    """Subset of `camera_uids` whose driver reports pan/tilt (saved capabilities)."""
    ids = [str(u) for u in (camera_uids or ()) if u]
    if not ids:
        return set()
    from aot.camera_drivers.capabilities import PTZ_PAN_TILT, Capabilities
    from aot.databases.models.camera_driver import CameraDriver
    out = set()
    for row in CameraDriver.query.filter(CameraDriver.camera_id.in_(ids)).all():
        try:
            if Capabilities.from_json(row.capabilities).has(PTZ_PAN_TILT):
                out.add(row.camera_id)
        except Exception:
            continue
    return out


def where(placement):
    """Place names, outer -> inner (no ids)."""
    return [p.name for p in (getattr(placement, 'chain', None) or ()) if p.name]


# ---- polygon intersection (no shapely in the deployment) -------------------

def _polys(geom):
    if not isinstance(geom, dict):
        return []
    t, c = geom.get('type'), geom.get('coordinates')
    if t == 'Polygon' and c:
        return [c]
    if t == 'MultiPolygon':
        return [p for p in (c or []) if p]
    return []


def _in_ring(x, y, ring):
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi, xj, yj = ring[i][0], ring[i][1], ring[j][0], ring[j][1]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def _seg_cross(a, b, c, d):
    def o(p, q, r):
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
    return (o(a, b, c) * o(a, b, d) < 0) and (o(c, d, a) * o(c, d, b) < 0)


def rings_intersect(r1, r2):
    """Do two closed [lng, lat] rings overlap (planar; fine at camera scale)?"""
    if any(_in_ring(p[0], p[1], r2) for p in r1) or \
            any(_in_ring(p[0], p[1], r1) for p in r2):
        return True
    for i in range(len(r1) - 1):
        for j in range(len(r2) - 1):
            if _seg_cross(r1[i], r1[i + 1], r2[j], r2[j + 1]):
                return True
    return False


def geometry_intersects(foot, geom):
    """GeoJSON footprint Polygon vs a Polygon/MultiPolygon geometry (outer rings)."""
    f = _polys(foot)
    return bool(f) and any(rings_intersect(f[0][0], p[0]) for p in _polys(geom))


def cameras_seeing(place, *, allow=None, max_range_m=DEFAULT_MAX_RANGE_M):
    """Cameras whose ground footprint overlaps a plot/zone/facility shape.

    `place`: a GeoShape or its unique_id. Returns [{'unique_id', 'name',
    'distance_m' (camera -> shape centroid), 'where', 'looking'}] nearest first.
    Cameras without a marker position + aim (incl. fitting-placed) are skipped.
    `allow(camera_uid) -> bool` filters by group scope (Camera.tab_id). The space
    layer must not import the web layer, so the caller passes the check — e.g.
    `access.scope.can_operate_device`. None = no filter.
    """
    from aot.databases.models import Camera, GeoShape
    from aot.space import device_location as L
    import json
    shape = place if isinstance(place, GeoShape) else \
        GeoShape.query.filter_by(unique_id=str(place)).first()
    if shape is None:
        return []
    feat = shape.feature
    if isinstance(feat, str):
        try:
            feat = json.loads(feat)
        except ValueError:
            feat = None
    geom = (feat or {}).get('geometry') if isinstance(feat, dict) else None
    polys = _polys(geom)
    if not polys:
        return []
    ring = polys[0][0]
    cx = sum(p[0] for p in ring) / len(ring)
    cy = sum(p[1] for p in ring) / len(ring)
    cams = Camera.query.all()
    if not cams:
        return []
    if allow is not None:
        cams = [c for c in cams if allow(c.unique_id)]
    placements = L.locate_many([('camera', c.unique_id) for c in cams])
    out = []
    for c in cams:
        pl = placements.get(('camera', c.unique_id)) if isinstance(placements, dict) \
            else None
        if pl is None or pl.aim is None or pl.source != 'marker' or pl.point is None:
            continue
        foot = footprint(pl.point[0], pl.point[1], pl.aim, c.hfov_deg,
                         max_range_m=max_range_m)
        if not geometry_intersects(foot, geom):
            continue
        e = (pl.point[1] - cx) * 111320.0 * math.cos(math.radians(pl.point[0]))
        n = (pl.point[0] - cy) * 111320.0
        out.append({'unique_id': c.unique_id, 'name': c.name,
                    'distance_m': round(math.hypot(e, n), 1),
                    'where': where(pl), 'looking': looking(pl.aim)})
    out.sort(key=lambda r: r['distance_m'])
    return out


def camera_facts(device_id, placement=None):
    """MCP-ready facts for one camera ({} when the camera does not exist).

    Placed: `{'where': [...] (omitted when empty), 'looking': {...}|None}`.
    Not on any map: `{'placed': False}` plus, when it was placed before,
    `'last_seen': {'where', 'at' (UTC ISO), 'looking'}` — the spot it had when it
    was taken off the map (`device_location.last_known`). Search/AI only.
    """
    if placement is None:
        from aot.space import device_location as L
        placement = L.locate('camera', device_id)
    if placement is None:
        return {}
    out = {}
    try:
        if ptz_cameras([device_id]):
            out['ptz'] = True
    except Exception:
        pass
    if placement.basis == 'none':
        out['placed'] = False
        from aot.space import device_location as L
        from aot.utils.timekit import iso_utc
        lk = L.last_known(device_id)
        if lk is not None:
            seen = {'at': iso_utc(lk['ended_at'])}
            names = [n for _u, n in lk['chain'] if n]
            if names:
                seen['where'] = names
            seen['looking'] = looking(lk['aim'])
            out['last_seen'] = seen
        return out
    w = where(placement)
    if w:
        out['where'] = w
    out['looking'] = looking(placement.aim)
    return out


def camera_place_uids(device_id):
    """Place uids (site/zone/...) the camera is in now, or was last in when it is
    off the map — for place-scoped search."""
    from aot.space import device_location as L
    pl = L.locate('camera', device_id)
    if pl is None:
        return set()
    if pl.basis != 'none':
        return {p.unique_id for p in pl.chain if getattr(p, 'unique_id', None)}
    lk = L.last_known(device_id)
    return {u for u, _n in lk['chain']} if lk else set()
