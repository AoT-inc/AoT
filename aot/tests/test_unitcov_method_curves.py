# coding=utf-8
"""`aot/utils/method.py` — 기간형(Duration)·하루 다점(DailyMultiPoint) 설정점 곡선과 주차 계산.

PID·환경 코디네이터가 목표값을 이 곡선에서 읽는다. 구간 경계·반복·주차 보간·시간대 해석이 틀리면 목표가
엉뚱한 시각에 적용된다. DB 행은 `filter().all()/first()` 만 흉내 내는 가짜로 넘긴다. 시각은 모두 주입한다.
"""
import datetime
import json
import logging
from types import SimpleNamespace

import pytest

from aot.utils import method as M
from aot.utils.timekit import wall_to_utc

UTC = datetime.timezone.utc
START = datetime.datetime(2026, 12, 1, 0, 0, tzinfo=UTC)


class _Rows:
    """`MethodData` 질의 흉내 — 이 시험의 행에는 출력 지정 행이 없으므로 filter 는 그대로 돌려준다."""

    def __init__(self, rows):
        self.rows = list(rows)

    def filter(self, *_a, **_k):
        return self

    def all(self):
        return list(self.rows)

    def first(self):
        return self.rows[0] if self.rows else None


def _row(duration_sec, start, end=None, duration_end=None, points_json=None):
    return SimpleNamespace(duration_sec=duration_sec, setpoint_start=start, setpoint_end=end,
                           duration_end=duration_end, points_json=points_json, output_id=None)


def _duration(rows):
    meth = SimpleNamespace(unique_id='m1', method_type='Duration', name='ramp')
    return M.DurationMethod(meth, _Rows(rows), logging.getLogger('unitcov.method'))


def at(seconds):
    return START + datetime.timedelta(seconds=seconds)


class TestDurationMethod:
    ROWS = [_row(600, 20.0, 30.0), _row(300, 30.0), _row(600, 30.0, 18.0)]

    @pytest.mark.parametrize('sec,expected', [
        (0, 20.0), (300, 25.0), (599, pytest.approx(29.9833, abs=1e-3)),
        (600, 30.0), (899, 30.0), (900, 30.0), (1200, 24.0), (1499, pytest.approx(18.02, abs=1e-2)),
    ])
    def test_ramps_hold_and_descend(self, sec, expected):
        sp, ended = _duration(self.ROWS).calculate_setpoint(at(sec), START)
        assert sp == expected and ended is False

    def test_single_cycle_ends(self):
        assert _duration(self.ROWS).calculate_setpoint(at(1500), START) == (None, True)

    def test_repeat_forever_wraps_the_cycle(self):
        rows = self.ROWS + [_row(0, 0.0, duration_end=0)]
        m = _duration(rows)
        assert m.calculate_setpoint(at(1500 + 300), START) == (25.0, False)
        assert m.determine_end_time(START) == datetime.datetime.max

    def test_repeat_for_a_limited_total_time(self):
        rows = self.ROWS + [_row(0, 0.0, duration_end=2000)]
        m = _duration(rows)
        assert m.calculate_setpoint(at(1800), START) == (25.0, False)
        assert m.calculate_setpoint(at(2000), START) == (None, True)
        assert m.determine_end_time(START) == at(2000)

    def test_end_time_without_repeat_is_cycle_length(self):
        assert _duration(self.ROWS).determine_end_time(START) == at(1500)

    def test_start_in_the_future_uses_the_first_value_not_the_cycle_length(self):
        sp, ended = _duration(self.ROWS).calculate_setpoint(at(-3600), START)
        assert (sp, ended) == (20.0, False)

    @pytest.mark.parametrize('start', [None, '', 'not a time'])
    def test_unreadable_start_returns_no_setpoint(self, start):
        assert _duration(self.ROWS).calculate_setpoint(at(10), start) == (None, False)

    def test_naive_stored_start_is_utc(self):
        sp, _ = _duration(self.ROWS).calculate_setpoint(at(300), '2026-12-01 00:00:00')
        assert sp == 25.0

    def test_repeat_row_with_no_cycle_does_not_divide_by_zero(self):
        m = _duration([_row(0, 0.0, duration_end=0)])
        assert m.calculate_setpoint(at(10), START) == (None, False)

    def test_plot_skips_the_repeat_row(self):
        rows = self.ROWS + [_row(0, 0.0, duration_end=0)]
        assert _duration(rows).get_plot() == [[0, 20.0], [600, 30.0], [600, 30.0], [900, 30.0],
                                              [900, 30.0], [1500, 18.0]]


