# coding=utf-8
"""노지 트윈의 입력 쪽 순수 함수 — 토성·작물 파라미터, 일 격자 외생 입력(forcing), 센서 유효성(validity).

이 값들이 틀리면 예보 구획의 물 수지 시작점이 어긋난다. 현지 날짜 경계(서울·뉴욕 서머타임)와 FAO-56 기준값으로 본다.
"""
import dataclasses
import math

import numpy as np
import pytest

from aot.functions.utils.field_twin import forcing as fz
from aot.functions.utils.field_twin import params as P
from aot.functions.utils.field_twin import validity as V
from aot.utils.timekit import wall_to_utc

SEOUL = 'Asia/Seoul'
NY = 'America/New_York'
H = 3600.0


def ts(wall, where):
    return wall_to_utc(wall, where).timestamp()


# ── params ────────────────────────────────────────────────────────────────────

class TestNearestTexture:
    def test_returns_exact_texture_with_zero_distance(self):
        t = P.TEXTURES['loam']
        name, d = P.nearest_texture(t.theta_fc, t.tau_drain_d)
        assert name == 'loam'
        assert d == pytest.approx(0.0, abs=1e-12)

    @pytest.mark.parametrize('tex', sorted(P.TEXTURES))
    def test_every_table_row_maps_to_itself(self, tex):
        t = P.TEXTURES[tex]
        # θwp 까지 주면 거리 0 으로 자기 자신이어야 한다(표 안에서 θfc·τ·θwp 조합이 서로 겹치지 않는다)
        name, d = P.nearest_texture(t.theta_fc, t.tau_drain_d, t.theta_wp)
        assert (name, round(d, 9)) == (tex, 0.0)

    def test_wilting_point_breaks_a_tie_between_similar_textures(self):
        # silt_loam 과 silt 는 τ 가 같고 θfc 만 0.03 다르다. θfc 가 가운데면 θwp 가 가른다
        mid_fc = 0.305
        by_wp_low, _ = P.nearest_texture(mid_fc, 3.0, theta_wp=0.150)
        by_wp_high, _ = P.nearest_texture(mid_fc, 3.0, theta_wp=0.170)
        assert by_wp_low == 'silt_loam' and by_wp_high == 'silt'

    def test_non_positive_tau_is_floored_instead_of_raising(self):
        # log(0) 으로 터지면 안 된다 — 1e-3 로 바닥
        for tau in (0.0, -5.0):
            name, d = P.nearest_texture(0.12, tau)
            assert name == 'sand' and math.isfinite(d)

    def test_distance_grows_with_distance_from_every_row(self):
        _, near = P.nearest_texture(0.25, 2.0)
        _, far = P.nearest_texture(0.55, 100.0)
        assert far > near


class TestCropKcb:
    """FAO-56 그림 34 의 꺾은선: 초기 평탄 → 발달 직선 상승 → 중기 평탄 → 후기 직선 하강."""

    crop = P.CROPS['perilla']          # stage_days (15, 30, 40, 20), 0.15 / 1.05 / 0.25

    @pytest.mark.parametrize('dap,expected', [
        (-10, 0.15), (0, 0.15), (15, 0.15),               # 초기 끝점 포함
        (30, 0.15 + 0.9 * 15 / 30), (45, 1.05),            # 발달 중간, 발달 끝
        (60, 1.05), (85, 1.05),                            # 중기 끝점 포함
        (95, 1.05 + (0.25 - 1.05) * 10 / 20), (105, 0.25),  # 후기 중간, 후기 끝
        (500, 0.25),
    ])
    def test_piecewise_curve_values(self, dap, expected):
        assert self.crop.kcb(dap) == pytest.approx(expected)

    def test_curve_is_continuous_at_stage_boundaries(self):
        for b in (15.0, 45.0, 85.0, 105.0):
            assert self.crop.kcb(b + 1e-9) == pytest.approx(self.crop.kcb(b - 1e-9), abs=1e-6)

    def test_bare_soil_stays_flat(self):
        bare = P.CROPS['bare']
        assert {bare.kcb(d) for d in (0, 50, 1000)} == {0.10}


