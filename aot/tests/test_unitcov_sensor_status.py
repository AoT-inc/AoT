# coding=utf-8
"""`aot/utils/sensor_status.py` — 판독 분류·요약·멈춤 추적의 순수 규칙.

이 모듈은 제어가 어떤 센서 값을 평균·제어에 쓸지를 정한다. 범위표나 멈춤 판정이
조용히 바뀌면 고장난 센서 값이 제어로 흘러간다(또는 정상 센서가 빠진다). 시각은
모두 주입한다 — 벽시계에 기대지 않는다.
"""
import logging
import math
from types import SimpleNamespace

import pytest

from aot.utils import sensor_status as ss


# ─────────────────────────────────────────────────────────────────────────────
# check_value — 물리 범위
# ─────────────────────────────────────────────────────────────────────────────
class TestCheckValue:
    @pytest.mark.parametrize('value', [None, 'abc', object(), [1]])
    def test_non_numeric_is_out_of_range_with_no_usable_value(self, value):
        assert ss.check_value('T', value) == (ss.OUT_OF_RANGE, None)

    @pytest.mark.parametrize('value', [math.nan, math.inf, -math.inf])
    def test_non_finite_is_out_of_range(self, value):
        assert ss.check_value('T', value) == (ss.OUT_OF_RANGE, None)

    def test_numeric_string_is_parsed(self):
        assert ss.check_value('T', '21.5') == (ss.VALID, 21.5)

    @pytest.mark.parametrize('kind,value', [
        ('T', -40.0), ('T', 70.0), ('RH', 0.0), ('RH', 100.0),
        ('CO2', 150.0), ('CO2', 10000.0), ('VPD', 0.0), ('VPD', 10.0),
        ('wind', 0.0), ('wind', 100.0),
    ])
    def test_inclusive_bounds_are_valid(self, kind, value):
        assert ss.check_value(kind, value) == (ss.VALID, value)

    @pytest.mark.parametrize('kind,value', [
        ('T', -40.01), ('T', 70.01), ('RH', -0.01), ('CO2', 149.9),
        ('CO2', 10000.1), ('VPD', -0.01), ('VPD', 10.01), ('wind', 100.5),
        ('wind', -0.1), ('rain', -0.1),
    ])
    def test_just_outside_bounds_is_out_of_range(self, kind, value):
        assert ss.check_value(kind, value) == (ss.OUT_OF_RANGE, None)

    def test_rh_small_overshoot_is_clamped_to_100_and_valid(self):
        assert ss.check_value('RH', 101.0) == (ss.VALID, 100.0)
        assert ss.check_value('RH', ss.RH_OVERSHOOT_MAX) == (ss.VALID, 100.0)

    def test_rh_beyond_overshoot_tolerance_is_a_fault(self):
        assert ss.check_value('RH', ss.RH_OVERSHOOT_MAX + 0.01) == (ss.OUT_OF_RANGE, None)
        assert ss.check_value('RH', 130.0) == (ss.OUT_OF_RANGE, None)

    def test_light_night_offset_is_raised_to_zero(self):
        assert ss.check_value('light', -3.0) == (ss.VALID, 0.0)
        assert ss.check_value('light', -ss.LIGHT_NEGATIVE_TOLERANCE) == (ss.VALID, 0.0)

    def test_light_below_offset_tolerance_is_a_fault(self):
        assert ss.check_value('light', -5.01) == (ss.OUT_OF_RANGE, None)

    def test_light_and_rain_have_no_upper_bound(self):
        assert ss.check_value('light', 1e6) == (ss.VALID, 1e6)
        assert ss.check_value('rain', 500.0) == (ss.VALID, 500.0)

    def test_unknown_kind_passes_through_as_valid(self):
        assert ss.check_value('pressure', -9999) == (ss.VALID, -9999.0)

    def test_overshoot_clamp_applies_only_to_rh(self):
        # T 70.5 는 RH 의 허용 오차와 무관하게 고장이다.
        assert ss.check_value('T', 70.5) == (ss.OUT_OF_RANGE, None)