class TestWeeksElapsed:
    def test_date_only_start_is_local_midnight(self):
        when = wall_to_utc('2026-12-15 00:00', 'Asia/Seoul')
        assert M.weeks_elapsed_at('2026-12-01', when, 'Asia/Seoul') == pytest.approx(2.0)

    def test_dst_gap_counts_real_time(self):
        when = wall_to_utc('2026-03-15 00:00', 'America/New_York')
        w = M.weeks_elapsed_at(datetime.date(2026, 3, 1), when, 'America/New_York')
        assert w == pytest.approx((14 * 86400 - 3600) / (7 * 86400))

    def test_before_start_is_zero(self):
        when = wall_to_utc('2026-11-30 12:00', 'Asia/Seoul')
        assert M.weeks_elapsed_at('2026-12-01', when, 'Asia/Seoul') == 0.0

    @pytest.mark.parametrize('bad', [None, '', 'someday', 12345])
    def test_unreadable_start_is_none(self, bad):
        assert M.weeks_elapsed_at(bad, START) is None

    def test_unknown_tz_name_reads_as_utc(self):
        when = datetime.datetime(2026, 12, 8, 0, 0, tzinfo=UTC)
        assert M.weeks_elapsed_at('2026-12-01', when, 'Nowhere/Land') == pytest.approx(1.0)

    def test_local_noon_and_midnight(self):
        d = datetime.date(2026, 12, 20)
        assert M.local_noon(d, 'Asia/Seoul').astimezone(UTC) == datetime.datetime(2026, 12, 20, 3, tzinfo=UTC)
        assert M.local_midnight(d, 'Asia/Seoul').astimezone(UTC) == \
            datetime.datetime(2026, 12, 19, 15, tzinfo=UTC)
        assert M.local_noon(d) == datetime.datetime(2026, 12, 20, 12, tzinfo=UTC)