class TestSensorSpecAndPrior:
    @pytest.mark.parametrize('depth_cm,layer', [
        (0, 0), (5, 0), (9.99, 0), (10, 1), (20, 1), (29.99, 1), (30, 2), (45, 2), (59.9, 2),
        (60, 2), (150, 2),            # 맨 아래 경계 이상은 마지막 층
    ])
    def test_layer_for_depth_uses_half_open_layers(self, depth_cm, layer):
        assert P.SensorSpec.layer_for_depth(depth_cm) == layer

    def test_layer_for_depth_with_custom_edges(self):
        assert P.SensorSpec.layer_for_depth(25, edges_m=(0.0, 0.2, 0.4, 1.0)) == 1

    def test_with_cal_replaces_only_a_and_b(self):
        s = P.SensorSpec('s1', layer=2, r_sd=2.5)
        arr = np.array([1.0, 1.1])
        s2 = s.with_cal(arr, 3.0)
        assert s2.a is arr and s2.b == 3.0
        assert (s2.sensor_id, s2.layer, s2.r_sd) == ('s1', 2, 2.5)
        assert s.a == 1.0 and s.b == 0.0                      # 불변: 원본은 그대로

    def test_texture_class_falls_back_to_loam_for_unknown_name(self):
        assert P.FieldPrior(texture='peat').texture_class() == P.TEXTURES['loam']

    def test_texture_class_applies_known_overrides_and_ignores_unknown_keys(self):
        pr = P.FieldPrior(texture='sand', overrides={'theta_fc': 0.2, 'not_a_field': 9.0})
        t = pr.texture_class()
        assert t.theta_fc == 0.2 and t.theta_wp == P.TEXTURES['sand'].theta_wp
        assert P.TEXTURES['sand'].theta_fc == 0.12             # 표는 건드리지 않는다
        assert not hasattr(t, 'not_a_field')

    def test_texture_table_is_physically_ordered(self):
        for t in P.TEXTURES.values():
            assert 0 < t.theta_wp < t.theta_fc < t.theta_sat < 0.6


# ── forcing ───────────────────────────────────────────────────────────────────

class TestExtraterrestrialRadiationAndHargreaves:
    def test_ra_matches_fao56_example_8(self):
        # FAO-56 예 8: 위도 20°S, 9월 3일(일 246) Ra = 32.2 MJ m-2 day-1
        assert fz._ra(-20.0, 246) == pytest.approx(32.2, abs=0.2)

    def test_ra_is_zero_in_polar_night(self):
        # 북위 80°, 12월 21일 — 해가 뜨지 않는다. acos 인자를 -1..1 로 자르므로 0 이어야 한다
        assert fz._ra(80.0, 355) == pytest.approx(0.0, abs=1e-6)

    def test_ra_midnight_sun_is_positive_and_finite(self):
        assert 30.0 < fz._ra(80.0, 172) < 60.0

    def test_hargreaves_is_zero_when_there_is_no_diurnal_range(self):
        assert fz.hargreaves_et0(20.0, 20.0, 37.0, 200) == 0.0

    def test_hargreaves_inverted_temperatures_do_not_raise(self):
        # 최저>최고(센서 뒤바뀜) — sqrt 의 인자를 0 으로 막는다
        assert fz.hargreaves_et0(25.0, 15.0, 37.0, 200) == 0.0

    def test_hargreaves_equals_fao56_eq52(self):
        tmin, tmax, lat, doy = 14.0, 30.0, 37.5, 200
        expected = 0.0023 * (22.0 + 17.8) * math.sqrt(16.0) * 0.408 * fz._ra(lat, doy)
        assert fz.hargreaves_et0(tmin, tmax, lat, doy) == pytest.approx(expected)

    def test_hargreaves_summer_korean_value_is_plausible(self):
        assert 3.5 < fz.hargreaves_et0(21.0, 31.0, 37.5, 200) < 6.5

    def test_hargreaves_increases_with_temperature_range(self):
        a = fz.hargreaves_et0(18.0, 26.0, 37.5, 200)
        b = fz.hargreaves_et0(14.0, 30.0, 37.5, 200)
        assert b > a > 0

    def test_hargreaves_never_negative_in_deep_winter_cold(self):
        assert fz.hargreaves_et0(-40.0, -30.0, 37.5, 10) >= 0.0


