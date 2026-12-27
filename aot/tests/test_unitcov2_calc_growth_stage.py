# coding=utf-8
"""GrowthStageResolver — 정식·파종 경과일 -> 생육 단계. 오늘 날짜는 경계로 고정한다."""
from datetime import date, datetime, timedelta

import pytest

from aot.ai.context import growth_stage_resolver as G
from aot.ai.context.growth_stage_resolver import STAGE_DURATION_MAP, GrowthStageResolver as R

TODAY = date(2026, 6, 15)


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    monkeypatch.setattr(G, 'today_at', lambda where: TODAY)


@pytest.fixture
def no_setpoints(monkeypatch):
    from aot.ai.context.ext.smartfarm_client import ExtSmartfarmClient
    monkeypatch.setattr(ExtSmartfarmClient, 'get_setpoint', classmethod(lambda cls, c, s: None))


def _planted(days):
    return (TODAY - timedelta(days=days)).isoformat()


# ------------------------------------------------------------ 표 자체의 성질
@pytest.mark.parametrize('crop', sorted(STAGE_DURATION_MAP))
def test_stage_table_is_strictly_increasing_and_ends_open_ended_at_harvest(crop):
    table = STAGE_DURATION_MAP[crop]
    limits = [d for _s, d in table]
    assert limits == sorted(set(limits))
    assert table[-1] == ('harvest', 999)
    names = [s for s, _d in table]
    assert len(names) == len(set(names))


def test_transplant_crops_start_at_transplant_and_direct_sown_crops_at_seedling():
    for crop in ('tomato', 'cherry_tomato', 'paprika', 'cucumber', 'strawberry', 'lettuce'):
        assert STAGE_DURATION_MAP[crop][0][0] == 'transplant'
    for crop in ('spinach', '_default'):
        assert STAGE_DURATION_MAP[crop][0][0] == 'seedling'


def test_all_stage_ids_are_known_to_the_translation_table():
    from aot.ai.context.ext_translation_table import GROWTH_STAGE_MAP
    known = set(GROWTH_STAGE_MAP.values()) | set(GROWTH_STAGE_MAP)
    used = {s for table in STAGE_DURATION_MAP.values() for s, _d in table}
    assert used <= known, sorted(used - known)


# ------------------------------------------------------------ 단계 경계
@pytest.mark.parametrize('days,stage', [
    (-5, 'transplant'), (0, 'transplant'), (7, 'transplant'),      # 7 일째까지 포함
    (8, 'vegetative'), (35, 'vegetative'),
    (36, 'flowering'), (63, 'flowering'),
    (64, 'fruit_set'), (84, 'fruit_set'),
    (85, 'fruiting'), (119, 'fruiting'),
    (120, 'harvest'), (999, 'harvest'), (5000, 'harvest'),
])
def test_tomato_stage_boundaries_are_inclusive_on_the_upper_day(days, stage):
    assert R._map_to_stage('tomato', days) == stage


def test_unknown_crop_uses_default_table():
    assert R._map_to_stage('dragonfruit', 10) == 'seedling'
    assert R._map_to_stage('dragonfruit', 21) == 'seedling'
    assert R._map_to_stage('dragonfruit', 22) == 'vegetative'
    assert R._map_to_stage('dragonfruit', 100000) == 'harvest'


def test_strawberry_has_flower_initiation_between_vegetative_and_flowering():
    assert R._map_to_stage('strawberry', 50) == 'flower_initiation'
    assert R._map_to_stage('strawberry', 69) == 'flower_initiation'
    assert R._map_to_stage('strawberry', 70) == 'flowering'


def test_stage_progresses_monotonically_with_days_for_every_crop():
    for crop, table in STAGE_DURATION_MAP.items():
        order = [s for s, _d in table]
        idx = [order.index(R._map_to_stage(crop, d)) for d in range(0, 1200)]
        assert idx == sorted(idx), crop


# ------------------------------------------------------------ 경과일
def test_calc_days_accepts_iso_string_date_and_datetime():
    assert R._calc_days('2026-06-10') == 5
    assert R._calc_days(date(2026, 6, 15)) == 0
    assert R._calc_days(datetime(2026, 6, 14, 23, 59)) == 1       # 시각은 버리고 날짜만
    assert R._calc_days(date(2026, 6, 16)) == -1                  # 미래 정식일은 음수


