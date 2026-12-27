# coding=utf-8
"""`aot/twin/forecast.py` — 예보 '리드 사다리' 설정·읽기.

예보 입력은 받은 시각에 k 일 뒤 값을 채널 k 에 쓴다. 대상 날짜 계산이 하루 밀리거나 낡은 값을 걸러내지 못하면
트윈이 내일 비를 오늘에 넣는다. 계열 읽기는 채널 → `Series` 를 돌려주는 가짜 출처로 대신한다.
"""
import math

import pytest

from aot.twin import forecast as F
from aot.twin.types import Series

DAY = 86400.0
TZ = 9 * 3600.0                     # 구획 현지 = UTC+9
TODAY = 20_442                      # 2025-12-20 의 일 번호
NOW = TODAY * DAY - TZ + 6 * 3600   # 오늘 현지 06:00


class FakeSource:
    def __init__(self, by_channel, fail=()):
        self.by_channel = by_channel
        self.fail = set(fail)
        self.calls = []

    def read_series(self, ref, max_age_s, now):
        self.calls.append((ref.unique_id, ref.channel, max_age_s))
        if ref.channel in self.fail:
            raise RuntimeError('influx down')
        times, values = self.by_channel.get(ref.channel, ([], []))
        return Series(list(times), list(values))


def _cfg(**groups):
    base = {'rain': {'unique_id': 'fc', 'unit': 'mm', 'channels': [0, 1, 2]}}
    base.update(groups)
    return {'forecast': base}


class TestParse:
    def test_absent_config_is_not_wired(self):
        assert F.parse({}) == {}
        assert F.parse({'forecast': None}) == {}

    def test_groups_refs_and_uncertainty_defaults(self):
        g = F.parse(_cfg(et0={'unique_id': 'fc', 'unit': 'mm', 'channels': [8, None, 10],
                              'scale': '0.5'}))
        assert set(g) == {'rain', 'et0'}
        assert {k: r.channel for k, r in g['et0'].refs.items()} == {0: 8, 2: 10}
        assert g['et0'].scale == 0.5
        assert (g['rain'].log_sd, g['rain'].log_sd_per_day, g['rain'].log_sd_max) == \
            (F.DEFAULT_LOG_SD, F.DEFAULT_LOG_SD_PER_DAY, F.DEFAULT_LOG_SD_MAX)

    @pytest.mark.parametrize('opts', [
        {'forecast': 'rain'},
        {'forecast': {'rain': {'unit': 'mm', 'channels': [0]}}},
        {'forecast': {'rain': {'unique_id': 'x', 'unit': 'mm', 'channels': [None, None]}}},
        {'forecast': {'snow': {'unique_id': 'x', 'unit': 'cm', 'channels': [0]}}},
        {'forecast': {'rain': {'unique_id': 'x', 'unit': 'mm', 'channels': 5}}},
    ])
    def test_bad_configs_raise(self, opts):
        with pytest.raises(F.ForecastConfigError):
            F.parse(opts)


class TestLadder:
    def test_target_day_is_local_issue_day_plus_lead_and_latest_issue_wins(self):
        g = F.parse(_cfg())['rain']
        early, late = NOW - 5 * 3600, NOW - 3600
        src = FakeSource({0: ([early, late], [1.0, 2.0]),           # 오늘: 늦게 받은 2.0
                          1: ([late], [5.0]),                        # 내일
                          2: ([early], [7.0])})                      # 모레
        best = F.ladder_with_times(g, src, NOW, TZ, 36 * 3600)
        assert best == {TODAY: (late, 2.0), TODAY + 1: (late, 5.0), TODAY + 2: (early, 7.0)}

    def test_overlapping_leads_pick_the_newest_issue_for_a_day(self):
        g = F.parse(_cfg())['rain']
        yesterday_issue = NOW - DAY
        src = FakeSource({1: ([yesterday_issue], [9.0]),             # 어제 받은 '내일' = 오늘
                          0: ([NOW - 60], [3.0])})                   # 오늘 받은 '오늘'
        best = F.ladder_with_times(g, src, NOW, TZ, 36 * 3600)
        assert best[TODAY] == (NOW - 60, 3.0)

    def test_local_midnight_decides_the_issue_day(self):
        g = F.parse(_cfg())['rain']
        before_midnight = TODAY * DAY - TZ - 60                     # 어제 현지 23:59
        src = FakeSource({0: ([before_midnight], [4.0])})
        assert set(F.ladder_with_times(g, src, NOW, TZ, 36 * 3600)) == {TODAY - 1}
        assert set(F.ladder_with_times(g, src, NOW, 0.0, 36 * 3600)) == {TODAY - 1}
        src2 = FakeSource({0: ([TODAY * DAY - TZ + 60], [4.0])})    # 오늘 현지 00:01
        assert set(F.ladder_with_times(g, src2, NOW, TZ, 36 * 3600)) == {TODAY}

    def test_stale_future_and_non_finite_values_are_dropped(self):
        g = F.parse(_cfg())['rain']
        src = FakeSource({0: ([NOW - 37 * 3600, NOW + 61, NOW - 10, NOW - 20],
                              [1.0, 2.0, math.nan, None])})
        assert F.ladder_with_times(g, src, NOW, TZ, 36 * 3600) == {}

    def test_read_failure_of_one_lead_does_not_stop_the_others(self):
        g = F.parse(_cfg())['rain']
        src = FakeSource({1: ([NOW - 60], [5.0])}, fail={0})
        assert F._ladder(g, src, NOW, TZ, 36 * 3600) == {TODAY + 1: 5.0}


