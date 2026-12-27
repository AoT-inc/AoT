# coding=utf-8
"""`aot/space/irrigation_nozzles.py` — 노즐 강수강도·중첩·습윤 판정.

물리: 반경 r 원에 균등 살포하면 강수강도 = 유량 ÷ (π r²) [L/h/m² = mm/h]. 겹치면 더한다. 격자 근사이므로
면적은 원 면적 π r² 의 몇 % 안에서 맞는다(허용 오차를 각 시험에 적는다).
"""
import math

import pytest

from aot.space import irrigation_nozzles as N


def _n(x=0.0, z=0.0, r=5.0, flow=100.0, **kw):
    d = {'position': {'x': x, 'z': z}, 'radius_m': r, 'flow_lph': flow}
    d.update(kw)
    return d


class TestHelpers:
    @pytest.mark.parametrize('v,default,expect', [(None, 7.0, 7.0), ('', 7.0, 7.0), ('3.5', 0.0, 3.5),
                                                  ('abc', 2.0, 2.0), (4, 0.0, 4.0), ([], 9.0, 9.0)])
    def test_fnum(self, v, default, expect):
        assert N._fnum(v, default) == expect

    def test_device_xz(self):
        assert N._device_xz(_n(1, '2')) == (1.0, 2.0)
        assert N._device_xz({'position': 'x'}) is None
        assert N._device_xz({'position': {'x': 1}}) is None
        assert N._device_xz({'position': {'z': 1}}) is None
        assert N._device_xz({}) is None

    def test_height_prefers_position_y_then_layer(self):
        assert N._device_height({'position': {'y': '2.5'}}, 3.0) == 2.5
        assert N._device_height({'position': {'x': 1}}, 3.0) == 3.0
        assert N._device_height({'position': {'x': 1}}, None) is None
        assert N._device_height({}, 1.2) == 1.2


class TestComputePrecipitation:
    def test_no_usable_nozzles_gives_zeros(self):
        empty = {'precip_mm_h_max': 0.0, 'precip_mm_h_mean': 0.0, 'overlap_max': 0, 'covered_m2': 0.0}
        assert N.compute_precipitation([]) == empty
        assert N.compute_precipitation([_n(r=0), _n(flow=0), {'radius_m': 5, 'flow_lph': 5},
                                        _n(r='x'), _n(flow=-1)]) == empty

    def test_single_nozzle_intensity_is_flow_over_circle_area(self):
        r, flow = 10.0, 628.3185                      # π·10² = 314.159 m² → 2.0 mm/h
        got = N.compute_precipitation([_n(r=r, flow=flow)])
        assert got['precip_mm_h_max'] == pytest.approx(flow / (math.pi * r * r), abs=0.01) == pytest.approx(2.0, abs=0.01)
        assert got['precip_mm_h_mean'] == got['precip_mm_h_max'] and got['overlap_max'] == 1
        assert got['covered_m2'] == pytest.approx(math.pi * r * r, rel=0.05)

    def test_total_water_is_conserved_on_the_grid(self):
        # 평균 강도 × 덮은 면적 = 유량(L/h): 격자 근사 오차 5 % 이내
        got = N.compute_precipitation([_n(r=8.0, flow=500.0)])
        assert got['precip_mm_h_mean'] * got['covered_m2'] == pytest.approx(500.0, rel=0.05)

    def test_overlapping_nozzles_add_up(self):
        a = N.compute_precipitation([_n(r=5.0, flow=100.0)])
        two = N.compute_precipitation([_n(r=5.0, flow=100.0), _n(r=5.0, flow=100.0)])
        assert two['precip_mm_h_max'] == pytest.approx(2 * a['precip_mm_h_max'], abs=0.02)
        assert two['overlap_max'] == 2 and two['covered_m2'] == a['covered_m2']

    def test_far_apart_nozzles_do_not_overlap(self):
        got = N.compute_precipitation([_n(0, 0, r=3, flow=50), _n(100, 100, r=3, flow=50)])
        assert got['overlap_max'] == 1
        # 격자가 노즐 위치에 맞춰져 있지 않으므로 면적은 두 원의 합 2πr² 에 격자 오차(5 %) 안에서 맞는다
        assert got['covered_m2'] == pytest.approx(2 * math.pi * 9.0, rel=0.05)

    def test_grid_cell_grows_to_respect_cell_budget(self, monkeypatch):
        monkeypatch.setattr(N, '_GRID_MAX_CELLS', 500)
        got = N.compute_precipitation([_n(r=20.0, flow=1000.0)])        # 기본 격자면 수천 칸 → 격자를 키운다
        assert got['covered_m2'] > 0 and got['precip_mm_h_max'] == pytest.approx(1000 / (math.pi * 400), rel=0.3)

    def test_nozzle_smaller_than_one_cell_still_gets_no_phantom_coverage_error(self, monkeypatch):
        # 셀 중심이 원 밖이면 기여가 없다 — 격자가 너무 거칠면 빈 결과가 나와도 예외는 없다
        monkeypatch.setattr(N, '_GRID_MIN_CELL_M', 50.0)
        got = N.compute_precipitation([_n(r=0.3, flow=5.0)])
        assert set(got) == {'precip_mm_h_max', 'precip_mm_h_mean', 'overlap_max', 'covered_m2'}