class TestOffsetAt:
    def test_none_timezone_raises(self):
        with pytest.raises(ValueError):
            fz.offset_at(0.0, None)

    def test_numeric_offset_is_returned_as_float(self):
        assert fz.offset_at(123.0, 32400) == 32400.0

    def test_iana_name_follows_dst_at_that_instant(self):
        assert fz.offset_at(ts('2026-01-15 12:00', NY), NY) == -5 * H
        assert fz.offset_at(ts('2026-07-15 12:00', NY), NY) == -4 * H
        assert fz.offset_at(ts('2026-07-15 12:00', SEOUL), SEOUL) == 9 * H


class TestDailySum:
    def test_groups_by_local_day_not_utc_day(self):
        # 서울 2026-03-01 00:30 은 UTC 로는 2월 28일 15:30 이다
        pts = [(ts('2026-03-01 00:30', SEOUL), 2.0), (ts('2026-03-01 23:30', SEOUL), 3.0),
               (ts('2026-03-02 00:30', SEOUL), 7.0)]
        out = fz.daily_sum(pts, SEOUL)
        d1 = fz.day_number(2026, 3, 1)
        assert out == {d1: (5.0, 2), d1 + 1: (7.0, 1)}

    def test_skips_none_and_non_finite_values_and_applies_scale(self):
        t = ts('2026-03-01 10:00', SEOUL)
        out = fz.daily_sum([(t, 1.0), (t + H, None), (t + 2 * H, float('nan')), (t + 3 * H, float('inf')),
                            (t + 4 * H, 3.0)], SEOUL, scale=0.5)
        assert out == {fz.day_number(2026, 3, 1): (2.0, 2)}

    def test_empty_input_gives_empty_dict(self):
        assert fz.daily_sum([], SEOUL) == {}

    def test_new_york_spring_forward_day_has_23_hourly_points(self):
        # 2026-03-08 은 뉴욕 서머타임 시작 — 그날은 23 시간이다. 하루가 밀리면 24 로 센다
        start = ts('2026-03-08 00:00', NY)
        pts = [(start + i * H, 1.0) for i in range(24)]      # 24 시간(다음 날 01:00 까지)
        out = fz.daily_sum(pts, NY)
        d = fz.day_number(2026, 3, 8)
        assert out[d] == (23.0, 23) and out[d + 1] == (1.0, 1)

    def test_fixed_offset_seconds_are_accepted(self):
        out = fz.daily_sum([(0.0, 4.0)], 9 * 3600)            # 1970-01-01 09:00 현지
        assert out == {0: (4.0, 1)}

    def test_missing_tz_raises(self):
        with pytest.raises(ValueError):
            fz.daily_sum([(0.0, 1.0)])


class TestDayNumber:
    def test_epoch_anchor_and_roundtrip(self):
        assert fz.day_number(1970, 1, 1) == 0
        assert fz.day_number(1970, 1, 2) == 1
        d = fz.day_number(2024, 2, 29)
        assert str(fz.date_of(d)) == '2024-02-29'

    def test_negative_day_before_epoch(self):
        assert str(fz.date_of(-1)) == '1969-12-31'


