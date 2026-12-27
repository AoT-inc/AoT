# coding=utf-8
"""`aot/space/plot_geometry.py` — 구획 기하·면적·치수·용량·소속.

면적과 치수는 실제 WGS84 좌표(35.8N 127.1E 근처)로 만들고, 위도·경도 1도 길이의 급수식으로 독립 계산한 값과 비교한다
(모듈은 평균 위도 등장방형 근사를 쓰므로 허용 오차 1 %).
"""
import json
import math
from types import SimpleNamespace

import pytest

from aot.space import plot_geometry as PG

LAT0, LNG0 = 35.8, 127.1


def _deg_lat_m(lat):
    p = math.radians(lat)
    return 111132.92 - 559.82 * math.cos(2 * p) + 1.175 * math.cos(4 * p)


def _deg_lng_m(lat):
    p = math.radians(lat)
    return 111412.84 * math.cos(p) - 93.5 * math.cos(3 * p) + 0.118 * math.cos(5 * p)


def _rect(w_m, h_m, lat=LAT0, lng=LNG0, rot_deg=0.0):
    """w×h m 직사각형을 (경도, 위도) 링으로 — 미터 평면에서 돌린 뒤 도로 환산."""
    c, s = math.cos(math.radians(rot_deg)), math.sin(math.radians(rot_deg))
    pts = [(0, 0), (w_m, 0), (w_m, h_m), (0, h_m), (0, 0)]
    out = []
    for x, y in pts:
        xr, yr = x * c - y * s, x * s + y * c
        out.append([lng + xr / _deg_lng_m(lat), lat + yr / _deg_lat_m(lat)])
    return out


def _poly(*rings):
    return {'type': 'Polygon', 'coordinates': list(rings)}


def _plot(geom):
    return SimpleNamespace(feature={'type': 'Feature', 'geometry': geom}, facility_uuid=None, bay_id=None)


class TestGeometryOf:
    def test_returns_geometry_of_feature_dict(self):
        g = _poly(_rect(10, 10))
        assert PG.geometry_of(_plot(g)) == g

    def test_parses_feature_stored_as_json_text(self):
        g = _poly(_rect(10, 10))
        row = SimpleNamespace(feature=json.dumps({'geometry': g}))
        assert PG.geometry_of(row) == g

    def test_broken_json_and_empty_coordinates_mean_no_geometry(self):
        assert PG.geometry_of(SimpleNamespace(feature='{oops')) == {}
        assert PG.geometry_of(SimpleNamespace(feature={'geometry': {'type': 'Polygon', 'coordinates': []}})) == {}
        assert PG.geometry_of(SimpleNamespace()) == {}

    def test_facility_plot_derives_geometry_from_its_bay(self, monkeypatch):
        got = {}
        monkeypatch.setattr(PG, 'facility_geometry',
                            lambda uid, bay_id=None, facilities=None: got.update(uid=uid, bay=bay_id) or {'type': 'X'})
        row = SimpleNamespace(feature=None, facility_uuid='F1', bay_id='b2')
        assert PG.geometry_of(row, facilities={}) == {'type': 'X'} and got == {'uid': 'F1', 'bay': 'b2'}

    def test_own_geometry_wins_over_facility(self, monkeypatch):
        monkeypatch.setattr(PG, 'facility_geometry', lambda *a, **k: pytest.fail('must not look up'))
        g = _poly(_rect(5, 5))
        row = SimpleNamespace(feature={'geometry': g}, facility_uuid='F1')
        assert PG.geometry_of(row) == g


class TestFacilityGeometry:
    BRIEF = {'geometry': {'type': 'Polygon', 'coordinates': [[1]]},
             'bay_geometries': {'b1': {'type': 'Polygon', 'coordinates': [[2]]}}}

    def test_bay_narrows_the_geometry(self, monkeypatch):
        monkeypatch.setattr(PG, 'facility_brief', lambda uid, facilities=None: self.BRIEF)
        assert PG.facility_geometry('F', 'b1') == self.BRIEF['bay_geometries']['b1']

    def test_unknown_bay_falls_back_to_envelope_not_empty(self, monkeypatch):
        monkeypatch.setattr(PG, 'facility_brief', lambda uid, facilities=None: self.BRIEF)
        assert PG.facility_geometry('F', 'zzz') == self.BRIEF['geometry']

    def test_missing_facility_is_empty(self, monkeypatch):
        monkeypatch.setattr(PG, 'facility_brief', lambda uid, facilities=None: {})
        assert PG.facility_geometry('F') == {}


