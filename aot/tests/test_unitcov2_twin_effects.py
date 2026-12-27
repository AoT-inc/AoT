# coding=utf-8
"""장치 효과 채널의 두 순수 부분 — 가동 이력 → 켜짐/꺼짐 계단(state), 여러 장치 → 한 채널 값(aggregate).

난방기 둘 중 하나만 100 % 인데 채널이 100 % 로 나가면 트윈 예측이 과대가 된다 — 정격 가중 평균을 숫자로 확인한다.
"""
import pytest

from aot.functions.utils.twin_effects import aggregate as A
from aot.functions.utils.twin_effects import catalog as C
from aot.functions.utils.twin_effects import state as S
from aot.functions.utils.twin_effects.aggregate import Device


# ── state ─────────────────────────────────────────────────────────────────────

class TestBasis:
    @pytest.mark.parametrize('kind,expected', [
        ('window', True), ('opening', True), ('shade', True), ('curtain', True), ('roof_vent', True),
        ('heater', False), ('exhaust_fan', False), ('fogger', False), ('co2_injector', False),
        ('mystery', False), (None, False), ('', False),
    ])
    def test_position_kinds_are_the_opening_type_devices(self, kind, expected):
        assert S.is_position_kind(kind) is expected

    def test_actual_beats_everything(self):
        assert S.choose_basis('heater', True, True, True) == S.ACTUAL
        assert S.choose_basis('window', True, False, False) == S.ACTUAL

    def test_duty_log_is_used_for_on_off_devices_but_never_for_position_devices(self):
        assert S.choose_basis('heater', False, True, True) == S.DUTY_LOG
        assert S.choose_basis('window', False, True, True) == S.COMMAND     # 움직인 시간은 위치가 아니다
        assert S.choose_basis('shade', False, True, False) == S.NONE

    def test_command_is_the_last_resort_and_none_when_nothing_is_readable(self):
        assert S.choose_basis('heater', False, False, True) == S.COMMAND
        assert S.choose_basis('heater', False, False, False) == S.NONE

    def test_only_command_basis_is_shown_as_estimated_and_kept_out_of_sync(self):
        assert [S.estimated(b) for b in (S.ACTUAL, S.DUTY_LOG, S.COMMAND, S.NONE)] == [False, False, True, False]
        assert S.SYNC_BASES == (S.ACTUAL, S.DUTY_LOG) and S.COMMAND not in S.SYNC_BASES


