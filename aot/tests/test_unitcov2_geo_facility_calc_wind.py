# coding=utf-8
"""`aot/space/facility_calc.py` (면적·둘레·장치 합계·개구부) 와 `aot/space/facility_wind.py` (풍압 환기).

기하는 실제 WGS84 좌표(35.8N 127.1E 근처 100 m 정사각형)로, 독립 계산(WGS84 위도·경도 1도 길이 급수식)과 비교한다.
풍압 모델은 Q = Cd·A·V·√|Cp| 와 교차환기량 = min(유입, 유출)(보존) 을 직접 계산해 맞춘다.
"""
import math

import pytest

from aot.space import facility_calc as FC
from aot.space import facility_wind as FW

LAT0, LNG0 = 35.8, 127.1


def _deg_lat_m(lat):
    """WGS84 에서 위도 1도의 길이(m) — 표준 급수식(Snyder/NGA)."""
    p = math.radians(lat)
    return 111132.92 - 559.82 * math.cos(2 * p) + 1.175 * math.cos(4 * p)


def _deg_lng_m(lat):
    p = math.radians(lat)
    return 111412.84 * math.cos(p) - 93.5 * math.cos(3 * p) + 0.118 * math.cos(5 * p)


def _square(side_m, lat=LAT0, lng=LNG0):
    dy = side_m / _deg_lat_m(lat)
    dx = side_m / _deg_lng_m(lat)
    return [[lng, lat], [lng + dx, lat], [lng + dx, lat + dy], [lng, lat + dy], [lng, lat]]


class TestPolygonMeasures:
    # 허용 오차: facility_calc 는 위도 1도=111320 m 로 근사한다(WGS84 실제 110.95 km) → 최대 약 0.5 %. 1 % 로 둔다.
    def test_hundred_metre_square_area_matches_wgs84_reference(self):
        geom = {'type': 'Polygon', 'coordinates': [_square(100.0)]}
        assert FC.polygon_area_m2(geom) == pytest.approx(10_000.0, rel=0.01)

    def test_perimeter_of_square(self):
        geom = {'type': 'Polygon', 'coordinates': [_square(100.0)]}
        assert FC.polygon_perimeter_m(geom) == pytest.approx(400.0, rel=0.01)

    def test_area_is_independent_of_ring_direction(self):
        ring = _square(50.0)
        cw = {'type': 'Polygon', 'coordinates': [ring[::-1]]}
        ccw = {'type': 'Polygon', 'coordinates': [ring]}
        assert FC.polygon_area_m2(cw) == pytest.approx(FC.polygon_area_m2(ccw))

    def test_multipolygon_sums_parts_and_skips_empty_parts(self):
        multi = {'type': 'MultiPolygon', 'coordinates': [[_square(100.0)], [], [_square(50.0, lat=35.9)]]}
        assert FC.polygon_area_m2(multi) == pytest.approx(10_000.0 + 2_500.0, rel=0.01)
        assert FC.polygon_perimeter_m(multi) == pytest.approx(400.0 + 200.0, rel=0.01)

    def test_hole_is_ignored_only_outer_ring_counts(self):
        geom = {'type': 'Polygon', 'coordinates': [_square(100.0), _square(20.0)]}
        assert FC.polygon_area_m2(geom) == pytest.approx(10_000.0, rel=0.01)

    @pytest.mark.parametrize('geom', [None, {}, {'type': 'Point', 'coordinates': [1, 2]},
                                     {'type': 'Polygon', 'coordinates': []},
                                     {'type': 'MultiPolygon', 'coordinates': []}])
    def test_degenerate_geometry_is_zero(self, geom):
        assert FC.polygon_area_m2(geom) == 0.0
        assert FC.polygon_perimeter_m(geom) == 0.0

    def test_ring_with_fewer_than_three_points_has_no_area_and_one_point_no_perimeter(self):
        assert FC._ring_area_m2([[127.1, 35.8], [127.2, 35.8]]) == 0.0
        assert FC._ring_perimeter_m([[127.1, 35.8]]) == 0.0

    def test_east_west_metre_shrinks_with_latitude(self):
        # 같은 경도폭의 띠는 고위도일수록 좁다: 넓이비 ≈ cos(lat) 비
        def band(lat):
            return {'type': 'Polygon', 'coordinates': [[[127.0, lat], [127.001, lat], [127.001, lat + 0.001],
                                                        [127.0, lat + 0.001], [127.0, lat]]]}
        ratio = FC.polygon_area_m2(band(60.0)) / FC.polygon_area_m2(band(0.0))
        assert ratio == pytest.approx(math.cos(math.radians(60.0)), rel=0.01)


