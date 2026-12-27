# coding=utf-8
"""`aot/functions/utils/twin_effects/scenario.py` — what-if 가정 → 모델 입력.

가정 검사가 느슨하면 틀린 시나리오가 '성공' 으로 돌고, 구간·연산 규칙이 틀리면 사용자가 본 결과가 가정과 다르다.
DB·Flask 없이 도는 순수 모듈이다.
"""
import math

import pytest

from aot.functions.utils.twin_effects import scenario as S
from aot.functions.utils.twin_effects.aggregate import Device

UUID = '0f8fad5b-d9cb-469f-a165-70867728950e'
T0 = 1_800_000_000.0          # 정시(1800000000 / 3600 = 500000)
H = 3600.0


class TestParseFacility:
    def test_channel_and_weather_and_supply(self):
        plan = S.parse({
            'actuators': [{'channel': 'shade', 't0': T0, 't1': T0 + H, 'value': 70},
                          {'channel_or_device_uid': 'vent', 't0': T0, 'value': 0, 'unit': '%'}],
            'weather': [{'var': 'temp_c', 'op': 'add', 'value': 2, 't0': T0, 't1': None}],
            'supply': [{'name': 'water_temp_c', 'value': 12}],
        }, 'facility')
        assert plan.actuators == [S.ActuatorOv('shade', T0, T0 + H, 70.0, '%'),
                                  S.ActuatorOv('vent', T0, math.inf, 0.0, '%')]
        assert plan.weather == [S.WeatherOv('T_ext', 'add', 2.0, T0, math.inf)]
        assert plan.supply == [{'name': 'water_temp_c', 'value': 12}]
        assert plan.empty is False

    def test_empty_and_none(self):
        assert S.parse(None, 'facility').empty
        assert S.parse({}, 'field').empty
        assert S.parse({'supply': [{'name': 'x'}]}, 'facility').empty   # 공급은 효과가 아니다

    @pytest.mark.parametrize('ov', [
        {'actuators': ['x']},
        {'actuators': [{'t0': T0, 'value': 1}]},
        {'actuators': [{'channel': 'shade', 't0': T0, 'value': 101}]},
        {'actuators': [{'channel': 'shade', 't0': T0, 'value': -1}]},
        {'actuators': [{'channel': 'shade', 't0': T0, 'value': 50, 'unit': 'kW'}]},
        {'actuators': [{'channel': 'shade', 't0': T0, 'value': True}]},
        {'actuators': [{'channel': 'shade', 't0': T0, 'value': '50'}]},
        {'actuators': [{'channel': 'shade', 't0': T0, 'value': math.nan}]},
        {'actuators': [{'channel': 'shade', 't0': 'soon', 'value': 1}]},
        {'actuators': [{'channel': 'shade', 't0': T0, 't1': T0, 'value': 1}]},
        {'weather': ['x']},
        {'weather': [{'var': 'precip_mm', 'op': 'add', 'value': 1, 't0': T0}]},   # 노지 변수
        {'weather': [{'var': 'T_ext', 'op': 'mul', 'value': 1, 't0': T0}]},
        {'weather': [{'var': 'solar', 'op': 'scale', 'value': -0.1, 't0': T0}]},
        {'supply': [{'value': 1}]},
        {'supply': ['x']},
    ])
    def test_malformed_overrides_are_rejected_not_ignored(self, ov):
        with pytest.raises(S.ScenarioError):
            S.parse(ov, 'facility')

    def test_validate_is_parse(self):
        S.validate({'actuators': [{'channel': 'heat', 't0': T0, 'value': 10}]}, 'facility')
        with pytest.raises(S.ScenarioError):
            S.validate({'weather': [{'var': 'nope'}]}, 'facility')


