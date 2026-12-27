# coding=utf-8
"""Coverage planner and MAVLink file adapters (aot/utils/field_path)."""
import json
import math

import pytest
from shapely.geometry import LineString, Polygon
from shapely.ops import transform

from aot.space.plot_geometry import local_frame
from aot.utils.field_path import adapters, planner


def _ring(lon0, lat0, pts_m):
    k = 111320.0
    kx = k * math.cos(math.radians(lat0))
    ring = [[lon0 + x / kx, lat0 + y / k] for x, y in pts_m]
    return ring + [ring[0]]


def _poly(pts_m, holes_m=(), lon0=127.0, lat0=35.8):
    return {'type': 'Polygon',
            'coordinates': [_ring(lon0, lat0, pts_m)]
            + [_ring(lon0, lat0, h) for h in holes_m]}


RECT = [(0, 0), (100, 0), (100, 60), (0, 60)]
HOLE = [(42, 22), (58, 22), (58, 38), (42, 38)]
U_SHAPE = [(0, 0), (120, 0), (120, 100), (80, 100), (80, 30), (40, 30),
           (40, 100), (0, 100)]


def _plan(geom, exclusions=(), **kw):
    raw = {'work_width_m': 6, 'margin_m': 3, 'altitude_m': 15}
    raw.update(kw)
    return planner.plan_coverage(geom, planner.parse_params(raw), exclusions)


def _assert_clear(path, geom, obstacles=(), margin=3):
    """Every flown line keeps `margin` from the plot edge and from obstacles."""
    to_m, _from_m, _ = local_frame(geom)
    plot = transform(to_m, Polygon(geom['coordinates'][0],
                                   geom['coordinates'][1:]))
    obs = [transform(to_m, Polygon(o['coordinates'][0])) for o in obstacles]
    assert path['segments']
    for seg in path['segments']:
        line = transform(to_m, LineString(seg['line']))
        assert plot.covers(line)
        assert line.distance(plot.boundary) > margin - 0.15
        for o in obs:
            assert line.distance(o) > margin - 0.15


def test_rectangle_is_a_zigzag_along_the_long_side():
    path = _plan(_poly(RECT))
    assert not planner.is_blocked(path)
    st = path['stats']
    assert min(st['angle_deg'], 180 - st['angle_deg']) < 1
    assert 10 <= st['swaths'] <= 11
    assert st['covered_ratio'] > 0.93
    _assert_clear(path, _poly(RECT))


@pytest.mark.parametrize('lon0,lat0', [(127.0, 35.8), (-58.4, -34.6),
                                       (10.0, 60.0), (36.8, 0.2)])
def test_same_field_anywhere_on_earth(lon0, lat0):
    path = _plan(_poly(RECT, lon0=lon0, lat0=lat0))
    assert not planner.is_blocked(path)
    assert path['stats']['covered_ratio'] > 0.9


def test_angle_can_be_forced():
    path = _plan(_poly(RECT), angle_deg=90)
    assert path['stats']['angle_deg'] == 90
    assert path['stats']['swaths'] >= 16


def test_hole_is_flown_around():
    geom = _poly(RECT, holes_m=[HOLE])
    path = _plan(geom)
    assert not planner.is_blocked(path)
    _assert_clear(path, geom)
    assert len(path['area']['exclusions']) == 1


def test_drawn_exclusion_is_flown_around():
    geom, ex = _poly(RECT), _poly(HOLE)
    path = _plan(geom, [ex])
    assert not planner.is_blocked(path)
    _assert_clear(path, geom, [ex])


@pytest.mark.parametrize('angle', [0, 37, 90, 141])
def test_concave_field_transits_stay_inside(angle):
    geom = _poly(U_SHAPE)
    path = _plan(geom, angle_deg=angle)
    assert not planner.is_blocked(path)
    _assert_clear(path, geom)


def test_margin_larger_than_field_blocks():
    path = _plan(_poly(RECT), margin_m=40)
    assert [c['code'] for c in path['checks']] == ['no_area']