class TestDutyStepSeries:
    def test_no_events_is_off_for_the_whole_window(self):
        assert S.duty_step_series([], 100.0, 200.0) == ([100.0, 200.0], [0.0, 0.0])

    def test_single_event_inside_gives_on_then_off_steps(self):
        t, v = S.duty_step_series([(120.0, 30.0)], 100.0, 200.0)
        assert (t, v) == ([100.0, 120.0, 150.0, 200.0], [0.0, 100.0, 0.0, 0.0])

    def test_event_that_started_before_the_window_means_on_at_start(self):
        t, v = S.duty_step_series([(50.0, 100.0)], 100.0, 200.0)       # 50~150
        assert (t, v) == ([100.0, 150.0, 200.0], [100.0, 0.0, 0.0])

    def test_event_running_past_the_end_stays_on_to_the_last_point(self):
        t, v = S.duty_step_series([(150.0, 500.0)], 100.0, 200.0)
        assert (t, v) == ([100.0, 150.0, 200.0], [0.0, 100.0, 100.0])

    def test_event_covering_the_whole_window(self):
        assert S.duty_step_series([(0.0, 1000.0)], 100.0, 200.0) == ([100.0, 200.0], [100.0, 100.0])

    def test_overlapping_and_touching_events_are_merged_into_one_run(self):
        t, v = S.duty_step_series([(120.0, 20.0), (130.0, 30.0), (160.0, 10.0)], 100.0, 200.0)
        assert (t, v) == ([100.0, 120.0, 170.0, 200.0], [0.0, 100.0, 0.0, 0.0])

    def test_separate_events_stay_separate_and_input_order_does_not_matter(self):
        a = S.duty_step_series([(170.0, 10.0), (110.0, 10.0)], 100.0, 200.0)
        assert a == ([100.0, 110.0, 120.0, 170.0, 180.0, 200.0], [0.0, 100.0, 0.0, 100.0, 0.0, 0.0])

    def test_negative_seconds_are_read_by_size(self):
        assert S.duty_step_series([(120.0, -30.0)], 100.0, 200.0) == S.duty_step_series([(120.0, 30.0)], 100.0, 200.0)

    def test_zero_none_and_outside_events_are_ignored(self):
        t, v = S.duty_step_series([(120.0, 0.0), (130.0, None), (10.0, 20.0), (300.0, 50.0)], 100.0, 200.0)
        assert (t, v) == ([100.0, 200.0], [0.0, 0.0])

    def test_event_ending_exactly_at_start_or_starting_exactly_at_end_does_not_count(self):
        assert S.duty_step_series([(50.0, 50.0)], 100.0, 200.0)[1] == [0.0, 0.0]
        assert S.duty_step_series([(200.0, 10.0)], 100.0, 200.0)[1] == [0.0, 0.0]

    def test_event_ending_exactly_at_end_has_no_trailing_off_step(self):
        t, v = S.duty_step_series([(150.0, 50.0)], 100.0, 200.0)
        assert (t, v) == ([100.0, 150.0, 200.0], [0.0, 100.0, 100.0])

    def test_on_percentage_is_configurable(self):
        assert S.duty_step_series([(120.0, 10.0)], 100.0, 200.0, on_pct=60.0)[1] == [0.0, 60.0, 0.0, 0.0]

    def test_empty_window_gives_a_single_point(self):
        assert S.duty_step_series([(0.0, 10.0)], 100.0, 100.0) == ([100.0], [0.0])

    def test_times_are_strictly_increasing_and_values_only_zero_or_on(self):
        ev = [(105.0, 5.0), (111.0, 4.0), (115.0, 3.0), (140.0, 1.0), (141.0, 9.0), (199.0, 5.0)]
        t, v = S.duty_step_series(ev, 100.0, 200.0)
        assert all(a < b for a, b in zip(t, t[1:])) and set(v) <= {0.0, 100.0} and len(t) == len(v)

    def test_total_on_time_equals_union_of_event_lengths_within_window(self):
        ev = [(90.0, 20.0), (120.0, 30.0), (140.0, 20.0), (190.0, 50.0)]     # 합집합: 90~110, 120~160, 190~240
        t, v = S.duty_step_series(ev, 100.0, 200.0)
        on = sum((t[i + 1] - t[i]) for i in range(len(t) - 1) if v[i] == 100.0)
        assert on == pytest.approx(10.0 + 40.0 + 10.0)


# ── aggregate ─────────────────────────────────────────────────────────────────

def dev(aid, kind, **ratings):
    form = ratings.pop('vent_form', None)
    return Device(aid, kind, ratings, form)


class TestUnmodeledAndUnknown:
    def test_unmodeled_unknown_and_supply_kinds_are_listed_not_merged(self):
        r = A.merge([dev('a', 'lighting'), dev('b', 'ufo'), dev('c', 'pump'), dev('d', 'dehumidifier')],
                    {'a': 100.0, 'b': 100.0})
        assert r.values == {} and r.members == {}
        got = {u['actuator_id']: u for u in r.unmodeled}
        assert set(got) == {'a', 'b', 'c', 'd'}
        assert got['a']['effects'] == ['heat_gain', 'par'] and got['b']['effects'] == ['unknown_kind']
        assert got['c']['effects'] == [] and got['d']['kind'] == 'dehumidifier'

    def test_no_devices_gives_an_empty_result(self):
        r = A.merge([], {})
        assert (r.values, r.unmodeled, r.assumed, r.members) == ({}, [], [], {})

    def test_kind_names_are_case_insensitive(self):
        assert A.merge([dev('s', 'SHADE')], {'s': 40.0}).values == {'shade': 40.0}