class TestParseField:
    def test_irrigation_units_default_to_mm(self):
        plan = S.parse({'actuators': [
            {'channel': 'irrigation_mm', 't0': T0, 't1': T0 + H, 'value': 5},
            {'channel': 'irrigation_mm', 't0': T0, 't1': T0 + H, 'value': 2, 'unit': 'mm/h'},
        ]}, 'field')
        assert [(a.value, a.unit) for a in plan.actuators] == [(5.0, 'mm'), (2.0, 'mm/h')]

    def test_valve_uuid_is_a_duty_percent(self):
        plan = S.parse({'actuators': [{'device': UUID, 't0': T0, 't1': T0 + H, 'value': 50}]}, 'field')
        assert plan.actuators == [S.ActuatorOv(UUID, T0, T0 + H, 50.0, '%')]

    @pytest.mark.parametrize('act', [
        {'channel': 'irrigation_mm', 't0': T0, 'value': 5},                         # 끝 없음
        {'channel': 'irrigation_mm', 't0': T0, 't1': T0 + H, 'value': -1},
        {'channel': 'irrigation_mm', 't0': T0, 't1': T0 + H, 'value': 1, 'unit': '%'},
        {'channel': 'shade', 't0': T0, 't1': T0 + H, 'value': 1},
        {'device': UUID, 't0': T0, 'value': 50},
        {'device': UUID, 't0': T0, 't1': T0 + H, 'value': 150},
        {'device': UUID, 't0': T0, 't1': T0 + H, 'value': 5, 'unit': 'mm'},
    ])
    def test_field_rejections(self, act):
        with pytest.raises(S.ScenarioError):
            S.parse({'actuators': [act]}, 'field')

    def test_field_weather_names(self):
        plan = S.parse({'weather': [{'var': 'precip_mm', 'op': 'scale', 'value': 0, 't0': T0},
                                    {'var': 'temp_c', 'op': 'set', 'value': 20, 't0': T0}]}, 'field')
        assert [w.var for w in plan.weather] == ['rain', 't_mean']


class TestModes:
    def test_runnable(self):
        S.check_modes('hold', 'hold')
        S.check_modes('hold', 'whatif')

    @pytest.mark.parametrize('base,fut', [('schedule', 'hold'), ('hold', 'policy')])
    def test_not_yet(self, base, fut):
        with pytest.raises(S.ScenarioError):
            S.check_modes(base, fut)


class TestFacilityCmdPlan:
    def test_without_overrides_holds_last_command(self):
        cp = S.facility_cmd_plan(S.Plan(), T0, T0 + 48 * H, {'vent': 30.0, 'heat': 0.0})
        assert cp.pieces() == [(T0, {'vent': 30.0, 'heat': 0.0})]
        assert cp(T0 + 10 * H) == {'vent': 30.0, 'heat': 0.0}
        assert cp(T0 - 10) == {'vent': 30.0, 'heat': 0.0}      # 시작 전은 첫 조각

    def test_channel_override_window_and_later_wins(self):
        plan = S.parse({'actuators': [
            {'channel': 'vent', 't0': T0 + H, 't1': T0 + 3 * H, 'value': 80},
            {'channel': 'vent', 't0': T0 + 2 * H, 't1': T0 + 4 * H, 'value': 10},
        ]}, 'facility')
        cp = S.facility_cmd_plan(plan, T0, T0 + 48 * H, {'vent': 30.0})
        assert [c for c, _ in cp.pieces()] == [T0, T0 + H, T0 + 2 * H, T0 + 3 * H, T0 + 4 * H]
        assert [cp(T0 + k * H + 1)['vent'] for k in range(5)] == [30.0, 80.0, 10.0, 10.0, 30.0]

    def test_override_outside_the_window_does_not_cut(self):
        plan = S.parse({'actuators': [{'channel': 'vent', 't0': T0 - 5 * H, 'value': 80}]}, 'facility')
        cp = S.facility_cmd_plan(plan, T0, T0 + H, {'vent': 30.0})
        assert cp.pieces() == [(T0, {'vent': 80.0})]

    def test_unknown_channel_or_device_is_rejected(self):
        plan = S.parse({'actuators': [{'channel': UUID, 't0': T0, 'value': 5}]}, 'facility')
        with pytest.raises(S.ScenarioError):
            S.facility_cmd_plan(plan, T0, T0 + H, {})

    def test_device_override_recomputes_its_channel(self):
        heaters = [Device('h1', 'heater', {'rated_kW_thermal': 10.0}),
                   Device('h2', 'heater', {'rated_kW_thermal': 10.0})]
        plan = S.parse({'actuators': [{'channel': 'h1', 't0': T0, 't1': T0 + H, 'value': 100}]},
                       'facility')
        cp = S.facility_cmd_plan(plan, T0, T0 + 48 * H, {'heat': 0.0}, heaters, {'h1': 0.0, 'h2': 0.0})
        during, after = cp(T0 + 1), cp(T0 + H + 1)
        assert 0.0 < during['heat'] <= 100.0
        assert after['heat'] == 0.0

    def test_unmodeled_targets(self):
        devs = [Device('v1', 'vent_window'), Device('h1', 'heater')]
        plan = S.parse({'actuators': [{'channel': 'v1', 't0': T0, 'value': 5},
                                      {'channel': 'v1', 't0': T0 + 1, 'value': 6},
                                      {'channel': 'h1', 't0': T0, 'value': 5}]}, 'facility')
        assert S.unmodeled_targets(plan, devs) == ['v1']