def test_exclusion_cutting_the_field_in_two_blocks():
    wall = _poly([(45, -10), (55, -10), (55, 70), (45, 70)])
    path = _plan(_poly(RECT), [wall])
    assert [c['code'] for c in path['checks']] == ['disconnected']


def test_two_part_plot_blocks():
    geom = {'type': 'MultiPolygon', 'coordinates': [
        _poly(RECT)['coordinates'], _poly(RECT, lon0=127.1)['coordinates']]}
    assert _plan(geom)['checks'][0]['code'] == 'multiple_parts'


def test_self_intersecting_plot_blocks():
    bowtie = _poly([(0, 0), (100, 60), (100, 0), (0, 60)])
    assert _plan(bowtie)['checks'][0]['code'] == 'invalid_geometry'


def test_bad_exclusion_blocks_instead_of_being_ignored():
    path = _plan(_poly(RECT), [{'type': 'Point', 'coordinates': [127, 35.8]}])
    assert path['checks'][0]['code'] == 'invalid_exclusion'
    assert not path['segments']


def test_independent_check_catches_a_leaving_path(monkeypatch):
    monkeypatch.setattr(planner._Router, 'route',
                        lambda self, a, b: [tuple(a), (-500.0, -500.0), tuple(b)])
    path = _plan(_poly(RECT))
    assert [c['code'] for c in path['checks']] == ['outside_fence']


@pytest.mark.parametrize('field,value', [
    ('work_width_m', None), ('work_width_m', 'nan'), ('work_width_m', 0),
    ('margin_m', 0), ('margin_m', -3), ('overlap_m', 5.9), ('angle_deg', 500),
    ('altitude_m', 0), ('speed_mps', 'fast'),
])
def test_bad_params_are_refused(field, value):
    raw = {'work_width_m': 6, field: value}
    with pytest.raises(planner.ParamError) as err:
        planner.parse_params(raw)
    assert err.value.field == field


def test_geometry_hash_changes_when_the_plot_is_redrawn():
    assert (planner.geometry_hash(_poly(RECT))
            != planner.geometry_hash(_poly(U_SHAPE)))


def test_qgc_plan_has_mission_and_fences():
    path = _plan(_poly(RECT), [_poly(HOLE)])
    doc = json.loads(adapters.to_qgc_plan(path))
    items = doc['mission']['items']
    assert len(items) == path['stats']['waypoints'] + 1   # + speed command
    assert {i['command'] for i in items[1:]} == {16}
    lat, lon, alt = items[1]['params'][4:]
    assert 35 < lat < 36 and 126 < lon < 128 and alt == 15
    fences = doc['geoFence']['polygons']
    assert [f['inclusion'] for f in fences] == [True, False]
    assert len(fences[0]['polygon']) == 4          # open ring
    assert 35 < fences[0]['polygon'][0][0] < 36    # [lat, lon]


def test_wpl110_rows():
    path = _plan(_poly(RECT))
    lines = adapters.to_wpl110(path).decode().splitlines()
    assert lines[0] == 'QGC WPL 110'
    rows = [ln.split('\t') for ln in lines[1:]]
    assert all(len(r) == 12 for r in rows)
    assert len(rows) == path['stats']['waypoints'] + 2   # + home, speed
    assert [int(r[0]) for r in rows] == list(range(len(rows)))


@pytest.mark.parametrize('fmt', sorted(adapters.FORMATS))
def test_export_needs_altitude(fmt):
    path = _plan(_poly(RECT), altitude_m=None)
    with pytest.raises(adapters.ExportError) as err:
        adapters.FORMATS[fmt][0](path)
    assert err.value.code == 'no_altitude'


@pytest.mark.parametrize('fmt', sorted(adapters.FORMATS))
def test_blocked_path_is_not_exported(fmt):
    path = _plan(_poly(RECT), margin_m=40)
    with pytest.raises(adapters.ExportError):
        adapters.FORMATS[fmt][0](path)


# ── regressions from the safety review ───────────────────────────────────────