class TestLoad:
    def test_full_load_scales_clamps_drops_past_and_means_temperature(self):
        opts = _cfg(
            rain={'unique_id': 'fc', 'unit': 'mm', 'channels': [0, 1], 'scale': 2.0},
            et0={'unique_id': 'fc', 'unit': 'mm', 'channels': [10, 11]},
            t_max={'unique_id': 'fc', 'unit': 'C', 'channels': [20, 21]},
            t_min={'unique_id': 'fc', 'unit': 'C', 'channels': [30]})
        t = NOW - 60
        src = FakeSource({0: ([t], [1.5]), 1: ([t], [-1.0]), 10: ([t], [3.0]), 11: ([t], [4.0]),
                          20: ([t], [25.0]), 21: ([t], [27.0]), 30: ([t], [15.0])})
        fc = F.load(opts, src, NOW, TZ, TODAY)
        assert fc.rain_mm == {TODAY: 3.0, TODAY + 1: 0.0}
        assert fc.et0_mm == {TODAY: 3.0, TODAY + 1: 4.0}
        assert fc.t_mean == {TODAY: 20.0}              # 내일은 최저가 없다
        assert fc.notes == []
        assert {c[2] for c in src.calls} == {36 * 3600.0}

    def test_max_age_and_timezone_override(self):
        opts = _cfg()
        opts['forecast']['max_age_h'] = 2
        src = FakeSource({0: ([NOW - 3 * 3600, NOW - 3600], [1.0, 2.0])})
        assert F.load(opts, src, NOW, TZ, TODAY).rain_mm == {TODAY: 2.0}     # 3시간 전 값은 낡음
        # 예보 입력의 날짜 기준이 UTC 면 현지 오전 5시 발표는 UTC 로 '어제' 다 → 지난 날로 버린다
        assert F.load(opts, src, NOW, TZ, TODAY, tz_override=0.0).rain_mm == {}

    def test_days_before_today_are_dropped(self):
        src = FakeSource({0: ([NOW - DAY], [1.0])})
        fc = F.load(_cfg(), src, NOW, TZ, TODAY)
        assert fc.rain_mm == {}
        assert fc.notes and '비' in fc.notes[0]

    def test_no_forecast_configured(self):
        fc = F.load({}, FakeSource({}), NOW, TZ, TODAY)
        assert fc.rain_mm == {} and fc.rain_groups is None and fc.notes == []

    def test_rain_log_sd_grows_with_lead_and_is_capped(self):
        opts = _cfg(rain={'unique_id': 'fc', 'unit': 'mm', 'channels': [0], 'log_sd': 0.3,
                          'log_sd_per_day': 0.1, 'log_sd_max': 0.55})
        fc = F.load(opts, FakeSource({}), NOW, TZ, TODAY)
        assert fc.rain_log_sd(0) == pytest.approx(0.3)
        assert fc.rain_log_sd(2) == pytest.approx(0.5)
        assert fc.rain_log_sd(10) == pytest.approx(0.55)
        assert fc.rain_log_sd(-3) == pytest.approx(0.3)
        assert F.Forecast().rain_log_sd(5, default=0.42) == 0.42

    def test_coverage_days(self):
        fc = F.Forecast(rain_mm={TODAY: 0.0, TODAY + 1: 1.0, TODAY + 9: 2.0, TODAY - 1: 5.0})
        assert F.coverage_days(fc, TODAY, 7) == 2


class TestLadderFromChannels:
    def test_builds_groups_from_channel_metadata(self):
        chans = [
            {'channel': 0, 'measurement': 'precipitation', 'unit': 'mm', 'lead_d': 0, 'daily_stat': 'sum'},
            {'channel': 1, 'measurement': 'precipitation', 'unit': 'mm', 'lead_d': 2, 'daily_stat': 'sum'},
            {'channel': 5, 'measurement': 'temperature', 'unit': 'C', 'lead_d': 0, 'daily_stat': 'max'},
            {'channel': 6, 'measurement': 'temperature', 'unit': 'C', 'lead_d': 0, 'daily_stat': 'min',
             'enabled': False},
            {'channel': 7, 'measurement': 'temperature', 'unit': 'C', 'lead_d': None, 'daily_stat': 'max'},
            {'channel': 8, 'measurement': 'humidity', 'unit': 'percent', 'lead_d': 0, 'daily_stat': 'max'},
        ]
        cfg, notes = F.ladder_from_channels('fc-1', chans,
                                            extra={'max_age_h': 24, 'rain': {'scale': 1.2, 'channels': [9]},
                                                   'input': 'drop-me'})
        assert cfg == {
            'max_age_h': 24,
            'rain': {'scale': 1.2, 'unique_id': 'fc-1', 'unit': 'mm', 'channels': [0, None, 1]},
            't_max': {'unique_id': 'fc-1', 'unit': 'C', 'channels': [5]},
        }
        assert notes == []
        assert set(F.parse({'forecast': cfg})) == {'rain', 't_max'}     # 결과는 다시 유효한 설정

    def test_converted_units_are_refused_with_a_note(self):
        chans = [{'channel': 0, 'measurement': 'rain', 'unit': 'in', 'lead_d': 0, 'daily_stat': 'sum'},
                 {'channel': 1, 'measurement': 'evapotranspiration', 'unit': 'mm', 'lead_d': 0,
                  'daily_stat': 'sum'}]
        cfg, notes = F.ladder_from_channels('fc', chans)
        assert set(cfg) == {'et0'}
        assert any("'in'" in n for n in notes) and any('비' in n for n in notes)

    def test_nothing_usable(self):
        cfg, notes = F.ladder_from_channels('fc', [])
        assert cfg is None and len(notes) == 1
        assert F.ladder_from_channels('fc', None)[0] is None