class TestEt0Daily:
    @staticmethod
    def _power(**over):
        base = {'T2M_MAX': {'20260715': 31.0}, 'T2M_MIN': {'20260715': 22.0}, 'T2M': {'20260715': 26.0},
                'RH2M': {'20260715': 70.0}, 'WS2M': {'20260715': 2.0}, 'ALLSKY_SFC_SW_DWN': {'20260715': 20.0}}
        base.update(over)
        return base

    def test_uses_penman_monteith_when_all_variables_present(self):
        calls = []

        def pm(tm, tx, tn, rh, ws, rs, lat, elev, doy):
            calls.append((tm, tx, tn, rh, ws, rs, lat, elev, doy))
            return 4.2
        out = fz.et0_daily(self._power(), 37.5, 55.0, pm=pm)
        dn = fz.day_number(2026, 7, 15)
        assert out == {dn: (4.2, 'pm')}
        assert calls == [(26.0, 31.0, 22.0, 70.0, 2.0, 20.0, 37.5, 55.0, 196)]

    def test_negative_penman_monteith_is_clamped_to_zero(self):
        out = fz.et0_daily(self._power(), 37.5, pm=lambda *a: -0.3)
        assert list(out.values()) == [(0.0, 'pm')]

    def test_missing_radiation_falls_back_to_hargreaves_with_power_temperatures(self):
        out = fz.et0_daily(self._power(ALLSKY_SFC_SW_DWN={'20260715': -999.0}), 37.5, pm=lambda *a: 99.0)
        dn = fz.day_number(2026, 7, 15)
        assert out[dn][1] == 'hs'
        assert out[dn][0] == pytest.approx(fz.hargreaves_et0(22.0, 31.0, 37.5, 196))

    def test_sentinel_threshold_is_minus_900(self):
        # POWER 의 결측 표지는 -999. -900 이하는 결측, -899 는 값이다
        out = fz.et0_daily(self._power(WS2M={'20260715': -900.0}), 37.5, pm=lambda *a: 99.0)
        assert list(out.values())[0][1] == 'hs'
        out = fz.et0_daily(self._power(WS2M={'20260715': -899.0}), 37.5, pm=lambda *a: 1.0)
        assert list(out.values())[0][1] == 'pm'

    def test_missing_power_temperatures_use_station_fallback(self):
        dn = fz.day_number(2026, 7, 15)
        out = fz.et0_daily(self._power(T2M_MAX={'20260715': -999.0}), 37.5, pm=lambda *a: 99.0,
                           fallback_temps={dn: (20.0, 30.0)})
        assert out[dn][1] == 'hs_alt'
        assert out[dn][0] == pytest.approx(fz.hargreaves_et0(20.0, 30.0, 37.5, 196))

    def test_day_without_any_temperature_is_left_out(self):
        out = fz.et0_daily(self._power(T2M_MIN={'20260715': -999.0}), 37.5, pm=lambda *a: 1.0)
        assert out == {}

    def test_fallback_only_days_not_in_power_are_appended(self):
        dn = fz.day_number(2026, 7, 15)
        extra = fz.day_number(2026, 7, 16)
        out = fz.et0_daily(self._power(), 37.5, pm=lambda *a: 3.0, fallback_temps={extra: (21.0, 29.0), dn: (0.0, 1.0)})
        assert out[dn] == (3.0, 'pm')                          # POWER 가 있는 날은 관측소가 덮지 않는다
        assert out[extra][1] == 'hs_alt'

    def test_default_pm_is_the_nasa_power_reference_function(self):
        out = fz.et0_daily(self._power(), 37.5)
        et, how = list(out.values())[0]
        assert how == 'pm' and 3.0 < et < 8.0


# ── validity ──────────────────────────────────────────────────────────────────

def _day_series(date, values, step_min=60, where=SEOUL):
    t0 = ts(date + ' 00:00', where)
    return [t0 + i * step_min * 60.0 for i in range(len(values))], list(values)