# ─────────────────────────────────────────────────────────────────────────────
# best_status / summarize / merge / from_value / encode
# ─────────────────────────────────────────────────────────────────────────────
class TestSummaries:
    def test_best_status_of_nothing_is_missing(self):
        assert ss.best_status([]) == ss.MISSING

    def test_best_status_follows_documented_order(self):
        assert ss.best_status([ss.MISSING, ss.STALE]) == ss.STALE
        assert ss.best_status([ss.OUT_OF_RANGE, ss.OUTLIER]) == ss.OUTLIER
        assert ss.best_status([ss.OUT_OF_RANGE, ss.FROZEN]) == ss.FROZEN
        assert ss.best_status([ss.MISSING, ss.OUT_OF_RANGE]) == ss.OUT_OF_RANGE
        assert ss.best_status([ss.FROZEN, ss.VALID, ss.MISSING]) == ss.VALID

    def test_best_status_ignores_unknown_labels(self):
        assert ss.best_status(['weird', None]) == ss.MISSING

    def test_summarize_counts_each_status_and_sensor_total(self):
        s = ss.summarize([ss.VALID, ss.STALE, ss.VALID])
        assert s == {'status': ss.VALID, 'counts': {ss.VALID: 2, ss.STALE: 1}, 'n': 3}

    def test_summarize_accepts_a_generator(self):
        s = ss.summarize(x for x in [ss.STALE])
        assert s['n'] == 1 and s['status'] == ss.STALE

    def test_summarize_of_no_sensors_is_missing_with_zero(self):
        assert ss.summarize([]) == {'status': ss.MISSING, 'counts': {}, 'n': 0}

    def test_merge_adds_counts_and_keeps_better_status(self):
        a = ss.summarize([ss.STALE])
        b = ss.summarize([ss.VALID, ss.OUTLIER])
        m = ss.merge(a, b)
        assert m == {'status': ss.VALID,
                     'counts': {ss.STALE: 1, ss.VALID: 1, ss.OUTLIER: 1}, 'n': 3}

    def test_merge_does_not_mutate_inputs(self):
        a = ss.summarize([ss.STALE])
        b = ss.summarize([ss.STALE])
        ss.merge(a, b)
        assert a == {'status': ss.STALE, 'counts': {ss.STALE: 1}, 'n': 1}

    def test_merge_with_one_side_missing_returns_a_copy_of_the_other(self):
        a = ss.summarize([ss.VALID])
        m = ss.merge(a, None)
        assert m == a and m is not a
        m2 = ss.merge(None, a)
        assert m2 == a and m2 is not a

    def test_merge_of_nothing_is_missing(self):
        assert ss.merge(None, None) == ss.summarize([])
        assert ss.merge({}, {}) == ss.summarize([])

    def test_from_value(self):
        assert ss.from_value(True) == {'status': ss.VALID, 'counts': {ss.VALID: 1}, 'n': 1}
        assert ss.from_value(False) == {'status': ss.MISSING, 'counts': {}, 'n': 0}

    def test_encode_uses_stable_log_codes(self):
        # 과거 로그와 이어지는 코드 — 바뀌면 기록이 끊긴다.
        assert ss.STATUS_CODES == {ss.VALID: 0, ss.STALE: 1, ss.MISSING: 2,
                                   ss.OUTLIER: 3, ss.OUT_OF_RANGE: 4, ss.FROZEN: 5}
        assert ss.encode(ss.summarize([ss.FROZEN])) == 5
        assert ss.encode(None) == 2
        assert ss.encode({}) == 2
        assert ss.encode({'status': 'nonsense'}) == 2

    def test_encode_vpd_source(self):
        assert ss.encode_vpd_source(ss.VPD_COMPUTED) == 1
        assert ss.encode_vpd_source(ss.VPD_DEVICE) == 2
        assert ss.encode_vpd_source(None) == 0
        assert ss.encode_vpd_source('other') == 0


