# coding=utf-8
"""Planting layout stored on a drawn plot (`GeoPlot.layout`).

The map layer and the AI capacity calculation both read the layout through this
module, so they count the same rows and plants. Counting itself stays in
`plot_geometry.capacity_estimate`.
"""
import math

from aot.space.plot_geometry import (_to_local_m, capacity_estimate,
                                     dimensions, geometry_of, local_frame)

# key -> (min, max). Bounds reject typos (a pitch of 0.9 meant as metres), not
# unusual farms.
_RANGES = {
    'bed_pitch_cm': (10.0, 5000.0),
    'row_spacing_cm': (5.0, 5000.0),
    'plant_spacing_cm': (2.0, 5000.0),
    'margin_cm': (0.0, 100000.0),
    'angle_deg': (0.0, 180.0),
}
_MAX_ROWS_PER_BED = 50
KEYS = tuple(_RANGES) + ('rows_per_bed',)


def clean(raw):
    """Client value -> (layout dict or None, error message or None).

    None, {} and a dict whose values are all empty mean "automatic" -> None.
    """
    if raw is None:
        return None, None
    if not isinstance(raw, dict):
        return None, 'layout must be an object'
    unknown = sorted(str(k) for k in raw if k not in KEYS)
    if unknown:
        return None, 'layout: unknown key(s) %s' % ', '.join(unknown)
    out = {}
    for key, value in raw.items():
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        if isinstance(value, bool):
            return None, 'layout.%s must be a number' % key
        try:
            num = float(value)
        except (TypeError, ValueError):
            return None, 'layout.%s must be a number' % key
        if not math.isfinite(num):
            return None, 'layout.%s must be a number' % key
        if key == 'rows_per_bed':
            if num != int(num) or not 1 <= num <= _MAX_ROWS_PER_BED:
                return None, ('layout.rows_per_bed must be a whole number '
                              'from 1 to %d' % _MAX_ROWS_PER_BED)
            out[key] = int(num)
            continue
        lo, hi = _RANGES[key]
        if not lo <= num <= hi:
            return None, 'layout.%s must be between %g and %g' % (key, lo, hi)
        if key == 'angle_deg':
            num = num % 180.0
        num = round(num, 1) % 180.0 if key == 'angle_deg' else round(num, 1)
        out[key] = int(num) if num == int(num) else num
    if ('bed_pitch_cm' in out) != ('rows_per_bed' in out):
        return None, 'layout: bed_pitch_cm and rows_per_bed must be given together'
    if 'bed_pitch_cm' in out:
        # Rows on a bed replace the row spacing; keeping both would store a
        # value nothing uses.
        out.pop('row_spacing_cm', None)
    return (out or None), None


def of(row):
    """Stored layout of a plot, or None. A damaged value reads as automatic."""
    raw = getattr(row, 'layout', None)
    if not raw:
        return None
    layout, err = clean(raw)
    return None if err else layout


def for_successor(layout, same_subject):
    """What a copied/succeeding plot inherits.

    Same crop: everything. Another crop: the place keeps its beds, direction and
    margin, while spacings belonged to the old crop and are dropped.
    """
    if not layout:
        return None
    if same_subject:
        return dict(layout)
    out = {k: v for k, v in layout.items()
           if k not in ('plant_spacing_cm', 'row_spacing_cm')}
    return out or None


def frame(row, layout=None):
    """Rectangle that rows are counted and drawn in, or None.

    -> {center: [lng, lat], angle_deg, length_m, width_m, + dimensions() keys}
    `angle_deg` is the row direction, counter-clockwise from east, in [0, 180);
    `length_m` is the extent along the rows and `width_m` across them. Without a
    stored angle this is the minimum rotated rectangle (rows along the long side).
    """
    dims = dimensions(row)
    if not dims:
        return None
    geom = geometry_of(row)
    projected = _to_local_m(geom)
    if projected is None:
        return None
    from shapely import affinity
    import warnings

    angle = (layout or {}).get('angle_deg')
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', category=RuntimeWarning)
        rect = projected.minimum_rotated_rectangle
    ring = getattr(rect, 'exterior', None)
    coords = list(ring.coords) if ring is not None else []
    if len(coords) < 4:
        return None
    out = dict(dims)
    if angle is None:
        a, b, c = coords[0], coords[1], coords[2]
        if math.dist(a, b) >= math.dist(b, c):
            dx, dy = b[0] - a[0], b[1] - a[1]
        else:
            dx, dy = c[0] - b[0], c[1] - b[1]
        deg = round(math.degrees(math.atan2(dy, dx)) % 180.0, 2) % 180.0
        cx, cy = rect.centroid.x, rect.centroid.y
    else:
        deg = float(angle) % 180.0
        minx, miny, maxx, maxy = affinity.rotate(
            projected, -deg, origin=(0, 0)).bounds
        out['length_m'] = round(maxx - minx, 1)
        out['width_m'] = round(maxy - miny, 1)
        rad = math.radians(deg)
        u, v = (minx + maxx) / 2.0, (miny + maxy) / 2.0
        cx = u * math.cos(rad) - v * math.sin(rad)
        cy = u * math.sin(rad) + v * math.cos(rad)
        # The box around a plot turned off its own axis is much larger than the
        # plot, so counting in it would multiply the plants. Rows are counted
        # across the box at the plot's mean row length instead (exact at 0 and 90).
        if out['width_m'] > 0:
            out['count_length_m'] = round(
                dims['width_m'] * dims['length_m'] / out['width_m'], 1)
    _to_m, from_m, _lat0 = local_frame(geom)
    lng, lat = from_m(cx, cy)
    out['center'] = [round(lng, 7), round(lat, 7)]
    out['angle_deg'] = deg
    return out


def count(dims, layout, default_spacing_cm=None):
    """Rows and plants of `layout` in `dims` -> `capacity_estimate` result, or None.

    Missing spacings fall back to `default_spacing_cm` (the mature width on the
    map); a row spacing missing on its own follows the plant spacing. None when
    there is no plant spacing to count with.
    """
    layout = layout or {}
    plant = layout.get('plant_spacing_cm', default_spacing_cm)
    if plant is None or not dims:
        return None
    bedded = 'bed_pitch_cm' in layout
    if 'count_length_m' in dims:
        dims = dict(dims, length_m=dims['count_length_m'])
    return capacity_estimate(
        dims,
        row_spacing_cm=None if bedded else layout.get('row_spacing_cm', plant),
        plant_spacing_cm=plant,
        edge_margin_cm=layout.get('margin_cm'),
        bed_pitch_cm=layout.get('bed_pitch_cm'),
        rows_per_bed=layout.get('rows_per_bed'))


def capacity(row, dims, spacing):
    """Capacity estimate for the AI plot tool.

    `spacing` is (row_spacing_cm, plant_spacing_cm, edge_margin_cm, bed_pitch_cm,
    rows_per_bed) as given by the caller. Numbers from the caller win. With none
    given, count with the layout a person stored on the plot, so the answer
    matches the map's 3D rows.
    """
    stored = of(row) if all(v is None for v in spacing) else None
    if not stored or 'plant_spacing_cm' not in stored:
        return capacity_estimate(dims, *spacing)
    cap = count(frame(row, stored), stored)
    if cap:
        cap.pop('ask_user', None)
        cap['count_basis'] = 'saved_layout'
        cap['basis'] = ("Counted with the planting layout saved on this plot. "
                        + cap['basis'])
    return cap