class TestScreenSeries:
    def test_nan_range_and_ok_are_distinguished_per_point(self):
        t, v = _day_series('2026-07-01', [20.0 + (i % 5) for i in range(24)])
        v[3], v[4], v[5] = float('nan'), 85.0, -1.0
        ok, why = V.screen_series(t, v, tz_offset_s=SEOUL)
        assert why[3] == V.REASON_NAN and why[4] == V.REASON_RANGE and why[5] == V.REASON_RANGE
        assert not ok[3] and not ok[4] and not ok[5]
        assert ok.sum() == 21 and why.count(V.REASON_OK) == 21

    def test_range_bounds_are_inclusive(self):
        t, v = _day_series('2026-07-01', [0.0, 70.0] + [30.0 + i for i in range(10)])
        ok, why = V.screen_series(t, v, tz_offset_s=SEOUL)
        assert ok[0] and ok[1] and set(why) == {V.REASON_OK}

    def test_flat_day_is_dropped_as_a_whole(self):
        t, v = _day_series('2026-07-01', [3.7] * 24)          # 김제 온습도_N 의 고정값 ≈ 3.7 %
        ok, why = V.screen_series(t, v, tz_offset_s=SEOUL)
        assert not ok.any() and set(why) == {V.REASON_FLAT}

    def test_std_just_above_threshold_is_kept_and_just_below_is_flat(self):
        # 부동소수 때문에 정확히 0.1 은 피하고 양쪽에서 문턱을 끼운다
        above = [30.0] * 12 + [30.21] * 12                    # std = 0.105
        below = [30.0] * 12 + [30.19] * 12                    # std = 0.095
        t, v = _day_series('2026-07-01', above)
        assert V.screen_series(t, v, tz_offset_s=SEOUL)[0].all()
        t, v = _day_series('2026-07-01', below)
        ok, why = V.screen_series(t, v, tz_offset_s=SEOUL)
        assert not ok.any() and set(why) == {V.REASON_FLAT}

    def test_sparse_day_is_dropped_but_neighbour_day_survives(self):
        t1, v1 = _day_series('2026-07-01', [10.0, 20.0, 30.0, 25.0, 15.0])         # 5 점 < 6
        t2, v2 = _day_series('2026-07-02', [10.0 + 2 * i for i in range(8)])
        ok, why = V.screen_series(t1 + t2, v1 + v2, tz_offset_s=SEOUL)
        assert why[:5] == [V.REASON_SPARSE] * 5 and ok[5:].all()

    def test_min_points_boundary_six_is_enough(self):
        t, v = _day_series('2026-07-01', [10.0, 12.0, 14.0, 16.0, 18.0, 20.0])
        ok, _ = V.screen_series(t, v, tz_offset_s=SEOUL)
        assert ok.all()

    def test_points_dropped_for_range_do_not_count_toward_the_daily_minimum(self):
        t, v = _day_series('2026-07-01', [10.0, 12.0, 14.0, 16.0, 18.0, 99.0])
        ok, why = V.screen_series(t, v, tz_offset_s=SEOUL)
        assert why[5] == V.REASON_RANGE and why[:5] == [V.REASON_SPARSE] * 5

    def test_soil_temperature_range_is_configurable(self):
        t, v = _day_series('2026-07-01', [-107.0 + i for i in range(10)])               # 김제 온도 채널 -90~-107
        ok, why = V.screen_series(t, v, value_range=V.SOIL_T_RANGE_C, tz_offset_s=SEOUL)
        assert not ok.any() and set(why) == {V.REASON_RANGE}

    def test_day_boundary_follows_local_midnight_in_new_york_dst(self):
        # 뉴욕 2026-03-08 은 23 시간. 00:00~22:00(현지) 23 점이 한 날로 묶여야 한다
        t0 = ts('2026-03-08 00:00', NY)
        t = [t0 + i * H for i in range(24)]
        v = [10.0 + i for i in range(24)]
        ok, why = V.screen_series(t, v, tz_offset_s=NY, min_points=24)
        assert why[:23] == [V.REASON_SPARSE] * 23             # 그날은 23 점뿐 → 24 미달
        ok, why = V.screen_series(t, v, tz_offset_s=NY, min_points=23)
        assert ok[:23].all()

    def test_empty_series_returns_empty(self):
        ok, why = V.screen_series([], [], tz_offset_s=SEOUL)
        assert len(ok) == 0 and why == []

    def test_missing_timezone_is_an_error_when_there_are_points_to_group(self):
        with pytest.raises(ValueError):
            V.screen_series([0.0] * 8, list(range(8)))