# ─────────────────────────────────────────────────────────────────────────────
# strip_out_of_range — 제자리 수정
# ─────────────────────────────────────────────────────────────────────────────
class TestStripOutOfRange:
    def test_removes_fault_keys_clamps_overshoot_and_reports_axes(self):
        values = {'T': 150.0, 'RH': 101.5, 'wind_ms': 3.2, 'wind_dir': 270, 'light': None}
        out = ss.strip_out_of_range(values, ss.OUTDOOR_FACILITY_KEY_AXIS)
        assert values == {'RH': 100.0, 'wind_ms': 3.2, 'wind_dir': 270, 'light': None}
        assert out['T_ext']['status'] == ss.OUT_OF_RANGE
        assert out['RH_ext']['status'] == ss.VALID
        assert out['wind']['status'] == ss.VALID
        # None 인 값과 대상이 아닌 키는 축으로 보고하지 않는다.
        assert set(out) == {'T_ext', 'RH_ext', 'wind'}

    def test_light_mapped_to_solar_uses_light_range(self):
        values = {'light': -2.0}
        out = ss.strip_out_of_range(values, ss.OUTDOOR_FACILITY_KEY_AXIS)
        assert values == {'light': 0.0}
        assert out == {'solar': ss.summarize([ss.VALID])}

    def test_string_numbers_are_normalised_to_float(self):
        values = {'T': '22.5'}
        ss.strip_out_of_range(values, {'T': 'T'})
        assert values == {'T': 22.5}

    def test_empty_values(self):
        values = {}
        assert ss.strip_out_of_range(values, ss.OUTDOOR_FACILITY_KEY_AXIS) == {}


# ─────────────────────────────────────────────────────────────────────────────
# indoor_summary / outdoor_summary / snapshot
# ─────────────────────────────────────────────────────────────────────────────
class TestIndoorSummary:
    def test_sensor_summaries_pass_through_and_missing_axes_use_value_presence(self):
        axes = {'T': ss.summarize([ss.VALID, ss.STALE])}
        result = {'T': 20.0, 'RH': 70.0, 'CO2': None}
        out = ss.indoor_summary(result, axes, via={}, vpd_source=ss.VPD_COMPUTED)
        assert out['T'] == axes['T']
        assert out['RH'] == ss.from_value(True)
        assert out['CO2'] == ss.from_value(False)
        assert out['light'] == ss.from_value(False)
        assert set(out) == set(ss.INDOOR_AXES)

    def test_role_fallback_marks_via_and_ignores_sensor_summary(self):
        axes = {'RH': ss.summarize([ss.MISSING])}
        out = ss.indoor_summary({'RH': 65.0}, axes, via={'RH': 'role:hum'},
                                vpd_source=ss.VPD_NONE)
        assert out['RH']['status'] == ss.VALID
        assert out['RH']['via'] == 'role:hum'

    def test_computed_vpd_is_valid_even_if_device_channel_is_missing(self):
        out = ss.indoor_summary({}, {}, via={}, vpd_source=ss.VPD_COMPUTED)
        assert out['VPD']['status'] == ss.VALID
        assert out['VPD']['source'] == ss.VPD_COMPUTED
        assert out['VPD']['device'] == ss.MISSING

    def test_device_vpd_reports_device_channel_status(self):
        dev = ss.summarize([ss.STALE])
        out = ss.indoor_summary({}, {'VPD': dev}, via={}, vpd_source=ss.VPD_DEVICE)
        assert out['VPD']['status'] == ss.STALE
        assert out['VPD']['device'] == ss.STALE
        assert out['VPD']['n'] == 1

    def test_no_vpd_source_with_no_device_sensors_is_missing(self):
        out = ss.indoor_summary({}, {}, via={}, vpd_source=ss.VPD_NONE)
        assert out['VPD']['status'] == ss.MISSING
        assert out['VPD']['source'] == ss.VPD_NONE

    def test_no_vpd_source_keeps_device_status_when_device_sensors_exist(self):
        dev = ss.summarize([ss.OUT_OF_RANGE])
        out = ss.indoor_summary({}, {'VPD': dev}, via={}, vpd_source=ss.VPD_NONE)
        assert out['VPD']['status'] == ss.OUT_OF_RANGE