class TestBayCapacities:
    def test_collects_bays_and_layout_spaces_with_clean_units(self):
        fac = SimpleNamespace(
            bays=[{'id': 'b1', 'capacity': {'unit': 'tray', 'total': 12}},
                  {'id': 'b2', 'capacity': {'unit': 'weird', 'total': '7.456'}},
                  {'id': 'b3', 'capacity': {'unit': 'bed', 'total': 0}},        # 0 은 '안 적음'
                  {'id': 'b4', 'capacity': {'unit': 'bed', 'total': 'many'}},
                  {'id': 'b5', 'capacity': 'x'},
                  {'capacity': {'unit': 'bed', 'total': 3}},                    # id 없음
                  'junk'],
            layout={'spaces': [{'id': 's1', 'capacity': {'unit': 'row', 'total': 4.0}}]})
        assert PG.bay_capacities(fac) == {'b1': {'unit': 'tray', 'total': 12},
                                          'b2': {'unit': 'bed', 'total': 7.46},
                                          's1': {'unit': 'row', 'total': 4}}

    def test_non_list_bays_and_non_dict_layout_are_tolerated(self):
        assert PG.bay_capacities(SimpleNamespace(bays=None, layout='x')) == {}
        assert PG.bay_capacities(SimpleNamespace(bays={'a': 1})) == {}


class TestAllocationView:
    @pytest.mark.parametrize('alloc', [None, {}, [], 'x'])
    def test_nothing_stored_is_none(self, alloc):
        assert PG.allocation_view(alloc, {'total': 12, 'unit': 'bed'}) is None

    def test_percent_is_derived_from_amount_over_total(self):
        got = PG.allocation_view({'amount': 4}, {'total': 12, 'unit': 'bed'})
        assert got == {'amount': 4, 'total': 12, 'unit': 'bed', 'percent': 33.3}

    def test_changing_total_changes_percent_without_touching_amount(self):
        assert PG.allocation_view({'amount': 4}, {'total': 10, 'unit': 'bed'})['percent'] == 40.0

    def test_stored_percent_is_kept_when_total_is_known_but_amount_is_not(self):
        got = PG.allocation_view({'percent': 33}, {'total': 12, 'unit': 'bed'})
        assert got['percent'] == 33 and got['total'] == 12

    def test_without_capacity_only_the_stored_values_come_back(self):
        assert PG.allocation_view({'percent': 33}, None) == {'percent': 33}
        assert PG.allocation_view({'percent': 33}, {'total': 0}) == {'percent': 33}

    def test_non_numeric_amount_does_not_crash(self):
        got = PG.allocation_view({'amount': 'abc'}, {'total': 12, 'unit': 'bed'})
        assert 'percent' not in got