class TestCurveHelpers:
    @pytest.mark.parametrize('w,expected', [(-1, 1.0), (0, 1.0), (1, 1.5), (2, 2.0), (4, 3.0), (9, 4.0)])
    def test_interp_weeks(self, w, expected):
        assert M._interp_weeks([0, 2, 6], [1.0, 2.0, 4.0], w) == pytest.approx(expected)

    def test_interp_weeks_degenerate(self):
        assert M._interp_weeks([], [1.0], 3) == 0.0
        assert M._interp_weeks([0, 2, 6], [7.0], 3) == 7.0
        assert M._interp_weeks([0, 0, 6], [1.0, 2.0, 3.0], 0) == 1.0

    def test_linear_curve_and_clamping(self):
        pts = [{'t_sec': 0, 'value': 1.0, 'curve': 'linear'},
               {'t_sec': 43200, 'value': 2.0, 'curve': 'linear'},
               {'t_sec': 86400, 'value': 1.0, 'curve': 'linear'}]
        assert M._eval_curve(pts, 21600) == pytest.approx(1.5)
        assert M._eval_curve(pts, 64800) == pytest.approx(1.5)
        assert M._eval_curve(pts, -5) == 1.0 and M._eval_curve(pts, 90000) == 1.0
        assert M._eval_curve([], 100) == 0.0

    def test_smooth_curve_passes_through_points_and_stays_monotonic_between(self):
        pts = [{'t_sec': 0, 'value': 0.0, 'curve': 'smooth'},
               {'t_sec': 3600, 'value': 1.0, 'curve': 'smooth'},
               {'t_sec': 7200, 'value': 1.0, 'curve': 'smooth'},
               {'t_sec': 10800, 'value': 5.0, 'curve': 'smooth'}]
        assert M._eval_curve(pts, 3600) == 1.0
        samples = [M._eval_curve(pts, t) for t in range(3600, 7201, 300)]
        assert all(s == pytest.approx(1.0) for s in samples)        # 평평한 구간은 넘치지 않는다
        rise = [M._eval_curve(pts, t) for t in range(7200, 10801, 300)]
        assert rise == sorted(rise) and max(rise) <= 5.0

    def test_bezier_handle_sets_the_slope(self):
        flat = [{'t_sec': 0, 'value': 0.0, 'curve': 'bezier', 'handle_dt': 100.0, 'handle_dv': 0.0},
                {'t_sec': 1000, 'value': 1.0, 'curve': 'linear'}]
        steep = [dict(flat[0], handle_dv=1.0), flat[1]]
        assert M._eval_curve(flat, 100) < M._eval_curve(steep, 100)

    def test_migrate_v1_keyframes_to_v3(self):
        v1 = {'points': [{'point_id': 0, 't_sec': 0, 'value': 1.0, 'is_endpoint': True,
                          'keyframes': [{'week': 4, 'value': 2.0}]},
                         {'point_id': 1, 't_sec': 86400, 'value': 1.0, 'smooth': True}]}
        v3 = M._migrate_multipoint(v1)
        assert v3['version'] == 3 and v3['weeks'] == [0, 4]
        assert v3['points'][0]['values'] == [1.0, 2.0]
        assert v3['points'][1]['values'] == [1.0, 1.0]
        assert v3['points'][1]['curve'] == 'smooth'

    def test_migrate_v2_tangent_becomes_handle(self):
        v2 = {'version': 2, 'weeks': [0], 'points': [{'t_sec': 0, 'values': [1], 'tangent': 0.001}]}
        p = M._migrate_multipoint(v2)['points'][0]
        assert (p['curve'], p['handle_dt'], p['handle_dv']) == ('linear', 5400.0, pytest.approx(5.4))

    def test_legacy_keyframe_resolver(self):
        pts = [{'t_sec': 3600, 'value': 1.0, 'keyframes': [{'week': 2, 't_sec': 7200, 'value': 3.0}]},
               {'t_sec': 0, 'value': 0.5, 'is_endpoint': True,
                'keyframes': [{'week': 0, 't_sec': 0, 'value': 0.5}, {'week': 2, 't_sec': 999, 'value': 1.5}]},
               {'t_sec': 86400, 'value': 9.0}]
        out = M._resolve_points_at(pts, 1.0)
        assert [(p['t_sec'], p['value']) for p in out] == [(0, 1.0), (5400, 2.0), (86400, 9.0)]
        late = M._resolve_points_at(pts, 5.0)
        assert [(p['t_sec'], p['value']) for p in late] == [(0, 1.5), (7200, 3.0), (86400, 9.0)]


def _multipoint(data):
    meth = SimpleNamespace(unique_id='m2', method_type='DailyMultiPoint', name='vpd')
    rows = _Rows([_row(0, 0.0, points_json=json.dumps(data) if data is not None else None)])
    return M.DailyMultiPointMethod(meth, rows, logging.getLogger('unitcov.method'))


V3 = {'version': 3, 'weeks': [0, 2],
      'points': [{'t_sec': 0, 'values': [0.6, 1.0], 'curve': 'linear'},
                 {'t_sec': 43200, 'values': [1.2, 1.6], 'curve': 'linear'},
                 {'t_sec': 86400, 'values': [0.6, 1.0], 'curve': 'linear'}]}