def test_calc_days_none_for_unsupported_or_malformed_input():
    assert R._calc_days(20260610) is None
    assert R._calc_days(['2026-06-10']) is None
    assert R._calc_days('not-a-date') is None
    assert R._calc_days('2026-13-40') is None
    assert R._calc_days('') is None


def test_calc_days_across_leap_day_counts_calendar_days():
    assert R._calc_days('2026-02-28') == (TODAY - date(2026, 2, 28)).days == 107


# ------------------------------------------------------------ resolve
def test_resolve_returns_unavailable_when_inputs_missing():
    for crop, pd in (('tomato', None), ('tomato', ''), ('', '2026-06-01'), (None, '2026-06-01')):
        r = R.resolve(crop, pd)
        assert r == {'growth_stage': None, 'days_after_planting': None,
                     'optimal_ranges': None, 'growth_stage_source': 'unavailable'}


def test_resolve_returns_unavailable_for_unparsable_date():
    r = R.resolve('tomato', 'yesterday')
    assert r['growth_stage'] is None and r['growth_stage_source'] == 'unavailable'
    assert r['days_after_planting'] is None


def test_resolve_static_source_when_no_setpoints_available(no_setpoints):
    r = R.resolve('tomato', _planted(40))
    assert r['days_after_planting'] == 40
    assert r['growth_stage'] == 'flowering'
    assert r['growth_stage_source'] == 'static'
    assert r['optimal_ranges'] is None


def test_resolve_merges_ext_setpoints_into_optimal_ranges(monkeypatch):
    from aot.ai.context.ext.smartfarm_client import ExtSmartfarmClient
    asked = []
    sp = {'opt_temp_min': 18, 'opt_temp_max': 26, 'opt_humidity_min': 60, 'opt_humidity_max': 80,
          'opt_co2_min': 400, 'opt_co2_max': 1000, 'opt_light_min': 100, 'opt_light_max': 500}
    monkeypatch.setattr(ExtSmartfarmClient, 'get_setpoint',
                        classmethod(lambda cls, c, s: asked.append((c, s)) or sp))
    r = R.resolve('paprika', date(2026, 5, 1))
    assert asked == [('paprika', r['growth_stage'])]
    assert r['growth_stage_source'] == 'ext_kr_01'
    assert r['optimal_ranges'] == {'temperature': [18, 26], 'humidity': [60, 80],
                                   'co2': [400, 1000], 'light': [100, 500]}


def test_resolve_keeps_static_stage_when_setpoint_lookup_fails(monkeypatch, caplog):
    from aot.ai.context.ext.smartfarm_client import ExtSmartfarmClient

    def boom(cls, c, s):
        raise RuntimeError('cache down')
    monkeypatch.setattr(ExtSmartfarmClient, 'get_setpoint', classmethod(boom))
    r = R.resolve('lettuce', _planted(30))
    assert r['growth_stage'] == 'harvest' and r['growth_stage_source'] == 'static'
    assert r['optimal_ranges'] is None


def test_resolve_keeps_static_when_setpoint_row_is_missing_a_field(monkeypatch):
    from aot.ai.context.ext.smartfarm_client import ExtSmartfarmClient
    monkeypatch.setattr(ExtSmartfarmClient, 'get_setpoint',
                        classmethod(lambda cls, c, s: {'opt_temp_min': 1}))
    r = R.resolve('tomato', _planted(3))
    assert r['growth_stage_source'] == 'static' and r['optimal_ranges'] is None


def test_resolve_future_planting_date_reports_negative_days_and_first_stage(no_setpoints):
    r = R.resolve('tomato', (TODAY + timedelta(days=3)).isoformat())
    assert r['days_after_planting'] == -3
    assert r['growth_stage'] == 'transplant'


def test_resolve_on_planting_day_itself_is_day_zero(no_setpoints):
    r = R.resolve('spinach', TODAY.isoformat())
    assert r['days_after_planting'] == 0 and r['growth_stage'] == 'seedling'