class TestFacilityBrief:
    def test_empty_id_is_empty(self):
        assert PG.facility_brief(None) == {} and PG.facility_brief('') == {}

    def test_cache_hit_returns_cached_shape_without_lookup(self, monkeypatch):
        from aot.utils import timekit
        monkeypatch.setattr(timekit, '_db_row', lambda *a, **k: pytest.fail('cache must be used'))
        cache = {'F1': {'name': 'x'}, 'F2': None}
        assert PG.facility_brief('F1', facilities=cache) == {'name': 'x'}
        assert PG.facility_brief('F2', facilities=cache) == {}

    def test_unknown_facility_is_cached_as_empty(self, monkeypatch):
        from aot.utils import timekit
        monkeypatch.setattr(timekit, '_db_row', lambda model, **kw: None)     # 앱 컨텍스트 밖 → 읽기 사본 경로
        cache = {}
        assert PG.facility_brief('F9', facilities=cache) == {}
        assert cache == {'F9': {}}

    def test_bay_geometry_failure_falls_back_to_envelope_and_still_reports_capacity(self, monkeypatch, caplog):
        from aot.space import facility_bays
        from aot.utils import timekit
        fac = SimpleNamespace(unique_id='F1', name='1동', shape_uuid=None,
                              bays=[{'id': 'b1', 'capacity': {'unit': 'bed', 'total': 6}}], layout=None)
        monkeypatch.setattr(timekit, '_db_row', lambda model, **kw: fac)
        monkeypatch.setattr(facility_bays, 'spec_from_row', lambda row: (_ for _ in ()).throw(ValueError('bad spec')))
        brief = PG.facility_brief('F1')
        assert brief['name'] == '1동' and brief['geometry'] == {} and brief['bay_geometries'] == {}
        assert brief['bay_capacities'] == {'b1': {'unit': 'bed', 'total': 6}}
        assert brief['upper_bay_ids'] == []


class TestShapelyAndArea:
    def test_non_polygon_or_broken_geometry_is_none(self):
        assert PG._shapely(None) is None and PG._shapely({}) is None
        assert PG._shapely({'type': 'Point', 'coordinates': [1, 2]}) is None
        assert PG._shapely({'type': 'Polygon', 'coordinates': 'garbage'}) is None

    def test_hundred_metre_square_area(self):
        assert PG.area_m2(_plot(_poly(_rect(100, 100)))) == pytest.approx(10_000.0, rel=0.01)

    def test_hole_is_subtracted(self):
        # 100×100 에서 20×20 구멍: 9600 m²
        outer = _rect(100, 100)
        hole = _rect(20, 20, lat=LAT0 + 30 / _deg_lat_m(LAT0), lng=LNG0 + 30 / _deg_lng_m(LAT0))
        assert PG.area_m2(_plot(_poly(outer, hole))) == pytest.approx(9_600.0, rel=0.01)

    def test_multipolygon_adds_parts(self):
        multi = {'type': 'MultiPolygon', 'coordinates': [[_rect(100, 100)], [_rect(50, 50, lat=35.9)]]}
        assert PG.area_m2(_plot(multi)) == pytest.approx(12_500.0, rel=0.01)

    def test_geometry_collection_counts_only_polygons(self):
        from shapely.geometry import GeometryCollection, LineString, shape
        coll = GeometryCollection([shape(_poly(_rect(100, 100))), LineString([(127.1, 35.8), (127.2, 35.9)])])
        assert PG.shapely_area_m2(coll) == pytest.approx(10_000.0, rel=0.01)

    def test_empty_none_and_line_have_no_area(self):
        from shapely.geometry import LineString, Polygon
        assert PG.shapely_area_m2(None) == 0.0
        assert PG.shapely_area_m2(Polygon()) == 0.0
        assert PG.shapely_area_m2(LineString([(0, 0), (1, 1)])) == 0.0

    def test_hole_larger_than_shell_never_gives_negative_area(self):
        from shapely.geometry import Polygon
        shell = [(127.1, 35.8), (127.1004, 35.8), (127.1004, 35.8004), (127.1, 35.8004)]
        weird = Polygon(shell, [[(127.1, 35.8), (127.2, 35.8), (127.2, 35.9)]])   # 비정상 입력: 구멍이 더 큼
        assert PG.shapely_area_m2(weird) >= 0.0

    def test_no_geometry_row_has_zero_area(self):
        assert PG.area_m2(SimpleNamespace(feature=None)) == 0.0