class TestAggregateActuators:
    def test_list_form_sums_capacities_with_default_fan_flow(self):
        out = FC._aggregate_actuators([
            {'kind': 'exhaust_fan', 'specs': {'airflow_cmh': 3000}},
            {'kind': 'exhaust_fan'},                                   # 용량 모름 → 표준 5000
            {'kind': 'circulation_fan', 'specs': {'airflow_cmh': 1000}},
            {'kind': 'circulation_fan', 'specs': None},
            {'kind': 'heater', 'specs': {'capacity_kw': 10}},
            {'kind': 'heater'},
            {'kind': 'cooler', 'specs': {'capacity_kw': 4}},
            {'kind': 'heat_pump', 'specs': {'capacity_kw': 6}},
            {'kind': 'other'}])
        assert out['exhaust_cmh'] == 8000.0 and out['circulation_cmh'] == 6000.0
        assert out['heating_kw'] == 10.0 and out['cooling_kw'] == 10.0
        assert out['counts'] == {'exhaust_fan': 2, 'circulation_fan': 2, 'heater': 2, 'cooler': 1,
                                 'heat_pump': 1, 'other': 1}

    def test_legacy_dict_counts_only_mapped_slots(self):
        out = FC._aggregate_actuators({'exhaust_fan': 'u1', 'circulation_fan': 'u2', 'heater': None, 'x': 'u3'})
        assert out['exhaust_cmh'] == FC.ASSUMPTIONS['fan_default_m3h']
        assert out['circulation_cmh'] == FC.ASSUMPTIONS['fan_default_m3h']
        assert out['counts'] == {'exhaust_fan': 1, 'circulation_fan': 1, 'x': 1}

    @pytest.mark.parametrize('value', [None, 'garbage', 5])
    def test_unknown_shapes_give_empty_totals(self, value):
        out = FC._aggregate_actuators(value)
        assert out['counts'] == {} and out['exhaust_cmh'] == 0.0


def _spec(layers=2, roof=True, inner_independent=True, curtain=True, bays=2):
    inner = {'cover_material': 'non_woven_fabric', 'air_gap_m': 0.5,
             'side_vent': {'enabled': True, 'control_mode': 'independent' if inner_independent else 'synced'},
             'roof_vent': {'enabled': True, 'control_mode': 'independent' if inner_independent else 'synced'}}
    return {'structure': 'single', 'bay_count': bays,
            'geometry_3d': {'span_width_m': 7, 'eave_height_m': 2, 'ridge_height_m': 4, 'length_m': 30,
                            'roof_type': 'arch'},
            'envelope': {'layer_count': layers,
                         'outer': {'cover_material': 'vinyl_double', 'side_vent': {'enabled': True},
                                   'roof_vent': {'enabled': roof}},
                         'inner': inner if layers == 2 else None,
                         'curtain': {'thermal': curtain, 'shade': False}},
            'actuators': []}


