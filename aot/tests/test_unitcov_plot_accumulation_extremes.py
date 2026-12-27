# coding=utf-8
"""`aot/space/plot_accumulation.py` — 적산온도(GDD)의 일별 최고·최저 접기.

Influx 창 라벨은 구간의 **오른쪽 경계**이고 하루는 **현지 달력의 하루**다. 이 둘을 놓치면 새벽 최저기온이
전날로 가 짝이 어긋나고 GDD 가 틀린다(쿠마모토 실측 270.4 대 292.0). Influx 는 시간별 max/min 표를 돌려주는
가짜로 대신한다.
"""
import datetime

import pytest
import pytz

from aot.space import plot_accumulation as PA

SEOUL = pytz.timezone('Asia/Seoul')
NY = pytz.timezone('America/New_York')
UTC = datetime.timezone.utc


class _Rec:
    def __init__(self, t, v):
        self._t, self._v = t, v

    def get_time(self):
        return self._t

    def get_value(self):
        return self._v


class _Table:
    def __init__(self, recs):
        self.records = recs


def _hourly(tz, day, temps):
    """현지 `day` 0시부터 시간별 값 → 오른쪽 경계 라벨(UTC)의 기록."""
    start = tz.localize(datetime.datetime.combine(day, datetime.time()))
    return [_Rec((start + datetime.timedelta(hours=i + 1)).astimezone(UTC), v) for i, v in enumerate(temps)]


@pytest.fixture
def fake_influx(monkeypatch):
    calls = []

    def install(by_fn):
        def query_string(unit, device_id, **kw):
            calls.append((unit, device_id, kw))
            got = by_fn[kw['group_fn']]
            if isinstance(got, Exception):
                raise got
            return [_Table(got)]
        import aot.utils.influx as influx
        monkeypatch.setattr(influx, 'query_string', query_string)
        return calls
    return install


class TestQueryDailyExtremes:
    def test_hourly_records_fold_into_local_days(self, fake_influx):
        d1 = datetime.date(2026, 12, 18)
        temps1 = [2.0] * 6 + [5.0] * 12 + [3.0] * 6            # 최저 2(새벽) 최고 5
        temps2 = [-1.0] * 6 + [8.0] * 12 + [0.0] * 6
        recs = _hourly(SEOUL, d1, temps1) + _hourly(SEOUL, d1 + datetime.timedelta(days=1), temps2)
        calls = fake_influx({'max': recs, 'min': recs})
        out = PA._query_daily_extremes('dev', 0, 'temperature', 's', 'e', SEOUL, 3600)
        assert out == {d1: (5.0, 2.0), d1 + datetime.timedelta(days=1): (8.0, -1.0)}
        assert [c[2]['group_fn'] for c in calls] == ['max', 'min']
        assert calls[0][2]['group_sec'] == 3600 and calls[0][0] == 'C'

    def test_early_morning_minimum_stays_on_its_own_local_day(self, fake_influx):
        d = datetime.date(2026, 12, 18)
        # 현지 05~06시 최저 — UTC 로는 전날 20~21시다
        recs = _hourly(SEOUL, d, [10.0] * 5 + [-3.0] + [10.0] * 18)
        fake_influx({'max': recs, 'min': recs})
        out = PA._query_daily_extremes('dev', 0, 'temperature', 's', 'e', SEOUL, 3600)
        assert out == {d: (10.0, -3.0)}

    def test_fall_back_day_in_new_york(self, fake_influx):
        d = datetime.date(2026, 11, 1)                           # 25 시간
        recs = _hourly(NY, d, [float(i) for i in range(25)])
        fake_influx({'max': recs, 'min': recs})
        assert PA._query_daily_extremes('dev', 0, 'temperature', 's', 'e', NY, 3600) == {d: (24.0, 0.0)}

    def test_day_with_only_max_is_dropped_and_bad_values_skipped(self, fake_influx):
        d = datetime.date(2026, 12, 18)
        recs = _hourly(SEOUL, d, [5.0, 'bad', None])
        fake_influx({'max': recs, 'min': []})
        assert PA._query_daily_extremes('dev', 0, 'temperature', 's', 'e', SEOUL, 3600) == {}

    def test_query_failure_is_empty(self, fake_influx):
        fake_influx({'max': RuntimeError('down'), 'min': []})
        assert PA._query_daily_extremes('dev', 0, 'temperature', 's', 'e', SEOUL, 3600) == {}


class TestLocalDayOf:
    def test_start_and_end_bounds(self):
        assert PA._local_day_of('2026-12-17T15:00:00Z', SEOUL) == datetime.date(2026, 12, 18)
        assert PA._local_day_of('2026-12-19T15:00:00Z', SEOUL, back=True) == datetime.date(2026, 12, 19)

    def test_malformed_raises(self):
        with pytest.raises(ValueError):
            PA._local_day_of('2026-12-17 15:00', SEOUL)