class TestChannelVerdict:
    def test_good_channel_is_usable(self):
        t, v = _day_series('2026-07-01', [20.0 + i for i in range(24)])
        r = V.channel_verdict(t, v, tz_offset_s=SEOUL)
        assert r['usable'] and r['valid_frac'] == 1.0 and r['n'] == 24 and r['reasons'] == {'ok': 24}

    def test_flat_channel_is_not_usable_and_counts_reasons(self):
        t, v = _day_series('2026-07-01', [3.7] * 24)
        r = V.channel_verdict(t, v, tz_offset_s=SEOUL)
        assert not r['usable'] and r['valid_frac'] == 0.0 and r['reasons'] == {'flat': 24}

    def test_exactly_half_valid_is_still_usable(self):
        good_t, good_v = _day_series('2026-07-01', [20.0 + i for i in range(12)])
        bad_t, bad_v = _day_series('2026-07-02', [3.7] * 12)
        r = V.channel_verdict(good_t + bad_t, good_v + bad_v, tz_offset_s=SEOUL, min_valid_frac=0.5)
        assert r['valid_frac'] == 0.5 and r['usable']

    def test_empty_channel_is_not_usable(self):
        r = V.channel_verdict([], [], tz_offset_s=SEOUL)
        assert r == {'usable': False, 'valid_frac': 0.0, 'n': 0, 'reasons': {}}


class TestDailyAndBoundaryMeans:
    def test_daily_means_needs_min_points_and_respects_mask(self):
        t, v = _day_series('2026-07-01', [10.0] * 12 + [30.0] * 12)
        out = V.daily_means(t, v, tz_offset_s=SEOUL)
        d = fz.day_number(2026, 7, 1)
        assert out == {d: (20.0, 24)}
        mask = [True] * 12 + [False] * 12
        assert V.daily_means(t, v, mask=mask, tz_offset_s=SEOUL) == {d: (10.0, 12)}
        assert V.daily_means(t, v, mask=[True] * 11 + [False] * 13, tz_offset_s=SEOUL) == {}

    def test_daily_means_ignores_nan_even_without_mask(self):
        t, v = _day_series('2026-07-01', [10.0] * 12 + [float('nan')] * 12)
        assert V.daily_means(t, v, tz_offset_s=SEOUL) == {fz.day_number(2026, 7, 1): (10.0, 12)}

    def test_daily_means_accepts_generators(self):
        t, v = _day_series('2026-07-01', [5.0] * 12)
        assert V.daily_means(iter(t), iter(v), tz_offset_s=SEOUL)[fz.day_number(2026, 7, 1)] == (5.0, 12)

    def test_boundary_mean_takes_points_within_window_around_local_midnight(self):
        # 2026-07-02 00:00 현지 ±2 h. 22:00 / 23:30 / 00:00 / 01:59 안, 02:01 밖
        mid = ts('2026-07-02 00:00', SEOUL)
        times = [mid - 2 * H, mid - 0.5 * H, mid, mid + 1.98 * H, mid + 2.01 * H, mid - 2.5 * H]
        vals = [10.0, 20.0, 30.0, 40.0, 999.0, 888.0]
        out = V.boundary_means(times, vals, tz_offset_s=SEOUL)
        assert out == {fz.day_number(2026, 7, 2): (25.0, 4)}

    def test_boundary_mean_needs_min_points(self):
        mid = ts('2026-07-02 00:00', SEOUL)
        assert V.boundary_means([mid], [10.0], tz_offset_s=SEOUL) == {}
        assert V.boundary_means([mid], [10.0], tz_offset_s=SEOUL, min_points=1) == {fz.day_number(2026, 7, 2): (10.0, 1)}

    def test_boundary_mean_assigns_late_evening_points_to_the_next_day(self):
        late = ts('2026-07-01 23:00', SEOUL)
        out = V.boundary_means([late, late + 0.5 * H], [8.0, 12.0], tz_offset_s=SEOUL)
        assert out == {fz.day_number(2026, 7, 2): (10.0, 2)}

    def test_boundary_mean_midnight_uses_dst_offset_in_new_york(self):
        # 서머타임 시작일 자정(현지 EST) 과 그 다음 날 자정(EDT) 모두 각자의 날짜에 들어가야 한다
        a = ts('2026-03-08 00:00', NY)
        b = ts('2026-03-09 00:00', NY)
        out = V.boundary_means([a, a + 600, b, b + 600], [1.0, 3.0, 5.0, 7.0], tz_offset_s=NY)
        assert out == {fz.day_number(2026, 3, 8): (2.0, 2), fz.day_number(2026, 3, 9): (6.0, 2)}

    def test_boundary_mean_mask_excludes_points(self):
        mid = ts('2026-07-02 00:00', SEOUL)
        out = V.boundary_means([mid, mid + 60, mid + 120], [1.0, 100.0, 3.0], mask=[True, False, True],
                               tz_offset_s=SEOUL)
        assert out == {fz.day_number(2026, 7, 2): (2.0, 2)}