class TestLocalFrame:
    def test_roundtrip_and_scale(self):
        g = _poly(_rect(100, 100))
        to_m, from_m, lat0 = PG.local_frame(g)
        assert lat0 == pytest.approx(LAT0, abs=0.001)
        x, y = to_m(127.1, 35.8)
        assert from_m(x, y) == pytest.approx((127.1, 35.8))
        # 위도 1도 ≈ 111.32 km (모듈의 단일 투영 정의), 경도 1도 ≈ 111.32 km × cos(lat0)
        assert to_m(0, 1)[1] == pytest.approx(111320.0)
        assert to_m(1, 0)[0] == pytest.approx(111320.0 * math.cos(math.radians(lat0)))

    @pytest.mark.parametrize('geom', [{}, {'type': 'Point', 'coordinates': [1, 2]},
                                     {'type': 'Polygon', 'coordinates': []},
                                     {'type': 'MultiPolygon', 'coordinates': [[]]}])
    def test_no_frame_without_polygon_ring(self, geom):
        assert PG.local_frame(geom) == (None, None, None)

    def test_mean_lat_of_multipolygon_uses_all_outer_rings(self):
        multi = {'type': 'MultiPolygon', 'coordinates': [[[[0, 10], [1, 10], [1, 10], [0, 10]]],
                                                       [[[0, 20], [1, 20], [1, 20], [0, 20]]]]}
        assert PG._mean_lat(multi) == pytest.approx(15.0)
        assert PG._mean_lat({'type': 'Point'}) is None


class TestDimensions:
    def test_rectangle_reports_short_side_as_width(self):
        d = PG.dimensions(_plot(_poly(_rect(120, 40))))
        assert d['width_m'] == pytest.approx(40.0, abs=0.6) and d['length_m'] == pytest.approx(120.0, abs=1.5)
        assert d['rect_fill_pct'] == pytest.approx(100.0, abs=1.5) and d['shape_note'] is None

    def test_tilted_rectangle_is_measured_on_its_own_sides_not_the_axes(self):
        d = PG.dimensions(_plot(_poly(_rect(100, 30, rot_deg=33.0))))
        assert d['width_m'] == pytest.approx(30.0, abs=0.6) and d['length_m'] == pytest.approx(100.0, abs=1.2)

    def test_width_times_length_matches_area_for_rectangle(self):
        row = _plot(_poly(_rect(80, 25, rot_deg=10.0)))
        d = PG.dimensions(row)
        assert d['width_m'] * d['length_m'] == pytest.approx(PG.area_m2(row), rel=0.02)

    def test_right_triangle_fills_half_the_rectangle_and_warns(self):
        r = _rect(100, 100)
        tri = _poly([r[0], r[1], r[2], r[0]])
        d = PG.dimensions(_plot(tri))
        assert d['rect_fill_pct'] == pytest.approx(50.0, abs=1.5)
        assert d['shape_note'] and 'not rectangular' in d['shape_note']

    def test_slightly_skewed_shape_does_not_warn(self):
        r = _rect(100, 100)
        slight = _poly([r[0], r[1], [r[2][0], r[2][1] - 0.00001], r[3], r[0]])
        assert PG.dimensions(_plot(slight))['shape_note'] is None

    @pytest.mark.parametrize('geom', [{}, {'type': 'Point', 'coordinates': [127.1, 35.8]}])
    def test_no_polygon_has_no_dimensions(self, geom):
        assert PG.dimensions(_plot(geom)) is None

    def test_zero_area_polygon_has_no_dimensions(self):
        flat = _poly([[127.1, 35.8], [127.101, 35.8], [127.102, 35.8], [127.1, 35.8]])
        assert PG.dimensions(_plot(flat)) is None