class TestWeather:
    def test_apply_weather_ext_ops_and_clamps(self):
        plan = S.parse({'weather': [
            {'var': 'T_ext', 'op': 'add', 'value': 3, 't0': T0, 't1': T0 + H},
            {'var': 'RH_ext', 'op': 'scale', 'value': 2, 't0': T0},
            {'var': 'solar', 'op': 'add', 'value': -500, 't0': T0},
            {'var': 'wind', 'op': 'set', 'value': 4, 't0': T0},
        ]}, 'facility')
        e = S.apply_weather_ext(plan, {'T_ext': 10.0, 'RH_ext': 70.0, 'solar': 200.0, 'wind': 1.0}, T0)
        assert e == {'T_ext': 13.0, 'RH_ext': 100.0, 'solar': 0.0, 'wind': 4.0}

    def test_apply_weather_ext_respects_half_open_window(self):
        plan = S.parse({'weather': [{'var': 'T_ext', 'op': 'add', 'value': 3, 't0': T0, 't1': T0 + H}]},
                       'facility')
        assert S.apply_weather_ext(plan, {'T_ext': 10.0}, T0 + H)['T_ext'] == 10.0
        assert S.apply_weather_ext(plan, {'T_ext': 10.0}, T0 - 1)['T_ext'] == 10.0

    def test_missing_variable_is_not_invented(self):
        plan = S.parse({'weather': [{'var': 'CO2_ext', 'op': 'set', 'value': 500, 't0': T0}]}, 'facility')
        assert S.apply_weather_ext(plan, {'T_ext': 1.0}, T0) == {'T_ext': 1.0}

    def test_apply_weather_day_overlap_and_defaults(self):
        day = T0
        plan = S.parse({'weather': [
            {'var': 'precip_mm', 'op': 'add', 'value': 5, 't0': day + 23 * H, 't1': day + 25 * H},
            {'var': 'et0_mm', 'op': 'add', 'value': -10, 't0': day},
            {'var': 'temp_c', 'op': 'scale', 'value': 2, 't0': day},
        ]}, 'field')
        assert S.apply_weather_day(plan, 'rain', day, None) == 5.0           # 비 add 는 0 에서
        assert S.apply_weather_day(plan, 'rain', day + 86400, 1.0) == 6.0    # 다음 날과도 겹친다
        assert S.apply_weather_day(plan, 'rain', day + 2 * 86400, 1.0) == 1.0
        assert S.apply_weather_day(plan, 'et0', day, 3.0) == 0.0              # 음수는 0
        assert S.apply_weather_day(plan, 't_mean', day, None) is None         # 기본값 없이 scale 은 못 만든다
        assert S.apply_weather_day(plan, 't_mean', day, 10.0) == 20.0


class TestFieldIrrigation:
    def test_valve_runs_start_at_window_start(self):
        plan = S.parse({'actuators': [
            {'device': UUID, 't0': T0, 't1': T0 + 2 * H, 'value': 25},
            {'device': UUID, 't0': T0 + 5 * H, 't1': T0 + 6 * H, 'value': 0},
            {'channel': 'irrigation_mm', 't0': T0, 't1': T0 + H, 'value': 3},
        ]}, 'field')
        assert S.valve_runs(plan) == {UUID: [(T0, T0 + 1800.0)]}

    def test_depth_overrides_replaces_valves_with_depths(self):
        ov = {'actuators': [{'device': UUID, 't0': T0, 't1': T0 + H, 'value': 50},
                            {'channel': 'irrigation_mm', 't0': T0, 't1': T0 + H, 'value': 3}],
              'weather': []}
        out = S.depth_overrides(ov, [(T0, T0 + 1800, 4.0)], notes=['n'], caveats=['c'])
        assert out['actuators'] == [
            {'channel': 'irrigation_mm', 't0': T0, 't1': T0 + H, 'value': 3},
            {'channel': 'irrigation_mm', 't0': T0, 't1': T0 + 1800, 'value': 4.0, 'unit': 'mm'}]
        assert out['water'] == {'notes': ['n'], 'caveats': ['c']}
        assert len(ov['actuators']) == 2                                       # 원본은 그대로
        S.parse(out, 'field')                                                  # 결과는 다시 유효

    def test_irrigation_hourly_spreads_depth_and_adds_overlaps(self):
        plan = S.parse({'actuators': [
            {'channel': 'irrigation_mm', 't0': T0 + 1800, 't1': T0 + 1800 + 2 * H, 'value': 6},
            {'channel': 'irrigation_mm', 't0': T0, 't1': T0 + H, 'value': 2, 'unit': 'mm/h'},
        ]}, 'field')
        hourly = S.irrigation_hourly(plan)
        assert hourly == {T0: pytest.approx(1.5 + 2.0), T0 + H: pytest.approx(3.0),
                          T0 + 2 * H: pytest.approx(1.5)}
        assert sum(hourly.values()) == pytest.approx(8.0)

    def test_irrigation_daily_buckets_by_day_start(self):
        hourly = {T0: 1.0, T0 + 23 * H: 2.0, T0 + 24 * H: 4.0, T0 - H: 8.0}
        assert S.irrigation_daily(hourly, [T0, T0 + 86400]) == {0: 3.0, 1: 4.0}