class TestDailyMultiPoint:
    def test_local_time_of_day_and_week_interpolation(self):
        m = _multipoint(V3)
        noon_seoul = wall_to_utc('2026-12-20 12:00', 'Asia/Seoul')
        assert m.calculate_setpoint(noon_seoul.timestamp(), weeks_elapsed=1.0,
                                    facility_tz='Asia/Seoul') == (pytest.approx(1.4), False)
        six_am = wall_to_utc('2026-12-20 06:00', 'Asia/Seoul')
        assert m.calculate_setpoint(six_am, weeks_elapsed=0.0,
                                    facility_tz='Asia/Seoul')[0] == pytest.approx(0.9)

    def test_dst_local_clock_is_used(self):
        m = _multipoint(V3)
        noon_ny_summer = wall_to_utc('2026-07-01 12:00', 'America/New_York')
        assert m.calculate_setpoint(noon_ny_summer.timestamp(), weeks_elapsed=0.0,
                                    facility_tz='America/New_York')[0] == pytest.approx(1.2)

    def test_unknown_timezone_falls_back_to_utc_and_warns(self, caplog):
        m = _multipoint(V3)
        noon_utc = datetime.datetime(2026, 12, 20, 12, tzinfo=UTC)
        with caplog.at_level(logging.WARNING, logger='unitcov.method'):
            sp, _ = m.calculate_setpoint(noon_utc.timestamp(), weeks_elapsed=0.0, facility_tz='Mars/Base')
        assert sp == pytest.approx(1.2)
        assert any('Mars/Base' in r.getMessage() for r in caplog.records)

    def test_weeks_from_start_time_and_cache_follows_fractional_week(self):
        m = _multipoint(V3)
        now = datetime.datetime(2026, 12, 8, 0, 0, tzinfo=UTC)
        assert m.calculate_setpoint(now, method_start_time=START)[0] == pytest.approx(0.8)   # 1주차
        assert m.calculate_setpoint(now, weeks_elapsed=2.0)[0] == pytest.approx(1.0)
        assert m.calculate_setpoint(now, method_start_time='2026-12-01T00:00:00+00:00')[0] == \
            pytest.approx(0.8)

    def test_bad_or_missing_points_json_uses_flat_default(self):
        assert _multipoint(None).calculate_setpoint(0.0, weeks_elapsed=0)[0] == 0.8
        meth = SimpleNamespace(unique_id='m', method_type='DailyMultiPoint', name='x')
        bad = M.DailyMultiPointMethod(meth, _Rows([_row(0, 0.0, points_json='{broken')]), None)
        assert bad.calculate_setpoint(0.0, weeks_elapsed=0)[0] == 0.8

    def test_plot_has_one_series_per_keyframe_week(self):
        series = _multipoint(V3).get_plot(max_points_x=4)
        assert [s['week'] for s in series] == [0, 2]
        assert series[1]['data'][2] == [43200 * 1000, pytest.approx(1.6)]


class TestFactoryAndFormulas:
    def test_unknown_type_falls_back_to_abstract(self, caplog):
        meth = SimpleNamespace(unique_id='m', method_type='Nope', name='x')
        h = M.create_method_handler(meth, _Rows([]), logging.getLogger('unitcov.method'))
        assert type(h) is M.AbstractMethod
        assert h.determine_end_time(START) == datetime.datetime.max

    def test_known_type(self):
        meth = SimpleNamespace(unique_id='m', method_type='Duration', name='x')
        assert isinstance(M.create_method_handler(meth, _Rows([])), M.DurationMethod)

    def test_sine(self):
        assert M.sine_wave_y_out(2.0, 1.0, 0.0, 10.0, 90.0) == pytest.approx(12.0)
        assert M.sine_wave_y_out(2.0, 1.0, 90.0, 10.0, 90.0) == pytest.approx(10.0)
        with pytest.raises(Exception):
            M.sine_wave_y_out(1, 1, 0, 0, None)

    def test_parse_db_time(self):
        assert M.parse_db_time('2026-12-01 03:04:05') == datetime.datetime(2026, 12, 1, 3, 4, 5)
        assert M.parse_db_time('garbage', 'dflt') == 'dflt'