class TestComputeCapacityVents:
    def test_independent_inner_vents_and_outer_roof_vents_add_openings(self):
        r = FC.compute_capacity(_spec())
        ids = [o['id'] for o in r['vent_openings']]
        assert ids == ['env_side_vent_outer_left_single', 'env_side_vent_outer_right_single',
                       'env_roof_vent_outer_b0', 'env_roof_vent_outer_b1',
                       'env_inner_side_vent_west', 'env_inner_side_vent_east', 'env_inner_roof_vent']
        # 천창: 길이 30 m × 폭 0.8 m = 24 m² (칸마다)
        roofs = [o for o in r['vent_openings'] if o['id'].startswith('env_roof_vent_outer')]
        assert [o['area_m2'] for o in roofs] == [24.0, 24.0]
        # 안쪽 측창: 30 m × 0.8(길이비) × 1.2 m = 28.8 m²
        inner = {o['id']: o['area_m2'] for o in r['vent_openings']}
        assert inner['env_inner_side_vent_west'] == 28.8 and inner['env_inner_roof_vent'] == 24.0
        assert r['vent_open_source'] == 'envelope'
        assert r['vent_open_m2'] == pytest.approx(sum(o['area_m2'] for o in r['vent_openings']), abs=0.01)

    def test_synced_inner_vents_add_no_extra_openings(self):
        r = FC.compute_capacity(_spec(inner_independent=False, roof=False))
        assert [o['id'] for o in r['vent_openings']] == ['env_side_vent_outer_left_single',
                                                          'env_side_vent_outer_right_single']

    def test_ceiling_curtain_cuts_heating_load_by_a_quarter(self):
        # 난방부하 = 외피면적 × U × ΔT(20 K) ÷ 1000, 천장 커튼 한 겹은 U 를 25 % 낮춘다
        plain = FC.compute_capacity(_spec(curtain=False))
        curtained = FC.compute_capacity(_spec(curtain=True))
        assert plain['heating_kw'] == pytest.approx(
            plain['envelope_m2'] * plain['u_effective'] * 20 / 1000, abs=0.01)
        assert curtained['heating_kw'] == pytest.approx(plain['heating_kw'] * 0.75, rel=0.001)

    def test_nameplate_capacity_comes_from_actuator_specs(self):
        spec = _spec(layers=1, roof=False)
        spec['actuators'] = [{'kind': 'heater', 'specs': {'capacity_kw': 12}},
                             {'kind': 'heat_pump', 'specs': {'capacity_kw': 5}}]
        r = FC.compute_capacity(spec)
        assert r['nameplate_heating_kw'] == 12.0 and r['nameplate_cooling_kw'] == 5.0

    def test_footprint_polygon_replaces_estimated_floor_area(self):
        spec = _spec(layers=1, roof=False)
        spec['outer_geometry'] = {'type': 'Polygon', 'coordinates': [_square(20.0)]}
        assert FC.compute_capacity(spec)['floor_m2'] == pytest.approx(400.0, rel=0.012)