class TestMeanOpen:
    def test_shade_and_curtain_take_mean_opening_and_missing_commands_count_as_zero(self):
        r = A.merge([dev('s1', 'shade'), dev('s2', 'shade'), dev('c1', 'curtain')], {'s1': 100.0, 'c1': 30.0})
        assert r.values == {'shade': 50.0, 'curtain': 30.0}
        assert r.members == {'shade': ['s1', 's2'], 'curtain': ['c1']}

    def test_none_command_is_zero(self):
        assert A.merge([dev('s1', 'shade')], {'s1': None}).values == {'shade': 0.0}


class TestCapacityWeighted:
    def heaters(self, ra, rb):
        return [dev('a', 'heater', rated_kW_thermal=ra), dev('b', 'heater', rated_kW_thermal=rb)]

    def test_one_of_two_equal_heaters_at_full_is_half_the_channel(self):
        r = A.merge(self.heaters(10.0, 10.0), {'a': 100.0, 'b': 0.0})
        assert r.values == {'heat': 50.0} and r.assumed == []

    def test_big_heater_dominates_in_proportion_to_rating(self):
        r = A.merge(self.heaters(10.0, 30.0), {'a': 0.0, 'b': 100.0})
        assert r.values['heat'] == pytest.approx(75.0)                  # 30/(10+30)
        assert A.merge(self.heaters(10.0, 30.0), {'a': 100.0, 'b': 0.0}).values['heat'] == pytest.approx(25.0)

    def test_unknown_rating_borrows_mean_of_known_ones_and_is_reported(self):
        devs = [dev('a', 'heater', rated_kW_thermal=10.0), dev('b', 'heater', rated_kW_thermal=30.0), dev('c', 'heater')]
        r = A.merge(devs, {'c': 100.0})
        assert r.assumed == ['c'] and r.values['heat'] == pytest.approx(100.0 * 20.0 / 60.0)

    def test_all_ratings_unknown_means_equal_shares(self):
        r = A.merge([dev('a', 'heater'), dev('b', 'heater'), dev('c', 'heater'), dev('d', 'heater')], {'a': 100.0})
        assert r.values['heat'] == pytest.approx(25.0) and sorted(r.assumed) == ['a', 'b', 'c', 'd']

    @pytest.mark.parametrize('bad', [0, 0.0, None, -5.0])
    def test_zero_none_or_negative_rating_is_treated_as_unknown(self, bad):
        r = A.merge([dev('a', 'heater', rated_kW_thermal=20.0), dev('b', 'heater', rated_kW_thermal=bad)],
                    {'a': 0.0, 'b': 100.0})
        assert r.assumed == ['b'] and r.values['heat'] == pytest.approx(50.0)

    def test_result_stays_within_zero_and_one_hundred_for_valid_commands(self):
        for pa in (0.0, 37.0, 100.0):
            for pb in (0.0, 62.5, 100.0):
                v = A.merge(self.heaters(7.0, 13.0), {'a': pa, 'b': pb}).values['heat']
                assert 0.0 <= v <= 100.0

    def test_each_capacity_channel_uses_its_own_rating_key(self):
        r = A.merge([dev('f1', 'fogger', fog_flow_lpm=2.0), dev('f2', 'fogger', fog_flow_lpm=6.0),
                     dev('co', 'co2_injector', co2_kg_h=1.0)], {'f1': 100.0, 'co': 40.0})
        assert r.values == {'fog': pytest.approx(25.0), 'co2_inj': pytest.approx(40.0)}

    def test_cooler_and_ac_share_the_cool_channel(self):
        r = A.merge([dev('c1', 'cooler', rated_kW_thermal=5.0), dev('c2', 'ac', rated_kW_thermal=5.0)], {'c1': 100.0, 'c2': 100.0})
        assert r.values == {'cool': 100.0} and r.members['cool'] == ['c1', 'c2']