class TestActSeries:
    @pytest.mark.parametrize('bases,expected', [
        ([], 'assumed'), (['actual'], 'actual'), (['actual', 'command'], 'command'),
        (['duty_log', None], 'assumed'), (['weird', 'actual'], 'assumed')])
    def test_worst_basis(self, bases, expected):
        assert S.worst_basis(bases) == expected

    def test_hourly_time_weighted_mean_of_step_function(self):
        times = [T0, T0 + 1800, T0 + H + 900]
        vals = [0.0, 100.0, 20.0]
        t, v = S.hourly_mean_hold(times, vals, T0, T0 + 2 * H)
        assert t == [T0, T0 + H]
        assert v == [pytest.approx(50.0), pytest.approx(0.25 * 100 + 0.75 * 20)]

    def test_hours_before_first_sample_are_skipped_and_start_rounds_up(self):
        t, v = S.hourly_mean_hold([T0 + 600], [10.0], T0 - 10, T0 + 2 * H)
        assert t == [T0 + H] and v == [10.0]

    def test_future_plan_takes_over(self):
        cp = S.CmdPlan(T0 + 1800, [T0 + 1800], [{'vent': 100.0}])
        t, v = S.hourly_mean_hold([T0], [0.0], T0, T0 + 2 * H, future=cp, channel='vent',
                                  future_from=T0 + 1800)
        assert t == [T0, T0 + H] and v == [pytest.approx(50.0), pytest.approx(100.0)]

    def test_empty(self):
        assert S.hourly_mean_hold([], [], T0, T0 + H) == ([], [])


class TestEffectsReport:
    def test_statuses_sources_and_counts(self):
        devs = [{'id': 'h1', 'kind': 'heater', 'ratings': {'rated_kW_thermal': 12}},
                {'id': 'h2', 'kind': 'heater', 'ratings': {}},
                {'id': 'h3', 'kind': 'heater'},
                {'id': 'p1', 'kind': 'pump'},
                {'id': 'x1', 'kind': 'teleporter'},
                {'id': 9, 'kind': None}]
        rep = S.effects_report(devs, 'facility', assumed=['h3'])
        by = {r['id']: r for r in rep}
        assert by['h1'] == {'id': 'h1', 'kind': 'heater', 'channel': 'heat', 'status': 'modeled',
                            'source': 'measured'}
        assert by['h2']['source'] == 'estimated'
        assert by['h3']['source'] == 'unknown'          # 기본 정격이 없는 종류를 가정했다
        assert by['p1']['status'] == 'supply'
        assert by['x1'] == {'id': 'x1', 'kind': 'teleporter', 'channel': None, 'status': 'unknown',
                            'source': 'unknown'}
        assert by['9']['status'] == 'unknown'
        assert S.header_counts(rep) == (3, 2)
        assert S.header_counts(rep, applied=False) == (0, 5)

    def test_field_counts_only_count_water_when_irrigation_known(self):
        rep = [{'channel': 'irrigation_mm', 'status': 'partial'},
               {'channel': None, 'status': 'unmodeled'},
               {'channel': None, 'status': 'supply'}]
        assert S.field_counts(rep, True) == (1, 1)
        assert S.field_counts(rep, False) == (0, 2)