class TestWorldNormals:
    @pytest.mark.parametrize('face,expect', [('north', (0, 1)), ('south', (0, -1)),
                                             ('east', (1, 0)), ('west', (-1, 0))])
    def test_face_normals_at_zero_orientation(self, face, expect):
        got = FW._world_normal(face, 0.0)
        assert got == pytest.approx(expect, abs=1e-9)

    def test_rotating_facility_ninety_degrees_turns_north_wall_to_west(self):
        # 지도 규약: 방위각이 늘면 시설 +X 가 동→북으로 돈다(반시계) → 북벽 (0,1) → (-1,0)
        assert FW._world_normal('north', 90.0) == pytest.approx((-1.0, 0.0), abs=1e-9)
        assert FW._world_normal('east', 90.0) == pytest.approx((0.0, 1.0), abs=1e-9)

    @pytest.mark.parametrize('face', [None, '', 'roof', 'up'])
    def test_non_wall_faces_have_no_normal(self, face):
        assert FW._world_normal(face, 30.0) is None

    def test_model_plus_z_is_south(self):
        assert FW._world_normal_from_sn([0, 0, 1], 0.0) == pytest.approx((0.0, -1.0), abs=1e-9)
        assert FW._world_normal_from_sn([1, 0, 0], 0.0) == pytest.approx((1.0, 0.0), abs=1e-9)

    @pytest.mark.parametrize('sn', [None, [1, 0], 'abc', [0, 1, 0], [1e-9, 5, 1e-9]])
    def test_vertical_or_malformed_normal_has_none(self, sn):
        assert FW._world_normal_from_sn(sn, 0.0) is None

    def test_side_normal_prefers_surface_normal_then_face_label(self):
        assert FW._side_world_normal({'surface_normal': [1, 0, 0], 'face': 'west'}, 0.0) == \
            pytest.approx((1.0, 0.0))
        assert FW._side_world_normal({'surface_normal': [0, 1, 0], 'face': 'west'}, 0.0) == \
            pytest.approx((-1.0, 0.0))                       # 수평 성분 없음 → 면 이름으로 폴백
        assert FW._side_world_normal({'surface_normal': ['x', 0, 0], 'face': 'north'}, 0.0) == \
            pytest.approx((0.0, 1.0))                        # 숫자가 아니면 폴백
        assert FW._side_world_normal({}, 0.0) is None

    def test_wind_from_vector_follows_meteorological_convention(self):
        assert FW._wind_from_vector(0) == pytest.approx((0.0, 1.0), abs=1e-12)
        assert FW._wind_from_vector(90) == pytest.approx((1.0, 0.0), abs=1e-12)
        assert FW._wind_from_vector(270) == pytest.approx((-1.0, 0.0), abs=1e-12)

    @pytest.mark.parametrize('n,label', [((0, 1), 'north'), ((0, -1), 'south'), ((1, 0), 'east'),
                                        ((-1, 0), 'west'), ((0.6, 0.8), 'north'), ((-0.8, -0.6), 'west')])
    def test_label_world_face(self, n, label):
        assert FW._label_world_face(n) == label


V = 4.0     # m/s
A = 10.0    # m²