class TestCapacityEstimate:
    DIMS = {'width_m': 10.0, 'length_m': 30.0, 'shape_note': None}

    def test_flat_layout_counts_cells_and_asks_for_bed_layout(self):
        got = PG.capacity_estimate(self.DIMS, row_spacing_cm=50, plant_spacing_cm=30)
        # 폭 10 m ÷ 0.5 m = 20 줄, 길이 30 m ÷ 0.3 m = 100 그루
        assert (got['rows_possible'], got['plants_per_row'], got['total_plants']) == (20, 100, 2000)
        assert got['layout'] == 'flat' and 'ask_user' in got and 'No headland was subtracted' in got['basis']

    def test_bed_layout_counts_beds_times_rows_per_bed(self):
        got = PG.capacity_estimate(self.DIMS, plant_spacing_cm=30, bed_pitch_cm=160, rows_per_bed=2,
                                   edge_margin_cm=100)
        # 사용 폭 10−2 = 8 m ÷ 1.6 = 5 두둑 ×2줄, 사용 길이 28 m ÷ 0.3 = 93 그루
        assert (got['beds_possible'], got['rows_possible'], got['plants_per_row']) == (5, 10, 93)
        assert got['total_plants'] == 930 and got['layout'] == 'beds' and 'ask_user' not in got
        assert '100 cm was taken off each edge' in got['basis']

    def test_bed_wider_than_plot_says_no_bed_fits(self):
        got = PG.capacity_estimate({'width_m': 1.0, 'length_m': 30.0}, plant_spacing_cm=30,
                                   bed_pitch_cm=160, rows_per_bed=2)
        assert got['total_plants'] == 0 and 'not enough for one bed' in got['basis']

    def test_plot_shorter_than_one_plant_spacing_says_so(self):
        got = PG.capacity_estimate({'width_m': 10.0, 'length_m': 0.2}, plant_spacing_cm=30,
                                   bed_pitch_cm=160, rows_per_bed=2)
        assert got['total_plants'] == 0 and 'usable length' in got['basis']

    def test_missing_dims_gives_none_after_validation(self):
        assert PG.capacity_estimate(None, row_spacing_cm=50, plant_spacing_cm=30) is None
        with pytest.raises(ValueError):
            PG.capacity_estimate(None, plant_spacing_cm=30)           # 입력 오류는 치수가 없어도 먼저 알린다

    @pytest.mark.parametrize('rows', [0, 2.5, 'x', -1])
    def test_rows_per_bed_must_be_a_whole_positive_number(self, rows):
        with pytest.raises(ValueError):
            PG.capacity_estimate(self.DIMS, plant_spacing_cm=30, bed_pitch_cm=160, rows_per_bed=rows)

    def test_bed_pitch_and_rows_must_come_together(self):
        with pytest.raises(ValueError, match='together'):
            PG.capacity_estimate(self.DIMS, plant_spacing_cm=30, bed_pitch_cm=160)
        with pytest.raises(ValueError, match='together'):
            PG.capacity_estimate(self.DIMS, plant_spacing_cm=30, rows_per_bed=2)

    def test_shape_note_is_appended_to_basis(self):
        dims = dict(self.DIMS, shape_note='NOT RECT')
        assert PG.capacity_estimate(dims, 50, 30)['basis'].endswith('NOT RECT')


def _zone(uid, geom, label=None):
    props = {'label_name': label} if label else {}
    return SimpleNamespace(unique_id=uid, type='zone', feature={'geometry': geom, 'properties': props})


