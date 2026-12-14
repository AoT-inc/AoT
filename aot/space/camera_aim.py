# coding=utf-8
"""Aim (viewing direction) stored on a SLOT, not on the device row.

A replaced camera keeps the mount's direction, so the aim lives with the place
the device is bound to: a marker GeoShape (`meta_json['aim']`) or a facility
fitting entry (`fittings[].aim` and/or its `surface_normal`).

Aim dict (all numbers are floats after validation)::

    {'heading_deg': 0..360 compass, 0=N 90=E clockwise   (required for markers)
     'tilt_deg': -90..+30, 0=horizontal, negative = down  (optional)
     'mount_height_m': >= 0                               (optional)
     'pan_range_deg': 1..360, PTZ only                    (optional)}

PTZ: the direction a PTZ camera faces changes at run time and is never stored as
location. What the slot stores is its **base direction** (`heading_deg`, e.g. the
home preset) and how far it can turn (`pan_range_deg`, centred on the base;
360 = all round). Coverage then spans the whole reachable sector.

Facility-local convention (same as the map transform
`facility_layout.local_to_lnglat`): +X = east, +Z = south at orientation 0,
`orientation_deg` rotates the model exactly as that function does (note: despite
its docstring the east axis turns toward north at 90 — we follow the math the map
draws, and a test pins it). A local direction (dx, dz)
therefore maps to east = dx*cos t + dz*sin t, north = dx*sin t - dz*cos t, and
heading = atan2(east, north).

@phase active
@stability experimental
"""
import math

AIM_KEYS = ('heading_deg', 'tilt_deg', 'mount_height_m', 'pan_range_deg')
TILT_MIN, TILT_MAX = -90.0, 30.0


class AimError(ValueError):
    """The aim payload is malformed or out of range."""


def _num(v, key):
    if isinstance(v, bool) or v is None:
        raise AimError('aim.%s must be a number' % key)
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise AimError('aim.%s must be a number' % key)
    if math.isnan(f) or math.isinf(f):
        raise AimError('aim.%s must be finite' % key)
    return f


def validate_aim(aim, *, require_heading=True):
    """Return a normalized aim dict; raise AimError otherwise.

    Unknown keys are rejected. heading 360 is folded to 0.
    """
    if not isinstance(aim, dict):
        raise AimError('aim must be an object')
    extra = set(aim) - set(AIM_KEYS)
    if extra:
        raise AimError('aim has unknown keys: %s' % ', '.join(sorted(extra)))
    out = {}
    if aim.get('heading_deg') is not None:
        h = _num(aim['heading_deg'], 'heading_deg')
        if not 0.0 <= h <= 360.0:
            raise AimError('aim.heading_deg must be within 0..360')
        out['heading_deg'] = round(h, 1) % 360.0
    elif require_heading:
        raise AimError('aim.heading_deg is required')
    if aim.get('tilt_deg') is not None:
        t = _num(aim['tilt_deg'], 'tilt_deg')
        if not TILT_MIN <= t <= TILT_MAX:
            raise AimError('aim.tilt_deg must be within %g..%g'
                           % (TILT_MIN, TILT_MAX))
        out['tilt_deg'] = round(t, 1)
    if aim.get('mount_height_m') is not None:
        m = _num(aim['mount_height_m'], 'mount_height_m')
        if m < 0:
            raise AimError('aim.mount_height_m must be >= 0')
        out['mount_height_m'] = round(m, 2)
    if aim.get('pan_range_deg') is not None:
        r = _num(aim['pan_range_deg'], 'pan_range_deg')
        if not 0.0 < r <= 360.0:
            raise AimError('aim.pan_range_deg must be within 0..360 (0 excluded)')
        out['pan_range_deg'] = round(r, 1)
    return out


def heading_from_local_normal(normal, orientation_deg=0.0):
    """Facility-local `surface_normal` [x, y, z] -> compass heading (0..360).

    None when the normal is missing or vertical (no horizontal component).
    """
    if not normal or len(normal) < 3:
        return None
    try:
        nx, nz = float(normal[0]), float(normal[2])
    except (TypeError, ValueError):
        return None
    if abs(nx) < 1e-9 and abs(nz) < 1e-9:
        return None
    t = math.radians(float(orientation_deg or 0.0))
    east = nx * math.cos(t) + nz * math.sin(t)
    north = nx * math.sin(t) - nz * math.cos(t)
    return round(math.degrees(math.atan2(east, north)), 1) % 360.0


def marker_aim(shape):
    """Validated aim stored on a marker shape, or None (never raises)."""
    meta = getattr(shape, 'meta_json', None)
    raw = meta.get('aim') if isinstance(meta, dict) else None
    if raw is None:
        return None
    try:
        return validate_aim(raw)
    except AimError:
        return None


def fitting_aim(entry, orientation_deg=0.0):
    """(aim, source) for a fitting entry; (None, None) if nothing is aimed.

    An explicit `entry['aim']` with heading_deg wins ('fitting'); without a
    heading its tilt/height are combined with the heading derived from
    `surface_normal` ('fitting_normal').
    """
    if not isinstance(entry, dict):
        return None, None
    explicit = {}
    if entry.get('aim') is not None:
        try:
            explicit = validate_aim(entry['aim'], require_heading=False)
        except AimError:
            explicit = {}
    if 'heading_deg' in explicit:
        return explicit, 'fitting'
    h = heading_from_local_normal(entry.get('surface_normal'), orientation_deg)
    if h is None:
        return None, None
    return dict(explicit, heading_deg=h), 'fitting_normal'


def validate_fittings_aim(fittings):
    """Error string for the first bad `fittings[].aim`, else None."""
    for f in fittings or ():
        if isinstance(f, dict) and f.get('aim') is not None:
            try:
                validate_aim(f['aim'], require_heading=False)
            except AimError as e:
                return '%s (fitting %s)' % (e, f.get('id'))
    return None


def aim_needs_marker_error(aim, map_uuid, lat, lng):
    """Message when an `aim` write cannot be applied, else None.

    An aim lives on a marker; with no map or no coordinates (the unplace path)
    nothing is written, so the caller must refuse instead of answering ok.
    """
    if aim is None:
        return None
    if not map_uuid or lat in (None, '') or lng in (None, ''):
        return 'aim needs a placed marker (send map_uuid, lat and lng)'
    return None