class TestNaturalVentilation:
    def _one(self, face, wind_dir, **kw):
        return FW.compute_natural_ventilation([{'id': 'w', 'face': face, 'area_m2': A, 'actuator_id': 'a1'}],
                                              V, wind_dir, **kw)

    def test_windward_wall_flow_matches_orifice_formula(self):
        out = self._one('north', 0.0)                       # 북풍이 북벽을 정면으로 때린다
        o = out['openings'][0]
        expected = FW.Cd * A * V * math.sqrt(FW.Cp_WINDWARD) * 3600
        assert o['direction'] == 'in' and o['cp'] == pytest.approx(0.6, abs=1e-3)
        assert o['flow_m3h'] == pytest.approx(expected, abs=0.1)
        assert o['world_face'] == 'north' and o['actuator_id'] == 'a1'

    def test_leeward_wall_has_negative_pressure_and_outflow(self):
        o = self._one('south', 0.0)['openings'][0]
        expected = FW.Cd * A * V * math.sqrt(FW.Cp_LEEWARD) * 3600
        assert o['direction'] == 'out' and o['cp'] == pytest.approx(-0.3, abs=1e-3)
        assert o['flow_m3h'] == pytest.approx(expected, abs=0.1)

    def test_wall_parallel_to_wind_is_calm(self):
        o = self._one('east', 0.0)['openings'][0]
        assert o['direction'] == 'calm' and o['cp'] == 0.0 and o['flow_m3h'] == 0.0

    def test_cross_ventilation_is_the_smaller_of_inflow_and_outflow(self):
        openings = [{'id': 'n', 'face': 'north', 'area_m2': A}, {'id': 's', 'face': 'south', 'area_m2': A}]
        out = FW.compute_natural_ventilation(openings, V, 0.0, volume_m3=1000.0)
        inflow, outflow = out['inflow_m3h'], out['outflow_m3h']
        assert inflow > outflow > 0                           # 풍상 0.6 > 풍하 0.3
        assert out['effective_ach'] == pytest.approx(min(inflow, outflow) / 1000.0, abs=0.01)

    def test_single_sided_opening_gives_no_cross_ventilation(self):
        assert self._one('north', 0.0)['effective_ach'] == 0.0

    def test_zero_volume_gives_zero_ach_not_a_crash(self):
        openings = [{'face': 'north', 'area_m2': A}, {'face': 'south', 'area_m2': A}]
        assert FW.compute_natural_ventilation(openings, V, 0.0, volume_m3=0)['effective_ach'] == 0.0

    def test_opening_percentage_scales_area_linearly_and_is_clamped(self):
        half = self._one('north', 0.0, opening_pct=50)['openings'][0]
        full = self._one('north', 0.0, opening_pct=100)['openings'][0]
        over = self._one('north', 0.0, opening_pct=250)['openings'][0]
        assert half['area_m2'] == pytest.approx(full['area_m2'] / 2)
        assert half['flow_m3h'] == pytest.approx(full['flow_m3h'] / 2, rel=0.01)
        assert over['area_m2'] == full['area_m2']

    def test_closed_or_zero_area_opening_is_calm_with_null_record(self):
        out = FW.compute_natural_ventilation([{'id': 'x', 'face': 'north', 'area_m2': 0}], V, 0.0)
        assert out['openings'][0]['direction'] == 'calm' and out['openings'][0]['flow_m3h'] == 0.0
        closed = self._one('north', 0.0, opening_pct=0)['openings'][0]
        assert closed['direction'] == 'calm'

    def test_orientation_rotates_which_wall_is_windward(self):
        # 방위 90° 시설의 '북벽' 은 지도에서 서쪽을 본다 → 서풍(270°)이 풍상
        o = self._one('north', 270.0, orientation_deg=90.0)['openings'][0]
        assert o['direction'] == 'in' and o['world_face'] == 'west'

    def test_roof_opening_uses_fixed_stack_coefficient_and_splits_in_out(self):
        out = FW.compute_natural_ventilation([{'id': 'r', 'face': 'roof', 'area_m2': A}], V, 123.0)
        o = out['openings'][0]
        assert o['direction'] == 'mixed' and o['world_face'] == 'roof' and o['cp'] == 0.20
        assert o['flow_m3h'] == pytest.approx(FW.Cd * A * V * 0.20 * 3600, abs=0.1)
        assert out['inflow_m3h'] == pytest.approx(out['outflow_m3h'])
        assert out['inflow_m3h'] == pytest.approx(o['flow_m3h'] / 2, abs=0.1)

    def test_surface_normal_gives_direction_when_face_label_is_missing(self):
        out = FW.compute_natural_ventilation([{'id': 's', 'surface_normal': [0, 0, 1], 'area_m2': A}], V, 180.0)
        assert out['openings'][0]['direction'] == 'in'        # 모형 +Z = 남쪽 벽, 남풍이 정면

    def test_inputs_are_echoed(self):
        out = self._one('north', 10.0, orientation_deg=5.0, opening_pct=80)
        assert out['inputs'] == {'wind_speed_ms': V, 'wind_dir_deg': 10.0, 'orientation_deg': 5.0,
                                 'opening_pct': 80} and out['method'] == 'cp_pressure'

    def test_calm_wind_gives_zero_flow(self):
        openings = [{'face': 'north', 'area_m2': A}, {'face': 'south', 'area_m2': A}]
        out = FW.compute_natural_ventilation(openings, 0.0, 0.0)
        assert out['inflow_m3h'] == 0.0 and out['effective_ach'] == 0.0


