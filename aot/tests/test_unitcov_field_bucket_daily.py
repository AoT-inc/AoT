# coding=utf-8
"""`aot/twin/models/field_bucket.py` — 노지 물 수지 트윈의 일 단위 접기(순수 함수).

비·기온·물 깊이 계열을 **현지 날짜**로 접는 규칙이다. 하루가 밀리면 어제 비가 그제에 들어가 토양수분 예측이
하루 어긋난다. 서머타임이 있는 시간대(America/New_York)와 없는 시간대(Asia/Seoul)를 함께 본다.
"""
import math
from types import SimpleNamespace

import pytest

from aot.functions.utils.field_twin import forcing as fz
from aot.functions.utils.water_net.result import CLOSE_GRACE_S
from aot.twin.models import field_bucket as FB
from aot.utils.timekit import wall_to_utc

SEOUL = 'Asia/Seoul'
NY = 'America/New_York'
H = 3600.0


def ts(wall, where):
    return wall_to_utc(wall, where).timestamp()


def day(y, m, d):
    return fz.day_number(y, m, d)


class TestSensorless:
    def test_no_theta_defaults_to_predict(self):
        spec = SimpleNamespace(inputs={'rain': 'x'}, options={})
        assert FB.sensorless(spec) is True

    def test_off_option_disables(self):
        spec = SimpleNamespace(inputs={}, options={'sensorless': 'off'})
        assert FB.sensorless(spec) is False

    def test_with_theta_sensor_is_not_sensorless(self):
        spec = SimpleNamespace(inputs={'theta': 'x'}, options={})
        assert FB.sensorless(spec) is False


class TestDayOf:
    def test_iso_date_and_datetime_prefix(self):
        assert FB._day_of('2026-07-01') == day(2026, 7, 1)
        assert FB._day_of('2026-07-01T23:59:59+09:00') == day(2026, 7, 1)

    def test_malformed_raises(self):
        with pytest.raises(ValueError):
            FB._day_of('07/01/2026')


class TestTzOffset:
    def test_explicit_zone_offsets(self):
        assert FB._tz_offset_s(SEOUL, ts('2026-07-01 12:00', SEOUL)) == 9 * H
        assert FB._tz_offset_s(NY, ts('2026-07-01 12:00', NY)) == -4 * H
        assert FB._tz_offset_s(NY, ts('2026-12-01 12:00', NY)) == -5 * H

    def test_unknown_zone_falls_back_to_utc(self):
        assert FB._tz_offset_s('Mars/Olympus', 0.0) == 0.0


class TestDailyRain:
    def test_hourly_mean_sum_averages_within_hour_then_sums(self):
        t0 = ts('2026-07-01 00:00', SEOUL)
        times = [t0 + 0, t0 + 900, t0 + 1800, t0 + H, t0 + 2 * H]
        vals = [1.0, 3.0, 2.0, 0.5, float('nan')]
        out = FB.daily_rain(times, vals, SEOUL, 'hourly_mean_sum', 4.0)
        assert out == {day(2026, 7, 1): pytest.approx((2.0 + 0.5) * 4.0)}

    def test_local_midnight_boundary_splits_days(self):
        t = ts('2026-07-01 23:30', SEOUL)
        out = FB.daily_rain([t, t + H], [1.0, 2.0], SEOUL, 'hourly_mean_sum', 1.0)
        assert out == {day(2026, 7, 1): 1.0, day(2026, 7, 2): 2.0}

    def test_same_instant_falls_on_different_dates_in_different_zones(self):
        t = ts('2026-07-01 23:30', SEOUL)          # = 2026-07-01 10:30 New York
        assert set(FB.daily_rain([t], [1.0], SEOUL, 'daily_sum', 1.0)) == {day(2026, 7, 1)}
        assert set(FB.daily_rain([t + 2 * H], [1.0], SEOUL, 'daily_sum', 1.0)) == {day(2026, 7, 2)}
        assert set(FB.daily_rain([t + 2 * H], [1.0], NY, 'daily_sum', 1.0)) == {day(2026, 7, 1)}

    def test_fall_back_repeated_hour_is_counted_twice(self):
        # 2026-11-01 New York: 01:00–02:00 이 두 번 있다(25시간). 시간마다 1 mm → 25 mm.
        start = ts('2026-11-01 00:00', NY)
        times = [start + i * H for i in range(25)]
        out = FB.daily_rain(times, [1.0] * 25, NY, 'hourly_mean_sum', 1.0)
        assert out == {day(2026, 11, 1): 25.0}

    def test_spring_forward_day_has_23_hours(self):
        start = ts('2026-03-08 00:00', NY)
        times = [start + i * H for i in range(23)]
        out = FB.daily_rain(times, [1.0] * 23, NY, 'hourly_mean_sum', 1.0)
        assert out == {day(2026, 3, 8): 23.0}

    def test_daily_sum_scales(self):
        t = ts('2026-07-01 06:00', SEOUL)
        out = FB.daily_rain([t, t + H, t + 2 * H], [1.0, None, 2.0], SEOUL, 'daily_sum', 0.5)
        assert out == {day(2026, 7, 1): 1.5}

    def test_daily_last_keeps_last_value_of_the_day(self):
        t = ts('2026-07-01 06:00', SEOUL)
        out = FB.daily_rain([t, t + H, t + 2 * H], [5.0, 7.0, math.inf], SEOUL, 'daily_last', 2.0)
        assert out == {day(2026, 7, 1): 14.0}

    def test_fixed_offset_seconds_are_accepted(self):
        t = ts('2026-07-01 23:30', SEOUL)
        assert set(FB.daily_rain([t], [1.0], 9 * H, 'daily_sum', 1.0)) == {day(2026, 7, 1)}

    def test_empty_series(self):
        assert FB.daily_rain([], [], SEOUL, 'hourly_mean_sum', 1.0) == {}