class TestOutdoorSummary:
    def test_shared_context_value_rescues_a_stale_sensor_axis(self):
        od_cache = {'status': {'T_ext': ss.summarize([ss.STALE])}}
        shared = {'T_ext': ss.from_value(True)}
        out = ss.outdoor_summary({'T_ext': 5.0}, od_cache, shared)
        assert out['T_ext']['status'] == ss.VALID
        assert out['T_ext']['n'] == 2

    def test_axes_without_any_summary_use_external_value_presence(self):
        out = ss.outdoor_summary({'wind': 1.2, 'rain': None}, {}, {})
        assert out['wind'] == ss.from_value(True)
        assert out['rain'] == ss.from_value(False)
        assert set(out) == set(ss.OUTDOOR_AXES)

    def test_none_caches_are_tolerated(self):
        out = ss.outdoor_summary({}, None, None)
        assert all(v['status'] == ss.MISSING for v in out.values())


class TestSnapshot:
    def test_collects_axes_and_sanitises_vpd_fields(self):
        coord = SimpleNamespace(
            _indoor_status={'T': ss.summarize([ss.VALID])},
            _outdoor_status={'wind': ss.summarize([ss.STALE])},
            _vpd_source='bogus', _vpd_device_diff='0.3')
        snap = ss.snapshot(coord)
        assert set(snap['axes']) == {'T', 'wind'}
        assert snap['vpd_source'] == ss.VPD_NONE
        assert snap['vpd_device_diff'] is None

    def test_before_first_cycle_is_empty(self):
        snap = ss.snapshot(SimpleNamespace())
        assert snap == {'axes': {}, 'vpd_source': ss.VPD_NONE, 'vpd_device_diff': None}

    def test_valid_vpd_fields_are_kept(self):
        coord = SimpleNamespace(_vpd_source=ss.VPD_DEVICE, _vpd_device_diff=-0.12)
        snap = ss.snapshot(coord)
        assert snap['vpd_source'] == ss.VPD_DEVICE
        assert snap['vpd_device_diff'] == -0.12


# ─────────────────────────────────────────────────────────────────────────────
# FrozenTracker — 시각은 항상 주입한다
# ─────────────────────────────────────────────────────────────────────────────
T0 = 1_800_000_000.0
KEY = ('dev-1', 'ch-T')


def _feed(tr, kind, values, step, level=ss.LEVEL_DAY, start=T0, key=KEY, ts_fn=None):
    """`step` 초 간격으로 사이클을 돌며 값을 관측. 각 관측 결과 목록."""
    res = []
    for i, v in enumerate(values):
        now = start + i * step
        tr.begin(now, level)
        ts = ts_fn(i, now) if ts_fn else now
        res.append(tr.observe(key, kind, v, ts))
    return res