class TestRoofDetection:
    @pytest.mark.parametrize('vo,expected', [
        ({'face': 'ROOF'}, True),
        ({'kind': 'Window'}, True),
        ({'kind': 'side_window', 'surface_normal': [0, 1, 0]}, True),
        ({'kind': 'side_window', 'surface_normal': [1, 0, 0]}, False),
        ({'kind': 'side_window', 'surface_normal': [0, 1, 1]}, False),
        ({'surface_normal': ['a', 'b', 'c']}, False),
        ({}, False)])
    def test_cases(self, vo, expected):
        assert FW._is_roof_opening(vo) is expected


class TestWindBiasedOpening:
    SIDES = [{'actuator_id': 'N', 'face': 'north'}, {'actuator_id': 'S', 'face': 'south'},
             {'actuator_id': 'E', 'face': 'east'}]

    def test_calm_wind_does_not_cut_any_window(self):
        # 풍속 0 에 풍향 0(정북) 이 오는 소스가 있다 — 그래도 깎지 않는다
        got = FW.wind_biased_opening(self.SIDES, 0.0, wind_speed_ms=0.0)
        assert got == {'N': 1.0, 'S': 1.0, 'E': 1.0}

    def test_threshold_is_exclusive_at_half_metre_per_second(self):
        below = FW.wind_biased_opening(self.SIDES, 0.0, wind_speed_ms=0.4999)
        at = FW.wind_biased_opening(self.SIDES, 0.0, wind_speed_ms=FW.WIND_BIAS_MIN_MS)
        assert set(below.values()) == {1.0} and at['S'] == 1.0     # 0.5 에서 강도 0 → 아직 1.0

    def test_full_strength_windward_one_leeward_twenty_percent_parallel_sixty(self):
        got = FW.wind_biased_opening(self.SIDES, 0.0, wind_speed_ms=FW.WIND_BIAS_FULL_MS)
        assert got['N'] == 1.0 and got['S'] == 0.2 and got['E'] == pytest.approx(0.2, abs=1e-3)

    def test_unknown_speed_applies_full_strength(self):
        assert FW.wind_biased_opening(self.SIDES, 0.0, wind_speed_ms=None)['S'] == 0.2

    def test_weight_varies_continuously_with_wind_pressure_between_thresholds(self):
        # strength = (v² − 0.5²)/(3² − 0.5²), 풍하 가중치 = 1 − strength·0.8
        v = 1.75
        strength = (v * v - 0.25) / (9.0 - 0.25)
        got = FW.wind_biased_opening(self.SIDES, 0.0, wind_speed_ms=v)
        assert got['S'] == pytest.approx(1.0 - strength * 0.8, abs=1e-3)
        speeds = [0.6, 1.0, 1.5, 2.0, 2.5, 3.0]
        leeward = [FW.wind_biased_opening(self.SIDES, 0.0, wind_speed_ms=s)['S'] for s in speeds]
        assert leeward == sorted(leeward, reverse=True)       # 바람이 셀수록 단조 감소(문턱 깜박임 없음)

    def test_roof_vent_always_open_and_unknown_direction_never_halved(self):
        openings = [{'actuator_id': 'R', 'face': 'roof'}, {'actuator_id': 'U'},
                    {'actuator_id': 'K', 'kind': 'window'}]
        assert FW.wind_biased_opening(openings, 0.0, wind_speed_ms=5.0) == {'R': 1.0, 'U': 1.0, 'K': 1.0}

    def test_openings_without_actuator_are_skipped_and_same_actuator_takes_max(self):
        openings = [{'face': 'north'}, {'actuator_id': 'A', 'face': 'south'},
                    {'actuator_id': 'A', 'face': 'north'}]
        assert FW.wind_biased_opening(openings, 0.0, wind_speed_ms=5.0) == {'A': 1.0}

    def test_orientation_rotates_the_weights(self):
        # 방위 90°: 북벽이 서쪽을 본다 → 서풍 270° 에 풍상(1.0)
        got = FW.wind_biased_opening([{'actuator_id': 'N', 'face': 'north'}], 270.0, orientation_deg=90.0,
                                     wind_speed_ms=5.0)
        assert got['N'] == 1.0