class TestSummarizeNozzles:
    def test_empty(self):
        s = N.summarize_nozzles([])
        assert s['count'] == 0 and s['wetting'] is False and s['min_height_m'] is None

    def test_drip_only_is_never_wetting_and_not_counted_as_air_flow(self):
        s = N.summarize_nozzles([{'sub_type': 'DRIP', 'flow_lph': 2.0}, {'sub_type': 'drip', 'flow_lph': 3.0}])
        assert s['drip_count'] == 2 and s['sprinkler_count'] == 0 and s['wetting'] is False
        assert s['total_flow_lph'] == 5.0 and s['sprinkler_flow_lph'] == 0.0 and s['max_flow_lph'] == 3.0
        assert s['precip_mm_h_max'] == 0.0

    def test_wetting_reasons_flow_radius_and_downward(self):
        s = N.summarize_nozzles([_n(r=0.5, flow=15.0, orientation='up')])
        assert s['wetting_reasons'] == ['flow'] and s['wetting'] is True       # 15 L/h 는 문턱 포함
        assert N.summarize_nozzles([_n(r=1.0, flow=1.0, orientation='up')])['wetting_reasons'] == ['radius']
        assert N.summarize_nozzles([_n(r=0.5, flow=1.0)])['wetting_reasons'] == ['downward']   # 방향 생략 = 아래
        assert N.summarize_nozzles([_n(r=0.99, flow=14.99, orientation='up')])['wetting'] is False

    def test_all_three_reasons_together(self):
        s = N.summarize_nozzles([_n(r=2.0, flow=40.0)])
        assert s['wetting_reasons'] == ['flow', 'radius', 'downward']

    def test_aggregates_heights_radii_and_flows(self):
        devs = [_n(r=3.0, flow=10.0, position={'x': 0, 'z': 0, 'y': 2.0}),
                _n(r=1.0, flow=20.123, position={'x': 1, 'z': 1}),
                {'sub_type': 'drip', 'flow_lph': 5.0}]
        s = N.summarize_nozzles(devs, layer_height=1.5)
        assert s['count'] == 3 and s['sprinkler_count'] == 2 and s['drip_count'] == 1
        assert s['min_radius_m'] == 1.0 and s['min_height_m'] == 1.5
        assert s['total_flow_lph'] == 35.1 and s['sprinkler_flow_lph'] == 30.1 and s['max_flow_lph'] == 20.1

    def test_no_height_information_is_none(self):
        s = N.summarize_nozzles([{'sub_type': 'sprinkler', 'flow_lph': 1.0, 'radius_m': 0}])
        assert s['min_height_m'] is None and s['min_radius_m'] == 0.0


class TestNozzlesByActuator:
    def test_no_fittings_or_no_nozzles(self):
        assert N.nozzles_by_actuator(None) == {}
        assert N.nozzles_by_actuator([{'kind': 'irrigation_layer', 'id': 'L', 'actuator_id': 'A'}]) == {}

    def test_actuator_gets_the_nozzles_the_owner_resolver_assigns(self, monkeypatch):
        n1, n2 = _n(0, 0, r=5, flow=20, id='n1'), _n(9, 9, r=5, flow=30, id='n2')
        fittings = [{'kind': 'irrigation_layer', 'id': 'L1', 'actuator_id': 'PUMP', 'height_m': 2.0},
                    {'kind': 'irrigation_layer', 'id': 'L2', 'actuator_id': None, 'height_m': 1.0},
                    {'kind': 'irrigation_valve', 'id': 'V1', 'actuator_id': 'VALVE', 'layer_id': 'L1'},
                    {'kind': 'irrigation_valve', 'id': 'V2', 'actuator_id': 'EMPTY', 'layer_id': 'L1'},
                    {'kind': 'irrigation_device', 'id': 'n1'}, {'kind': 'irrigation_device', 'id': 'n2'}]
        monkeypatch.setattr(N, 'resolve_nozzle_owners',
                            lambda f: ({'V1': [n1], 'V2': []}, {'L1': [n2], 'L2': [n2]}))
        got = N.nozzles_by_actuator(fittings)
        assert set(got) == {'PUMP', 'VALVE'}                       # 노즐 없는 밸브·Output 없는 레이어는 빠진다
        assert got['VALVE']['sprinkler_flow_lph'] == 20.0 and got['PUMP']['sprinkler_flow_lph'] == 30.0
        assert got['VALVE']['min_height_m'] == 2.0 and got['PUMP']['min_height_m'] == 2.0

    def test_same_output_on_two_layers_merges_nozzles_once_and_uses_lowest_layer(self, monkeypatch):
        n1, n2 = _n(0, 0, r=5, flow=20), _n(9, 9, r=5, flow=30)
        fittings = [{'kind': 'irrigation_layer', 'id': 'L1', 'actuator_id': 'A', 'height_m': 3.0},
                    {'kind': 'irrigation_layer', 'id': 'L2', 'actuator_id': 'A', 'height_m': 1.0},
                    {'kind': 'irrigation_device', 'id': 'x'}]
        monkeypatch.setattr(N, 'resolve_nozzle_owners', lambda f: ({}, {'L1': [n1], 'L2': [n2]}))
        got = N.nozzles_by_actuator(fittings)['A']
        assert got['count'] == 2 and got['min_height_m'] == 1.0 and got['sprinkler_flow_lph'] == 50.0