class TestFrozenTracker:
    def test_fine_sensor_freezes_after_full_day_window_and_min_samples(self):
        tr = ss.FrozenTracker()
        # 낮 T 창 3600초, 10분 간격 → 첫 관측 + 6번째 관측에서 부하 1.0, 표본 7
        res = _feed(tr, 'T', [21.37] * 7, 600)
        assert res == [False] * 6 + [True]
        ev = tr.drain_events()
        assert len(ev) == 1 and ev[0]['event'] == 'frozen'
        assert ev[0]['kind'] == 'T' and ev[0]['value'] == pytest.approx(21.37)
        assert ev[0]['minutes'] == pytest.approx(60.0)
        assert tr.frozen_keys == {KEY: 'T'}
        assert tr.drain_events() == []

    def test_drift_within_resolution_still_counts_as_frozen(self):
        tr = ss.FrozenTracker()
        vals = [21.37, 21.40, 21.35, 21.41, 21.33, 21.39, 21.36]
        assert _feed(tr, 'T', vals, 600)[-1] is True

    def test_movement_beyond_resolution_restarts_the_count(self):
        tr = ss.FrozenTracker()
        vals = [21.37] * 4 + [21.50] + [21.50] * 5
        res = _feed(tr, 'T', vals, 600)
        assert not any(res)

    def test_integer_only_sensor_uses_three_times_longer_window(self):
        tr = ss.FrozenTracker()
        res = _feed(tr, 'T', [21.0] * 19, 600)   # 3600*3/600 = 18 단계
        assert res[:18] == [False] * 18
        assert res[18] is True

    def test_a_single_decimal_reading_makes_the_key_fine(self):
        tr = ss.FrozenTracker()
        tr.begin(T0 - 600, ss.LEVEL_DAY)
        tr.observe(KEY, 'T', 30.5, T0 - 600)   # 소수 표본 — 정밀 센서로 기억
        res = _feed(tr, 'T', [21.0] * 7, 600)  # 값이 크게 움직여 새로 시작
        assert res[-1] is True

    def test_repeated_same_timestamp_never_freezes(self):
        # 40분마다 깨는 노드: 같은 표본을 사이클마다 다시 읽는다.
        tr = ss.FrozenTracker()
        res = _feed(tr, 'T', [21.37] * 30, 300, ts_fn=lambda i, now: T0)
        assert not any(res)

    def test_quiet_night_window_is_longer_than_day(self):
        tr = ss.FrozenTracker()
        res = _feed(tr, 'T', [21.37] * 13, 600, level=ss.LEVEL_QUIET)
        assert not any(res)                       # 7200 초 < 10800 초
        tr2 = ss.FrozenTracker()
        res2 = _feed(tr2, 'T', [21.37] * 19, 600, level=ss.LEVEL_QUIET)
        assert res2[-1] is True

    def test_moved_level_window(self):
        tr = ss.FrozenTracker()
        res = _feed(tr, 'T', [21.37] * 13, 600, level=ss.LEVEL_MOVED)
        assert res[:12] == [False] * 12 and res[12] is True

    def test_co2_uses_two_hour_window_regardless_of_level(self):
        tr = ss.FrozenTracker()
        res = _feed(tr, 'CO2', [412.0] * 13, 600, level=ss.LEVEL_DAY, key=('d', 'co2'))
        assert res[:12] == [False] * 12 and res[12] is True

    def test_saturated_humidity_is_never_frozen(self):
        tr = ss.FrozenTracker()
        res = _feed(tr, 'RH', [100.0] * 40, 600, key=('d', 'rh'))
        assert not any(res)
        assert tr.drain_events() == []

    def test_gap_longer_than_max_restarts(self):
        tr = ss.FrozenTracker()
        _feed(tr, 'T', [21.37] * 5, 600)
        # 2시간 공백 뒤 같은 값 — 처음부터 다시 센다
        res = _feed(tr, 'T', [21.37] * 6, 600, start=T0 + 4 * 600 + 7200)
        assert not any(res)

    def test_clock_going_backwards_restarts(self):
        tr = ss.FrozenTracker()
        _feed(tr, 'T', [21.37] * 5, 600)
        tr.begin(T0, ss.LEVEL_DAY)                # 뒤로 간 시계
        assert tr.observe(KEY, 'T', 21.37, T0 - 1) is False
        # 새로 시작한 시점부터 한 창(6 단계)이 다시 차야 멈춘다.
        res = _feed(tr, 'T', [21.37] * 6, 600, start=T0 + 600)
        assert res == [False] * 5 + [True]

    def test_frozen_stays_frozen_until_value_moves_then_recovers(self):
        tr = ss.FrozenTracker()
        _feed(tr, 'T', [21.37] * 7, 600)
        tr.drain_events()
        tr.begin(T0 + 7 * 600, ss.LEVEL_DAY)
        assert tr.observe(KEY, 'T', 21.37, T0 + 7 * 600) is True
        tr.begin(T0 + 8 * 600, ss.LEVEL_DAY)
        assert tr.observe(KEY, 'T', 23.0, T0 + 8 * 600) is False
        ev = tr.drain_events()
        assert [e['event'] for e in ev] == ['recovered']
        assert ev[0]['value'] == 23.0
        assert tr.frozen_keys == {}

    def test_saturation_recovers_a_frozen_rh_channel(self):
        tr = ss.FrozenTracker()
        key = ('d', 'rh')
        _feed(tr, 'RH', [85.3] * 7, 600, key=key)
        assert tr.frozen_keys == {key: 'RH'}
        tr.begin(T0 + 7 * 600, ss.LEVEL_DAY)
        assert tr.observe(key, 'RH', 99.8, T0 + 7 * 600) is False
        assert tr.frozen_keys == {}

    @pytest.mark.parametrize('kind,value', [('VPD', 1.0), ('light', 0.0), ('T', None),
                                            ('T', 'x'), ('T', math.nan)])
    def test_untracked_kinds_and_bad_values_are_never_frozen(self, kind, value):
        tr = ss.FrozenTracker()
        assert not any(_feed(tr, kind, [value] * 40, 600))

    def test_device_frozen_only_for_t_or_rh_of_that_device(self):
        tr = ss.FrozenTracker()
        _feed(tr, 'CO2', [412.0] * 13, 600, key=('dev-1', 'co2'))
        assert tr.device_frozen('dev-1') is False
        _feed(tr, 'T', [21.37] * 7, 600, key=('dev-1', 't'))
        assert tr.device_frozen('dev-1') is True
        assert tr.device_frozen('dev-2') is False

    @pytest.mark.parametrize('level,expected', [
        (True, ss.LEVEL_DAY), (False, ss.LEVEL_QUIET), ('nonsense', ss.LEVEL_QUIET),
        (ss.LEVEL_MOVED, ss.LEVEL_MOVED)])
    def test_begin_normalises_level(self, level, expected):
        tr = ss.FrozenTracker()
        tr.begin(T0, level)
        assert tr.level == expected and tr.now == T0