def _worst_clearance_with_corner_cut(path, geom, obstacles=(), cut=2.0):
    """Closest approach (m) to the plot edge, holes or obstacles, assuming the
    vehicle may cut every corner by up to `cut` m along both legs.

    Deliberately shares nothing with the planner but the projection.
    """
    to_m, _from_m, _ = local_frame(geom)
    plot = transform(to_m, Polygon(geom['coordinates'][0],
                                   geom['coordinates'][1:]))
    obs = [transform(to_m, Polygon(o['coordinates'][0])) for o in obstacles]
    pts = [to_m(*p) for p in planner.waypoints(path)]

    def clearance(shape_):
        if not plot.covers(shape_):
            return -1.0
        return min([shape_.distance(plot.boundary)]
                   + [shape_.distance(o) for o in obs])

    def along(a, b):
        d = math.dist(a, b)
        t = min(cut, d) / d if d else 0
        return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)

    worst = min(clearance(LineString([a, b])) for a, b in zip(pts, pts[1:]))
    for before, v, after in zip(pts, pts[1:], pts[2:]):
        tri = Polygon([v, along(v, before), along(v, after)])
        shape_ = tri if tri.area > 1e-9 else LineString(
            [along(v, before), v, along(v, after)])
        worst = min(worst, clearance(shape_))
    return worst


@pytest.mark.parametrize('angle', [0, 20, 37, 65, 90, 141])
@pytest.mark.parametrize('case', ['exclusion', 'hole', 'reflex'])
def test_corner_cutting_keeps_the_margin(case, angle):
    obstacles = ()
    if case == 'exclusion':
        geom, obstacles = _poly(RECT), (_poly(HOLE),)
    elif case == 'hole':
        geom = _poly(RECT, holes_m=[HOLE])
    else:
        geom = _poly(U_SHAPE)
    path = _plan(geom, list(obstacles), angle_deg=angle)
    assert not planner.is_blocked(path), path['checks']
    assert _worst_clearance_with_corner_cut(path, geom, obstacles) > 3 - 0.1


def test_validator_judges_the_rounded_corner_not_just_the_legs():
    """Both paths keep 3 m as straight lines; only the wide one survives a cut."""
    plot = Polygon([(0, 0), (100, 0), (100, 60), (0, 60)])
    obstacle = [Polygon(HOLE)]
    hugging = [(30, 19), (61, 19), (61, 50)]
    wide = [(30, 17), (63, 17), (63, 50)]
    for a, b in zip(hugging, hugging[1:]):
        assert LineString([a, b]).distance(obstacle[0]) >= 3
    assert planner._path_is_unsafe(hugging, plot, obstacle, 3)
    assert not planner._path_is_unsafe(wide, plot, obstacle, 3)


def test_a_path_the_validator_rejects_is_blocked(monkeypatch):
    monkeypatch.setattr(planner, '_path_is_unsafe', lambda *_a: True)
    path = _plan(_poly(RECT))
    assert [c['code'] for c in path['checks']] == ['outside_fence']
    assert not path['segments']


def test_margin_below_two_metres_is_refused():
    with pytest.raises(planner.ParamError):
        planner.parse_params({'work_width_m': 6, 'margin_m': 1.5})


def test_antimeridian_plot_blocks():
    geom = {'type': 'Polygon', 'coordinates': [[
        [179.9995, -16.8], [-179.9995, -16.8], [-179.9995, -16.799],
        [179.9995, -16.799], [179.9995, -16.8]]]}
    assert [c['code'] for c in _plan(geom)['checks']] == ['antimeridian']