class TestZoneForPlot:
    def _containers(self):
        from shapely.geometry import shape
        big = _poly(_rect(300, 300, lng=LNG0 - 0.001, lat=LAT0 - 0.001))
        sA = SimpleNamespace(unique_id='site', type='site', feature={'geometry': big})
        zB = _zone('zB', _poly(_rect(100, 100)), 'b-동')
        zA = _zone('zA', _poly(_rect(100, 100, lng=LNG0 + 0.0005)), 'A-동')
        return [(sA, 'site', shape(big)), (zB, 'zone', shape(zB.feature['geometry'])),
                (zA, 'zone', shape(zA.feature['geometry']))]

    def test_chosen_zone_wins_when_still_on_the_map(self, monkeypatch):
        c = self._containers()
        monkeypatch.setattr(PG.device_membership, 'container_for_geometry',
                            lambda *a, **k: pytest.fail('chosen zone must short-circuit'))
        plot = SimpleNamespace(chosen_zone_uuid='zA', geo_id='m', feature=None)
        assert PG.zone_for_plot(plot, containers=c).unique_id == 'zA'

    def test_stale_choice_falls_back_to_spatial_containment(self, monkeypatch):
        c = self._containers()
        monkeypatch.setattr(PG.device_membership, 'container_for_geometry',
                            lambda geo_id, geom, containers=None: 'DERIVED')
        plot = SimpleNamespace(chosen_zone_uuid='gone', geo_id='m', feature=None)
        assert PG.zone_for_plot(plot, containers=c) == 'DERIVED'

    def test_choice_pointing_at_a_site_is_not_a_zone_choice(self):
        c = self._containers()
        assert PG.chosen_zone_of(SimpleNamespace(chosen_zone_uuid='site'), c) is None
        assert PG.chosen_zone_of(SimpleNamespace(chosen_zone_uuid=None), c) is None
        assert PG.chosen_zone_of(SimpleNamespace(), None) is None

    def test_loads_containers_when_not_given(self, monkeypatch):
        monkeypatch.setattr(PG.device_membership, 'load_containers', lambda geo_id: [])
        monkeypatch.setattr(PG.device_membership, 'container_for_geometry', lambda *a, **k: 'D')
        assert PG.zone_for_plot(SimpleNamespace(chosen_zone_uuid=None, geo_id='m', feature=None)) == 'D'

    def test_zone_choices_lists_zones_of_the_plots_site_sorted_by_label(self, monkeypatch):
        c = self._containers()
        from aot.utils import geo_hierarchy
        monkeypatch.setattr(geo_hierarchy, 'collapsed_zone_site_map', lambda: {})
        monkeypatch.setattr(PG.device_membership, 'container_for_geometry', lambda *a, **k: c[1][0])
        monkeypatch.setattr(PG.device_membership, 'site_for_geometry', lambda *a, **k: c[0][0])
        out = PG.zone_choices('m', _poly(_rect(10, 10)), containers=c)
        assert out['site'].unique_id == 'site'
        assert [z.unique_id for z in out['zones']] == ['zA', 'zB']       # 'A-동' < 'b-동' (대소문자 무시)
        assert out['derived'].unique_id == 'zB'

    def test_collapsed_zone_is_not_offered_and_site_derived_is_not_a_zone(self, monkeypatch):
        c = self._containers()
        from aot.utils import geo_hierarchy
        monkeypatch.setattr(geo_hierarchy, 'collapsed_zone_site_map', lambda: {'zA': 'site'})
        monkeypatch.setattr(PG.device_membership, 'container_for_geometry', lambda *a, **k: c[0][0])
        monkeypatch.setattr(PG.device_membership, 'site_for_geometry', lambda *a, **k: c[0][0])
        out = PG.zone_choices('m', _poly(_rect(10, 10)), containers=c)
        assert [z.unique_id for z in out['zones']] == ['zB'] and out['derived'] is None

    def test_outside_any_site_offers_only_zones_overlapping_the_plot(self, monkeypatch):
        c = self._containers()
        from aot.utils import geo_hierarchy
        monkeypatch.setattr(geo_hierarchy, 'collapsed_zone_site_map', lambda: {})
        monkeypatch.setattr(PG.device_membership, 'container_for_geometry', lambda *a, **k: None)
        monkeypatch.setattr(PG.device_membership, 'site_for_geometry', lambda *a, **k: None)
        overlapping = _poly(_rect(20, 20, lng=LNG0 + 0.0001, lat=LAT0 + 0.0001))   # zB 안쪽
        assert [z.unique_id for z in PG.zone_choices('m', overlapping, containers=c)['zones']] == ['zB']
        assert PG.zone_choices('m', None, containers=c)['zones'] == []

    def test_zone_choices_loads_containers_when_not_given(self, monkeypatch):
        from aot.utils import geo_hierarchy
        monkeypatch.setattr(geo_hierarchy, 'collapsed_zone_site_map', lambda: None)
        monkeypatch.setattr(PG.device_membership, 'load_containers', lambda m: [])
        monkeypatch.setattr(PG.device_membership, 'container_for_geometry', lambda *a, **k: None)
        monkeypatch.setattr(PG.device_membership, 'site_for_geometry', lambda *a, **k: None)
        assert PG.zone_choices('m', {'type': 'Polygon', 'coordinates': 'bad'}) == \
            {'site': None, 'zones': [], 'derived': None}

    def test_shape_label_prefers_label_name_then_name(self):
        sh = SimpleNamespace(feature={'properties': {'name': 'n'}})
        assert PG._shape_label(sh) == 'n'
        assert PG._shape_label(SimpleNamespace(feature={'properties': {'label_name': 'L', 'name': 'n'}})) == 'L'
        assert PG._shape_label(SimpleNamespace(feature=None)) == ''