class TestCoordinatorHelpers:
    def test_tracker_of_creates_once_and_replaces_foreign_objects(self):
        coord = SimpleNamespace(_frozen_tracker='not a tracker')
        tr = ss.tracker_of(coord)
        assert isinstance(tr, ss.FrozenTracker)
        assert ss.tracker_of(coord) is tr

    def test_tracker_of_tolerates_objects_that_refuse_attributes(self):
        tr = ss.tracker_of(object())
        assert isinstance(tr, ss.FrozenTracker)

    def test_frozen_activity_day_when_bright(self):
        coord = SimpleNamespace()
        assert ss.frozen_activity(coord, T0, solar=150) == ss.LEVEL_DAY
        assert ss.frozen_activity(coord, T0, solar=100) == ss.LEVEL_QUIET

    def test_frozen_activity_reads_solar_from_external_cache(self):
        coord = SimpleNamespace(_ext_cache=SimpleNamespace(values={'solar': 400}))
        assert ss.frozen_activity(coord, T0) == ss.LEVEL_DAY

    def test_frozen_activity_moved_when_a_device_moved_recently(self):
        coord = SimpleNamespace(_dispatch_moved={'a': 'bad', 'b': T0 - 1800})
        assert ss.frozen_activity(coord, T0, solar='dark') == ss.LEVEL_MOVED
        coord2 = SimpleNamespace(_dispatch_moved={'b': T0 - 1801})
        assert ss.frozen_activity(coord2, T0, solar=None) == ss.LEVEL_QUIET

    def test_begin_frozen_cycle_sets_time_and_level(self):
        coord = SimpleNamespace(_dispatch_moved={'x': T0 - 10})
        tr = ss.begin_frozen_cycle(coord, now=T0, solar=0)
        assert tr is coord._frozen_tracker
        assert tr.now == T0 and tr.level == ss.LEVEL_MOVED

    def test_log_frozen_events_logs_each_transition_once_at_error(self, caplog):
        coord = SimpleNamespace()
        tr = ss.tracker_of(coord)
        _feed(tr, 'T', [21.37] * 7, 600, key=('device-uuid-long', 'measurement-uuid'))
        log = logging.getLogger('unitcov.sensor_status')
        with caplog.at_level(logging.ERROR, logger='unitcov.sensor_status'):
            ss.log_frozen_events(coord, log)
            ss.log_frozen_events(coord, log)
        recs = [r for r in caplog.records if r.name == 'unitcov.sensor_status']
        assert len(recs) == 1
        assert recs[0].levelno == logging.ERROR
        assert 'device-u/measurem' in recs[0].getMessage()

    def test_log_frozen_events_without_tracker_is_a_noop(self, caplog):
        ss.log_frozen_events(SimpleNamespace(), logging.getLogger('unitcov.none'))
        assert not [r for r in caplog.records if r.name == 'unitcov.none']