class TestPlacementChanges:
    @staticmethod
    def _hourly_temps(date_rng):
        times, vals = [], []
        for date, (lo, hi) in date_rng:
            t0 = ts(date + ' 00:00', SEOUL)
            for h in range(24):
                times.append(t0 + h * H)
                vals.append(lo + (hi - lo) * (0.5 - 0.5 * math.cos(2 * math.pi * h / 24)))
        return times, vals

    def test_sudden_wider_daily_range_is_flagged_once(self):
        days = [('2026-09-%02d' % d, (14.0, 20.0)) for d in range(20, 28)]         # 일교차 6 °C
        days += [('2026-09-28', (10.0, 36.0)), ('2026-09-29', (10.0, 36.0))]       # 26 °C — 설치 위치가 바뀜
        t, v = self._hourly_temps(days)
        out = V.placement_changes(t, v, tz_offset_s=SEOUL)
        assert out == [fz.day_number(2026, 9, 28)]                  # 이튿날은 같은 사건 안이라 한 번만

    def test_requires_both_ratio_and_absolute_range(self):
        # 일교차 2 → 6 °C 로 3배 늘었지만 min_range_c(15) 미만
        days = [('2026-09-%02d' % d, (14.0, 16.0)) for d in range(20, 28)] + [('2026-09-28', (12.0, 18.0))]
        t, v = self._hourly_temps(days)
        assert V.placement_changes(t, v, tz_offset_s=SEOUL) == []

    def test_needs_three_prior_days(self):
        days = [('2026-09-26', (14.0, 20.0)), ('2026-09-27', (14.0, 20.0)), ('2026-09-28', (10.0, 36.0))]
        t, v = self._hourly_temps(days)
        assert V.placement_changes(t, v, tz_offset_s=SEOUL) == []

    def test_days_with_fewer_than_18_points_are_ignored(self):
        days = [('2026-09-%02d' % d, (14.0, 20.0)) for d in range(20, 28)]
        t, v = self._hourly_temps(days)
        t2, v2 = _day_series('2026-09-28', [10.0, 36.0] * 8)        # 16 점
        assert V.placement_changes(t + t2, v + v2, tz_offset_s=SEOUL) == []

    def test_out_of_range_and_nan_readings_are_not_used_for_the_range(self):
        days = [('2026-09-%02d' % d, (14.0, 20.0)) for d in range(20, 28)]
        t, v = self._hourly_temps(days)
        t2, v2 = _day_series('2026-09-28', [14.0 + (i % 6) for i in range(24)])
        v2[3], v2[4] = -107.0, float('nan')                      # 고장 채널 값은 일교차에서 빠진다
        v2[5] = None
        assert V.placement_changes(t + t2, v + v2, tz_offset_s=SEOUL) == []