class TestDeviceFilters:
    def _patch(self, monkeypatch, attr, ids):
        class Q:
            def with_entities(self, *a): return self
            def filter(self, *a): return self
            def all(self): return [(i,) for i in ids]
        fake = SimpleNamespace(query=Q(), unique_id=SimpleNamespace(in_=lambda v: ('in', list(v))))
        monkeypatch.setattr(PG, attr, fake)

    def test_empty_inputs_give_empty_sets_without_a_query(self):
        assert PG._only_sensor_ids(None) == set() and PG._only_output_ids([]) == set()

    def test_only_existing_rows_survive(self, monkeypatch):
        self._patch(monkeypatch, 'Input', ['i1'])
        self._patch(monkeypatch, 'Output', ['o1'])
        assert PG._only_sensor_ids({'i1', 'o1'}) == {'i1'}
        assert PG._only_output_ids({'i1', 'o1'}) == {'o1'}


class TestFacilitySensorIds:
    def _fac(self, fittings):
        return {'fittings': fittings}

    def _patch(self, monkeypatch, fac=None, err=None, live=None, bay_map=None):
        from aot.space import facility_bays, facility_io
        monkeypatch.setattr(facility_io.FacilityManager, 'get_facility', staticmethod(lambda uid: (fac, err)))
        monkeypatch.setattr(facility_bays, 'fitting_zone_map', lambda f, fits: bay_map or {})
        monkeypatch.setattr(PG, '_only_sensor_ids', lambda ids: set(ids) if live is None else set(live) & set(ids))

    def test_no_facility_id_or_load_error_is_empty(self, monkeypatch):
        assert PG.facility_sensor_ids(None) == {'in_bay': [], 'facility': []}
        self._patch(monkeypatch, fac=None, err='boom')
        assert PG.facility_sensor_ids('F') == {'in_bay': [], 'facility': []}

    def test_outdoor_and_non_sensor_fittings_are_excluded_and_unset_role_is_indoor(self, monkeypatch):
        fits = [{'id': 'a', 'kind': 'sensor', 'input_id': 'I1'},
                {'id': 'b', 'kind': 'sensor', 'input_id': 'I2', 'sensor_role': 'outdoor'},
                {'id': 'c', 'kind': 'fan', 'input_id': 'I3'},
                {'id': 'd', 'kind': 'sensor', 'input_id': None}]
        self._patch(monkeypatch, fac=self._fac(fits))
        assert PG.facility_sensor_ids('F') == {'in_bay': [], 'facility': ['I1']}

    def test_no_indoor_sensor_is_empty(self, monkeypatch):
        self._patch(monkeypatch, fac=self._fac([{'id': 'b', 'kind': 'sensor', 'input_id': 'I2',
                                                   'sensor_role': 'outdoor'}]))
        assert PG.facility_sensor_ids('F') == {'in_bay': [], 'facility': []}

    def test_bay_membership_and_dead_references(self, monkeypatch):
        fits = [{'id': 'a', 'kind': 'sensor', 'input_id': 'I1'},
                {'id': 'b', 'kind': 'sensor', 'input_id': 'I2'},
                {'id': 'c', 'kind': 'sensor', 'input_id': 'I9'}]       # I9 는 삭제된 입력
        self._patch(monkeypatch, fac=self._fac(fits), live=['I1', 'I2'], bay_map={'a': 'bay1', 'b': 'bay2', 'c': 'bay1'})
        assert PG.facility_sensor_ids('F', bay_id='bay1') == {'in_bay': ['I1'], 'facility': ['I1', 'I2']}
        # 시설 전체(다동 시설의 bay 없음)에서는 in_bay 가 비고 전체가 facility
        assert PG.facility_sensor_ids('F') == {'in_bay': [], 'facility': ['I1', 'I2']}