class TestVentFlow:
    def test_single_fully_open_window_is_full_vent(self):
        r = A.merge([dev('w', 'window', area_m2=2.0)], {'w': 100.0})
        assert r.values['vent'] == pytest.approx(100.0) and r.assumed == []

    def test_half_open_window_alone_is_half_vent(self):
        assert A.merge([dev('w', 'window', area_m2=4.0)], {'w': 50.0}).values['vent'] == pytest.approx(50.0)

    def test_fan_alone_is_its_fraction_of_full_scale(self):
        r = A.merge([dev('f', 'exhaust_fan', rated_m3h=3600.0)], {'f': 50.0})
        assert r.values['vent'] == pytest.approx(50.0)

    def test_window_and_fan_on_one_channel_never_exceed_one_hundred(self):
        r = A.merge([dev('w', 'window', area_m2=2.0), dev('f', 'exhaust_fan', rated_m3h=3600.0)],
                    {'w': 100.0, 'f': 100.0})
        assert r.values['vent'] <= 100.0 and r.members['vent'] == ['w', 'f']

    def test_fan_adds_less_when_windows_are_open_because_of_pressure_loss(self):
        devs = [dev('w', 'window', area_m2=2.0), dev('f', 'exhaust_fan', rated_m3h=3600.0)]
        closed = A.merge(devs, {'w': 0.0, 'f': 100.0}).values['vent']
        opened = A.merge(devs, {'w': 25.0, 'f': 100.0}).values['vent']
        open_only = A.merge(devs, {'w': 25.0, 'f': 0.0}).values['vent']
        assert (opened - open_only) < closed

    def test_unknown_area_or_airflow_is_reported_as_assumed(self):
        r = A.merge([dev('w', 'window'), dev('f', 'exhaust_fan'), dev('g', 'intake_fan', rated_m3h=1000.0),
                     dev('h', 'window', area_m2=3.0)], {})
        assert sorted(r.assumed) == ['f', 'w'] and r.values['vent'] == 0.0

    def test_all_zero_commands_give_zero(self):
        assert A.merge([dev('w', 'window', area_m2=2.0)], {}).values == {'vent': 0.0}


class TestFieldIrrigation:
    def test_depths_of_the_same_role_add_up(self):
        r = A.merge([dev('v1', 'irrigation_drip'), dev('v2', 'irrigation_drip')], {'v1': 3.5, 'v2': 1.5}, domain=C.FIELD)
        assert r.values == {'irrigation_mm': 5.0} and r.members == {'irrigation_mm': ['v1', 'v2']}

    def test_roles_that_share_a_channel_are_summed_together(self):
        r = A.merge([dev('v1', 'irrigation_drip'), dev('v2', 'irrigation_sprinkler')], {'v1': 2.0, 'v2': 4.0}, domain=C.FIELD)
        assert r.values == {'irrigation_mm': 6.0}

    def test_facility_domain_does_not_know_field_roles(self):
        r = A.merge([dev('v1', 'irrigation_drip')], {'v1': 1.0})
        assert r.values == {} and r.unmodeled[0]['effects'] == ['unknown_kind']

    def test_field_stateful_covers_are_unmodeled(self):
        r = A.merge([dev('m', 'mulch')], {'m': 100.0}, domain=C.FIELD)
        assert r.values == {} and r.unmodeled[0]['effects'] == ['soil_T', 'soil_evaporation', 'rain_interception']


class TestChannelWithoutMergeRule:
    def test_a_row_with_a_channel_but_no_rule_is_reported_instead_of_dropped(self, monkeypatch):
        row = C.EffectRow('odd', C.FACILITY, ('odd',), 'odd_ch', C.MERGE_NONE, modeled_effects=('air_T',))
        monkeypatch.setattr(A.C, 'row_for', lambda kind, domain=C.FACILITY: row)
        r = A.merge([dev('x', 'odd'), dev('y', 'odd')], {'x': 5.0})
        assert r.values == {}
        assert r.unmodeled == [{'actuator_id': 'x,y', 'kind': 'odd', 'effects': ['no_merge_rule']}]