class TestDailyTemps:
    def _day_series(self, wall_day, where, hours, f):
        start = ts(wall_day + ' 00:00', where)
        return [start + i * H for i in range(hours)], [f(i) for i in range(hours)]

    def test_min_max_mean_of_hourly_means(self):
        times, vals = self._day_series('2026-07-01', SEOUL, 24, lambda i: 10.0 + i)
        out = FB.daily_temps(times, vals, SEOUL)
        assert out == {day(2026, 7, 1): (10.0, 33.0, pytest.approx(21.5))}

    def test_day_with_too_few_hours_is_dropped(self):
        times, vals = self._day_series('2026-07-01', SEOUL, 17, lambda i: 20.0)
        assert FB.daily_temps(times, vals, SEOUL) == {}
        assert FB.daily_temps(times, vals, SEOUL, min_hours=17) != {}

    def test_bad_values_do_not_enter_extremes(self):
        times, vals = self._day_series('2026-07-01', SEOUL, 24, lambda i: 20.0)
        vals[3] = 85.0
        vals[4] = None
        vals[5] = float('nan')
        vals[6] = -60.0
        out = FB.daily_temps(times, vals, SEOUL)
        assert out == {day(2026, 7, 1): (20.0, 20.0, 20.0)}

    def test_bad_values_reduce_hour_count(self):
        times, vals = self._day_series('2026-07-01', SEOUL, 20, lambda i: 20.0)
        vals[0] = vals[1] = vals[2] = None
        assert FB.daily_temps(times, vals, SEOUL) == {}

    def test_fall_back_day_counts_25_distinct_hours(self):
        times, vals = self._day_series('2026-11-01', NY, 25, lambda i: float(i))
        out = FB.daily_temps(times, vals, NY, min_hours=25)
        assert out[day(2026, 11, 1)][:2] == (0.0, 24.0)


class TestDailyDepth:
    def test_local_midnight_points_map_to_their_day_and_negative_clamps(self):
        tz = 9 * H
        t = ts('2026-07-01 00:00', SEOUL)
        out = FB.daily_depth([t, t + 86400, t + 2 * 86400], [3.0, -1.0, None], tz)
        assert out == {day(2026, 7, 1): 3.0, day(2026, 7, 2): 0.0}

    def test_dst_shifted_midnight_still_lands_on_its_own_day(self):
        # 지금 오프셋은 EST(-5h) 인데 여름 날의 현지 0시(EDT)는 한 시간 이르다.
        tz_now = -5 * H
        t_summer_midnight = ts('2026-07-01 00:00', NY)
        t_winter_midnight = ts('2026-12-01 00:00', NY)
        out = FB.daily_depth([t_summer_midnight, t_winter_midnight], [1.0, 2.0], tz_now)
        assert out == {day(2026, 7, 1): 1.0, day(2026, 12, 1): 2.0}


class TestClosable:
    def test_boundary(self):
        tz = 9 * H
        d = day(2026, 7, 1)
        edge = (d + 1) * 86400.0 - tz + CLOSE_GRACE_S + FB.CLOSE_LAG_S
        assert FB.closable(d, edge, tz) is True
        assert FB.closable(d, edge - 1, tz) is False

    def test_today_is_never_closable(self):
        now = ts('2026-07-01 23:59', SEOUL)
        assert FB.closable(day(2026, 7, 1), now, 9 * H) is False