def test_vertex_flood_is_refused_before_any_geometry_work(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError('geometry was built for an oversized request')

    monkeypatch.setattr(planner, 'to_shape', boom)
    big = {'type': 'Polygon', 'coordinates': [[[127.0, 35.8]] * 5000]}
    path = _plan(_poly(RECT), [big])
    assert [c['code'] for c in path['checks']] == ['too_complex']


def test_time_budget_blocks(monkeypatch):
    monkeypatch.setattr(planner, 'TIME_BUDGET_S', -1.0)
    path = _plan(_poly(RECT, holes_m=[HOLE]), angle_deg=0)
    assert [c['code'] for c in path['checks']] == ['too_slow']


def test_spray_band_over_a_no_fly_area_is_reported():
    big = [(0, 0), (140, 0), (140, 110), (0, 110)]
    mid = [(60, 45), (80, 45), (80, 65), (60, 65)]
    path = _plan(_poly(big), [_poly(mid)], work_width_m=20, angle_deg=30)
    codes = {c['code'] for c in path['checks']}
    assert 'spray_in_no_fly' in codes
    assert 'spray_outside' in codes


@pytest.mark.parametrize('angle', [0, 20, 37, 65, 90, 141])
@pytest.mark.parametrize('case', ['plain', 'exclusion', 'hole', 'reflex'])
def test_path_ends_where_it_starts_without_crossing_anything(case, angle):
    geom, obstacles = _poly(RECT), ()
    if case == 'exclusion':
        obstacles = (_poly(HOLE),)
    elif case == 'hole':
        geom = _poly(RECT, holes_m=[HOLE])
    elif case == 'reflex':
        geom = _poly(U_SHAPE)
    path = _plan(geom, list(obstacles), angle_deg=angle)
    assert not planner.is_blocked(path), path['checks']
    pts = planner.waypoints(path)
    assert pts[-1] == pts[0]
    assert not path['segments'][-1]['work_on']
    _assert_clear(path, geom, obstacles)


def test_return_leg_goes_around_when_the_straight_way_home_is_blocked():
    geom = _poly(U_SHAPE)
    plot = Polygon(geom['coordinates'][0])
    detours = 0
    for angle in range(0, 180, 15):
        path = _plan(geom, angle_deg=angle)
        if planner.is_blocked(path):
            continue
        pts = planner.waypoints(path)
        last = path['segments'][-1]
        if not plot.covers(LineString([last['line'][0], pts[0]])):
            detours += 1
            assert len(last['line']) > 2
            _assert_clear(path, geom)
    assert detours, 'no angle exercised a blocked straight return'


def test_flight_time_of_one_long_leg_includes_speeding_up_and_stopping():
    # 100 m at 5 m/s with 3 m/s2: 20 s of cruising plus 5/3 s of ramps.
    assert planner._flight_seconds([(0, 0), (100, 0)], 5) == pytest.approx(21.67, abs=0.01)


def test_flight_time_charges_for_turns():
    straight = [(0, 0), (50, 0), (100, 0)]
    bent = [(0, 0), (50, 0), (50, 50)]
    assert planner._flight_seconds(straight, 5) == pytest.approx(21.67, abs=0.01)
    assert planner._flight_seconds(bent, 5) > planner._flight_seconds(straight, 5) + 2


def test_estimated_duration_is_longer_than_length_over_speed():
    st = _plan(_poly(RECT), speed_mps=8)['stats']
    assert st['est_duration_s'] > st['length_m'] / 8 * 1.15


@pytest.mark.parametrize('angle', [0, 37, 90])
def test_playback_matches_the_path_and_the_estimate(angle):
    path = _plan(_poly(RECT), [_poly(HOLE)], angle_deg=angle)
    pb = path['playback']
    assert pb['points'] == planner.waypoints(path)
    assert len(pb['legs']) == len(pb['points']) - 1
    total = sum(leg['wait'] + leg['s'] for leg in pb['legs'])
    assert total == pytest.approx(path['stats']['est_duration_s'], abs=1.5)
    assert sum(leg['work'] for leg in pb['legs']) == path['stats']['swaths']
    assert not pb['legs'][-1]['work']


def test_qgc_plan_commands_the_speed():
    path = _plan(_poly(RECT), speed_mps=3.5)
    items = json.loads(adapters.to_qgc_plan(path))['mission']['items']
    assert items[0]['command'] == 178
    assert items[0]['params'][:3] == [1, 3.5, -1]
    assert [i['doJumpId'] for i in items] == list(range(1, len(items) + 1))


def test_wpl110_commands_the_speed():
    path = _plan(_poly(RECT), speed_mps=3.5)
    row = adapters.to_wpl110(path).decode().splitlines()[2].split('\t')
    assert row[:7] == ['1', '0', '2', '178', '1', '3.50', '-1']
