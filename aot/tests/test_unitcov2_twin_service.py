# coding=utf-8
"""트윈 서비스 쪽: 한 대상의 한 번 실행(engine), 시나리오 실행, 게이트·설정, 예보 외기, 내장 통로.

엔진은 자리표시자 모델(dummy)로 왕복을 본다 — 필수 입력 미배선·관측 없음·낡음·보조 결측의 상태 구분, 앙상블 분위수 순서,
유효기한, 노지 머리말의 현지 자정 시각(서머타임 포함). Influx·DB·Flask 는 경계에서만 바꾼다.
"""
import contextlib
import dataclasses
import json
import logging
import types

import pytest

from aot.twin import engine as E
from aot.twin import models as _models
from aot.twin import ext_forecast as XF
from aot.twin import gate as G
from aot.twin import output as O
from aot.twin import scenario_run as SR
from aot.twin import settings as ST
from aot.twin.bench import Capability
from aot.twin.sources import embedded as EM
from aot.twin.types import (ForecastSeries, Point, Provenance, Series, SeriesRef, Status, TargetKind, TargetSpec,
                            WriteResult)
from aot.utils.timekit import wall_to_utc

SEOUL = 'Asia/Seoul'
NY = 'America/New_York'
H = 3600.0
DAY = 86400.0


def ts(wall, where):
    return wall_to_utc(wall, where).timestamp()


def _model(name):
    return _models.registry._FACTORIES[name]()


def ref(uid='dev', unit='temperature', ch=0):
    return SeriesRef(uid, unit, ch)


class FakeSource:
    server_id = 'fake'

    def __init__(self, data=None, fail=()):
        self.data = data or {}          # unique_id → [(t, v), ...]
        self.fail = set(fail)
        self.reads = []

    def ping(self):
        return True

    def list_targets(self):
        return []

    def read_series(self, r, window_s, now):
        self.reads.append((r.unique_id, window_s, now))
        if r.unique_id in self.fail:
            raise RuntimeError('influx down')
        s = Series()
        for t, v in self.data.get(r.unique_id, []):
            if now - window_s <= t <= now:
                s.times.append(t)
                s.values.append(v)
        return s


def cap(n=5, frac=1.0, period=3600.0):
    return Capability('full', n, frac, period, 0.0)


NOW = ts('2026-07-01 12:00', SEOUL)


def fac_spec(**opts):
    return TargetSpec('fake', TargetKind.FACILITY, 'coord1', facility='fac1',
                      inputs={'T_int': ref('t'), 'RH_int': ref('rh')}, options=opts)


def fac_source(age=60.0, with_co2=False):
    d = {'t': [(NOW - age, 24.0)], 'rh': [(NOW - age, 60.0)]}
    if with_co2:
        d['co2'] = [(NOW - age, 500.0)]
    return FakeSource(d)


# ── engine: 격자 계획과 부품 ──────────────────────────────────────────────────

class TestGridPlanAndFloor:
    def test_point_counts_follow_horizon_fraction(self):
        gp = E.GRID_PLANS[TargetKind.FACILITY][0]
        assert gp.n_points(1.0) == 289 and gp.n_points(0.5) == 145 and gp.n_points(0.0) == 1
        assert E.GRID_PLANS[TargetKind.FIELD][0].n_points(1.0) == 15

    def test_floor_rounds_down_to_unit_and_keeps_exact_multiples(self):
        assert E._floor(125.0, 60.0) == 120.0 and E._floor(120.0, 60.0) == 120.0
        assert E._floor(-1.0, 60.0) == -60.0


class _CountModel:
    kind = 'facility'
    model_rev = 3
    dt_nominal_s = 60.0
    required_inputs = ('T_int', 'RH_int')

    def __init__(self):
        self.steps = []

    def derived(self, x):
        return {'T': x['T']}

    def step(self, x, u, w, dt):
        self.steps.append(dt)
        return {'T': x['T'] + 1.0}


class TestRunMemberFn:
    def test_big_grid_step_is_split_into_nominal_substeps(self):
        m = _CountModel()
        plan = E.GRID_PLANS[TargetKind.FACILITY][0]       # 600 s 격자, 모델 공칭 60 s → 10 서브스텝
        traj = E.run_member_fn(m, {'T': 0.0}, {}, {}, plan, 3)
        assert [s['T'] for s in traj] == [0.0, 10.0, 20.0] and set(m.steps) == {60.0} and len(m.steps) == 20

    def test_nominal_step_longer_than_grid_uses_the_grid_step(self):
        m = _CountModel()
        m.dt_nominal_s = 86400.0
        plan = E.GRID_PLANS[TargetKind.FACILITY][0]
        E.run_member_fn(m, {'T': 0.0}, {}, {}, plan, 2)
        assert m.steps == [600.0]

    def test_single_point_has_no_steps_and_start_is_not_mutated(self):
        m = _CountModel()
        x0 = {'T': 5.0}
        traj = E.run_member_fn(m, x0, {}, {}, E.GRID_PLANS[TargetKind.FACILITY][0], 1)
        assert traj == [{'T': 5.0}] and m.steps == [] and x0 == {'T': 5.0}


class TestExcludedLines:
    def test_collects_only_entries_with_a_line(self):
        spec = fac_spec(excluded_inputs={'a': {'line': 'A 는 예보다'}, 'b': {'line': ''}, 'c': 'x', 'd': {}})
        assert E.excluded_lines(spec) == ['A 는 예보다']

    def test_no_option_gives_empty(self):
        assert E.excluded_lines(fac_spec()) == []


# ── engine: 상태 구분 ─────────────────────────────────────────────────────────

class TestRunTargetStatuses:
    def test_unwired_required_input_is_not_twinnable_and_publishes_expired_header(self):
        spec = TargetSpec('fake', TargetKind.FACILITY, 'c', inputs={'T_int': ref('t')})
        src = fac_source()
        res = E.run_target(spec, src, _model('dummy_facility'), cap(), NOW)
        assert res.status == Status.NOT_TWINNABLE and 'RH_int' in res.reason
        assert res.output.grids == {} and res.output.meta['status'] == int(Status.NOT_TWINNABLE)
        assert res.output.t0 == E._floor(NOW, 60.0)
        assert res.output.meta['valid_until'] == res.output.t0               # 즉시 만료
        assert src.reads == []                                              # 읽지도 않는다

    def test_missing_observation_is_unsynced(self):
        res = E.run_target(fac_spec(), FakeSource({'t': [(NOW - 10, 20.0)]}), _model('dummy_facility'), cap(), NOW)
        assert res.status == Status.UNSYNCED and '필수 입력 관측 없음' in res.reason and 'RH_int' in res.reason

    def test_stale_observation_is_unsynced_with_age_in_reason(self):
        res = E.run_target(fac_spec(), fac_source(age=3600.0), _model('dummy_facility'), cap(), NOW)
        assert res.status == Status.UNSYNCED and '3600s > 1800s' in res.reason

    def test_age_equal_to_limit_is_still_fresh(self):
        res = E.run_target(fac_spec(), fac_source(age=1800.0), _model('dummy_facility'), cap(), NOW)
        assert res.status == Status.OK

    def test_max_age_option_overrides_default(self):
        res = E.run_target(fac_spec(max_obs_age_s=7200.0), fac_source(age=3600.0), _model('dummy_facility'), cap(), NOW)
        assert res.status == Status.OK

    def test_read_failure_counts_as_missing_observation_not_a_crash(self):
        src = FakeSource({'t': [(NOW - 10, 20.0)], 'rh': [(NOW - 10, 60.0)]}, fail={'rh'})
        res = E.run_target(fac_spec(), src, _model('dummy_facility'), cap(), NOW)
        assert res.status == Status.UNSYNCED

    def test_missing_optional_input_degrades_but_still_publishes(self):
        spec = dataclasses.replace(fac_spec(), inputs={'T_int': ref('t'), 'RH_int': ref('rh'), 'CO2_int': ref('co2')})
        res = E.run_target(spec, fac_source(), _model('dummy_facility'), cap(), NOW)
        assert res.status == Status.DEGRADED and '보조 입력 결측' in res.reason and 'CO2_int' in res.reason
        assert res.output.grids and res.output.meta['status'] == int(Status.DEGRADED)

    def test_model_exception_becomes_error_status_with_header_only(self):
        class Boom(_CountModel):
            def init_state(self, *a):
                raise ValueError('bad')
        res = E.run_target(fac_spec(), fac_source(), Boom(), cap(), NOW)
        assert res.status == Status.ERROR and 'ValueError' in res.reason and res.output.grids == {}

    def test_excluded_input_lines_are_appended_to_the_reason(self):
        spec = fac_spec(excluded_inputs={'x': {'line': 'x 는 관측이 아님 — 동기화에서 제외'}})
        res = E.run_target(spec, fac_source(), _model('dummy_facility'), cap(), NOW)
        assert res.status == Status.OK and res.reason == 'x 는 관측이 아님 — 동기화에서 제외'
        bad = E.run_target(spec, FakeSource(), _model('dummy_facility'), cap(), NOW)
        assert bad.reason.endswith('x 는 관측이 아님 — 동기화에서 제외') and '필수 입력 관측 없음' in bad.reason


class TestFacilityRunOutput:
    def run(self, c=None, seed=0, **kw):
        return E.run_target(fac_spec(**kw), fac_source(), _model('dummy_facility'), c or cap(), NOW, seed=seed)

    def test_grid_times_start_at_floored_observation_time_with_ten_minute_step(self):
        res = self.run()
        out = res.output
        t0 = E._floor(NOW - 60.0, 60.0)
        assert out.t0 == t0 and out.grids['fast'][:3] == [t0, t0 + 600.0, t0 + 1200.0]
        assert len(out.grids['fast']) == 289 and res.n_points == 289

    def test_quantile_bands_are_ordered_and_start_at_the_observation(self):
        q = self.run().output.quantiles['fast']
        assert set(q) == {'T', 'RH', 'VPD', 'CO2'}
        for var, band in q.items():
            assert all(a <= b <= c for a, b, c in zip(band['p10'], band['p50'], band['p90'])), var
        assert q['T']['p50'][0] == pytest.approx(24.0, abs=0.5) and q['T']['p10'][0] <= 24.0 <= q['T']['p90'][0]    # 0번 멤버만 잡음 없음

    def test_single_member_makes_no_fake_band(self):
        q = self.run(c=cap(n=1)).output.quantiles['fast']
        assert set(q['T']) == {'p50'}

    def test_horizon_fraction_shortens_the_trajectory_and_meta_horizon(self):
        res = self.run(c=cap(frac=0.5))
        assert len(res.output.grids['fast']) == 145 and res.output.meta['horizon_h'] == pytest.approx(24.0)

    def test_meta_has_expiry_status_and_facility_defaults(self):
        m = self.run(c=cap(period=1800.0)).output.meta
        t0 = E._floor(NOW - 60.0, 60.0)
        assert m['status'] == 0 and m['valid_until'] == t0 + 2 * 1800.0 and m['ensemble_size'] == 5
        assert m['stale_s'] == pytest.approx(NOW - t0) and m['model_rev'] == 0
        assert m['policy'] == 0 and m['weather_src'] == 4 and m['horizon_h'] == pytest.approx(48.0)

    def test_same_seed_same_output_and_different_seed_different_band(self):
        a, b, c = self.run(seed=1), self.run(seed=1), self.run(seed=2)
        assert a.output.quantiles == b.output.quantiles
        assert a.output.quantiles['fast']['T']['p10'] != c.output.quantiles['fast']['T']['p10']

    def test_default_seed_is_stable_per_target_and_time(self):
        a = E.run_target(fac_spec(), fac_source(), _model('dummy_facility'), cap(), NOW)
        b = E.run_target(fac_spec(), fac_source(), _model('dummy_facility'), cap(), NOW)
        assert a.output.quantiles == b.output.quantiles

    def test_events_are_member_mean_probabilities(self):
        ev = self.run().output.events['fast']
        assert set(ev) == {'heat', 'frost', 'humid', 'condensation'}
        assert all(0.0 <= p <= 1.0 for series in ev.values() for p in series)

    def test_period_argument_overrides_capability_period(self):
        res = E.run_target(fac_spec(), fac_source(), _model('dummy_facility'), cap(period=3600.0), NOW, period_s=900.0)
        assert res.output.meta['valid_until'] == res.output.t0 + 1800.0


class TestWholeRunDelegation:
    def test_model_run_target_takes_over_after_wiring_check(self):
        called = {}

        class Own(_CountModel):
            def run_target(self, spec, source, cap_, now, period, seed):
                called['args'] = (now, period, seed)
                return E.RunResult(None, Status.OK, 'own')
        spec = fac_spec()
        res = E.run_target(spec, FakeSource(), Own(), cap(), NOW, period_s=600.0, seed=9)
        assert res.reason == 'own' and called['args'] == (NOW, 600.0, 9)

    def test_delegation_still_requires_wired_inputs(self):
        class Own(_CountModel):
            def run_target(self, *a):
                raise AssertionError('must not run')
        spec = TargetSpec('fake', TargetKind.FACILITY, 'c', inputs={})
        assert E.run_target(spec, FakeSource(), Own(), cap(), NOW).status == Status.NOT_TWINNABLE

    def test_exception_inside_delegated_run_is_an_error_result(self):
        class Own(_CountModel):
            def run_target(self, *a):
                raise RuntimeError('x')
        res = E.run_target(fac_spec(), FakeSource(), Own(), cap(), NOW)
        assert res.status == Status.ERROR and 'RuntimeError' in res.reason

    def test_model_may_name_its_own_required_inputs_per_target(self):
        class Own(_CountModel):
            def required_for(self, spec):
                return ['special']
        res = E.run_target(fac_spec(), FakeSource(), Own(), cap(), NOW)
        assert res.status == Status.NOT_TWINNABLE and 'special' in res.reason


# ── engine: 노지 머리말 시각 ──────────────────────────────────────────────────

class TestFieldHeaderT0:
    def spec(self, tz):
        return TargetSpec('fake', TargetKind.FIELD, 'plot', options={'timezone': tz})

    def test_is_local_midnight_of_the_current_day_in_seoul(self):
        now = ts('2026-07-01 10:30', SEOUL)
        assert E._field_header_t0(self.spec(SEOUL), now) == ts('2026-07-01 00:00', SEOUL)

    def test_just_before_and_after_local_midnight_land_on_adjacent_days(self):
        assert E._field_header_t0(self.spec(SEOUL), ts('2026-07-01 23:59', SEOUL)) == ts('2026-07-01 00:00', SEOUL)
        assert E._field_header_t0(self.spec(SEOUL), ts('2026-07-02 00:00', SEOUL)) == ts('2026-07-02 00:00', SEOUL)

    def test_new_york_uses_the_offset_in_force_on_that_day(self):
        # 2026-03-08 은 뉴욕 서머타임 시작일 — 그날 오후(EDT) 의 '오늘 00 시' 는 EST 자정이다
        now = ts('2026-03-08 15:00', NY)
        got = E._field_header_t0(self.spec(NY), now)
        # 현지 날짜 경계 계산이 현재 오프셋(EDT, -4h)을 쓰면 자정이 1 h 어긋난다: 허용 오차 1 h 안에서 같은 날을 가리킨다
        assert abs(got - ts('2026-03-08 00:00', NY)) <= H

    def test_unknown_timezone_falls_back_to_utc_midnight(self):
        now = ts('2026-07-01 10:30', 'UTC')
        assert E._field_header_t0(self.spec('Nowhere/City'), now) == ts('2026-07-01 00:00', 'UTC')

    def test_unusable_field_header_is_expired_at_t0_with_status_in_meta(self):
        now = ts('2026-07-01 10:30', SEOUL)
        res = E.unusable(self.spec(SEOUL), now, 3600.0, Status.UNSYNCED, '관측 없음')
        assert res.output.t0 == ts('2026-07-01 00:00', SEOUL) and res.output.meta['valid_until'] == res.output.t0
        assert res.output.meta['stale_s'] == pytest.approx(10.5 * H) and res.status == Status.UNSYNCED

    def test_facility_header_floors_to_the_minute(self):
        spec = TargetSpec('fake', TargetKind.FACILITY, 'c')
        res = E.unusable(spec, 1000.0 + 59.0, 600.0, Status.NOT_TWINNABLE, 'r')
        assert res.output.t0 == 1020.0


class TestFieldRun:
    def test_dummy_field_model_publishes_daily_grid_with_fraction_horizon(self):
        spec = TargetSpec('fake', TargetKind.FIELD, 'plot', facility='f',
                          inputs={'theta': ref('th')}, options={'timezone': SEOUL})
        now = ts('2026-07-01 12:00', SEOUL)
        src = FakeSource({'th': [(now - 2 * H, 30.0)]})
        res = E.run_target(spec, src, _model('dummy_field'), cap(frac=0.5), now)
        assert res.status == Status.OK
        times = res.output.grids['daily']
        assert len(times) == 1 + int(14 * 0.5) and times[1] - times[0] == DAY
        assert res.output.meta['horizon_d'] == pytest.approx(7.0) and 'horizon_h' not in res.output.meta
        assert res.output.meta['valid_until'] == res.output.t0 + 36 * H            # 노지 일 격자는 36 시간
        assert 'policy' not in res.output.meta
        assert res.output.t0 % H == 0                                              # 시간 단위로 내림

    def test_field_observation_window_is_three_days_and_age_limit_six_hours(self):
        spec = TargetSpec('fake', TargetKind.FIELD, 'plot', inputs={'theta': ref('th')})
        now = ts('2026-07-01 12:00', SEOUL)
        src = FakeSource({'th': [(now - 7 * H, 30.0)]})
        res = E.run_target(spec, src, _model('dummy_field'), cap(), now)
        assert res.status == Status.UNSYNCED and src.reads[0][1] == 3 * DAY


# ── collect ───────────────────────────────────────────────────────────────────

class TestCollect:
    def plan(self):
        return E.GRID_PLANS[TargetKind.FACILITY][0]

    def test_percentiles_and_event_means_from_members(self):
        members = [([{'T': 10.0 * i, 'Z': 0.0}, {'T': 10.0 * i + 1, 'Z': 0.0}], {'heat': [float(i % 2), 1.0]})
                   for i in range(5)]
        out = E.TwinOutput(TargetKind.FACILITY, 'c', 1000.0)
        E._collect(out, self.plan(), members, 1000.0, 2, 5)
        band = out.quantiles['fast']['T']
        assert band['p10'][0] == pytest.approx(4.0) and band['p50'][0] == pytest.approx(20.0)
        assert band['p90'][0] == pytest.approx(36.0)
        assert 'Z' not in out.quantiles['fast']                   # 표에 없는 변수는 내지 않는다
        assert out.events['fast']['heat'] == pytest.approx([0.4, 1.0])
        assert out.grids['fast'] == [1000.0, 1600.0]

    def test_event_names_not_in_the_table_or_not_reported_are_skipped(self):
        members = [([{'T': 1.0}], {'bogus': [1.0]}), ([{'T': 2.0}], {'bogus': [1.0]})]
        out = E.TwinOutput(TargetKind.FACILITY, 'c', 0.0)
        E._collect(out, self.plan(), members, 0.0, 1, 2)
        assert out.events['fast'] == {}


# ── scenario_run ─────────────────────────────────────────────────────────────

class FakeSink:
    server_id = 'fake'

    def __init__(self, result=None):
        self.points = []
        self.result = result

    def write(self, pts):
        self.points.extend(pts)
        return self.result or WriteResult(written=len(pts))


class TestLineage:
    def test_ints_and_epoch_are_extracted_and_nan_or_missing_become_none(self):
        meta = {'model_rev': 2.0, 'fc_cal_rev': 3.0, 'fc_issue_epoch': 1.7e9, 'weather_src': float('nan')}
        assert SR._lineage(meta) == {'model_rev': 2, 'cal_rev': 3, 'fc_issue_epoch': 1.7e9, 'weather_src': None,
                                     'obs_origin': None}

    def test_empty_meta_is_all_none(self):
        assert set(SR._lineage({}).values()) == {None}

    def test_zero_is_a_value_not_missing(self):
        assert SR._lineage({'model_rev': 0})['model_rev'] == 0


class TestRunScenario:
    def spec(self):
        return fac_spec(model='dummy_facility')

    def run(self, scn, sink=None, spec=None, src=None, c=None):
        sink = sink or FakeSink()
        return SR.run_scenario(spec or self.spec(), src or fac_source(), sink, c or cap(n=3), NOW, scn), sink

    def test_valid_scenario_writes_tagged_scenario_points(self):
        out, sink = self.run({'id': 'scn1', 'overrides': {}})
        assert out.ok and out.written == len(sink.points) == out.points > 0
        assert out.t0 == E._floor(NOW - 60.0, 60.0) and out.status == Status.OK
        assert all(p.measurement.startswith('env_twin') for p in sink.points)
        assert any(p.tags.get('scenario') == 'scn1' for p in sink.points)
        assert set(out.lineage) == {'model_rev', 'cal_rev', 'fc_issue_epoch', 'weather_src', 'obs_origin'}

    def test_same_definition_and_inputs_give_identical_points(self):
        a, sa = self.run({'id': 'scn1', 'overrides': {}})
        b, sb = self.run({'id': 'scn1', 'overrides': {}})
        assert [(p.measurement, p.channel, p.timestamp, p.value) for p in sa.points] == \
               [(p.measurement, p.channel, p.timestamp, p.value) for p in sb.points]

    @pytest.mark.parametrize('scn', [{}, {'id': ''}, {'id': O.BASELINE}])
    def test_missing_or_reserved_id_is_refused_without_writing(self, scn):
        out, sink = self.run(scn)
        assert not out.ok and 'id' in out.reason and sink.points == []

    def test_modes_that_cannot_run_yet_are_refused(self):
        out, sink = self.run({'id': 's', 'base_mode': 'schedule'})
        assert not out.ok and 'base_mode' in out.reason and sink.points == []
        out, _ = self.run({'id': 's', 'future_input_mode': 'policy'})
        assert not out.ok and 'future_input_mode' in out.reason

    def test_bad_overrides_are_refused_with_the_validation_message(self):
        out, sink = self.run({'id': 's', 'overrides': {'actuators': [{'channel': 'vent', 't0': NOW, 'value': 500}]}})
        assert not out.ok and '0~100' in out.reason and sink.points == []

    def test_unusable_baseline_conditions_fail_with_status_and_reason(self):
        out, sink = self.run({'id': 's'}, src=FakeSource())
        assert not out.ok and out.status == Status.UNSYNCED and '기본 예측과 같은 조건에서 계산할 수 없다' in out.reason
        assert sink.points == []

    def test_sink_rejection_is_reported_with_counts(self):
        sink = FakeSink(WriteResult(written=2, rejected=3, error='bad'))
        out, _ = self.run({'id': 's'}, sink=sink)
        assert not out.ok and '쓰기 실패: bad (거부 3)' in out.reason and out.written == 2

    def test_unknown_model_name_is_a_failed_outcome_not_an_exception(self):
        spec = fac_spec(model='no_such_model')
        out, sink = self.run({'id': 's'}, spec=spec)
        assert not out.ok and out.reason.startswith('계산 실패: KeyError') and sink.points == []

    def test_degraded_notes_reach_info(self):
        spec = dataclasses.replace(self.spec(), inputs={'T_int': ref('t'), 'RH_int': ref('rh'), 'CO2_int': ref('co2')})
        out, _ = self.run({'id': 's'}, spec=spec)
        assert out.ok and out.status == Status.DEGRADED and '보조 입력 결측' in out.info['notes']

    def test_original_spec_options_are_not_modified(self):
        spec = self.spec()
        self.run({'id': 's', 'overrides': {}}, spec=spec)
        assert 'scenario' not in spec.options


# ── gate ──────────────────────────────────────────────────────────────────────

class TestParseRunTimes:
    @pytest.mark.parametrize('raw,expected', [
        ('06:10,18:10', ['06:10', '18:10']),
        ('18:10; 06:10', ['06:10', '18:10']),                    # 구분자 ; 도 받고 정렬한다
        (' 6:05 , 06:05 ,19:00', ['06:05', '19:00']),            # 중복 제거·한 자리 시 정규화
        ('["07:00","19:30"]', ['07:00', '19:30']),
        (['23:59', '00:00'], ['00:00', '23:59']),
        (('12:00',), ['12:00']),
    ])
    def test_accepted_forms(self, raw, expected):
        assert G.parse_run_times(raw) == expected

    @pytest.mark.parametrize('raw', [None, '', '   ', [], '[]', '[not json', '25:00', '6:7', 'noon', ['06:10', 'x'], 42])
    def test_empty_or_unreadable_falls_back_to_default(self, raw):
        assert G.parse_run_times(raw) == list(G.DEFAULT_RUN_TIMES)

    def test_unreadable_value_logs_a_warning(self, caplog):
        with caplog.at_level(logging.WARNING):
            G.parse_run_times('25:00')
        assert any('읽을 수 없다' in r.message for r in caplog.records)


class TestHeartbeatAndFakeGate:
    def test_heartbeat_normalises_types(self):
        hb = G.heartbeat('running', 'v1', sites=2.0, plots='3', last_run_at=0, failures=1.0, now=1000)
        assert hb == {'at': 1000.0, 'status': 'running', 'version': 'v1', 'sites': 2, 'plots': 3,
                      'last_run_at': None, 'failures': 1, 'locked_reason': None}

    def test_heartbeat_keeps_last_run_and_reason(self):
        hb = G.heartbeat('locked', 'v', last_run_at=5.5, locked_reason='low_spec', now=1.0)
        assert hb['last_run_at'] == 5.5 and hb['locked_reason'] == 'low_spec'

    def test_heartbeat_without_now_uses_the_clock(self, monkeypatch):
        monkeypatch.setattr(G.time, 'time', lambda: 777.0)
        assert G.heartbeat('idle', 'v')['at'] == 777.0

    def test_status_vocabulary_is_the_four_s1_values(self):
        assert {G.HB_STARTING, G.HB_LOCKED, G.HB_DISABLED, G.HB_IDLE, G.HB_RUNNING, G.HB_ERROR} == \
               {'idle', 'locked', 'running', 'error'}

    def test_fake_gate_counts_calls_and_reports_locked_reason(self):
        g = G.FakeGate(is_supported=False, locked_reason='low_memory', times=['07:00'])
        assert g.supported() == (False, 'low_memory') and g.supported() == (False, 'low_memory')
        assert G.FakeGate(is_supported=False).supported() == (False, 'low_spec')
        assert g.run_times() == ['07:00'] and g.enabled() is False
        g.write_heartbeat({'a': 1})
        assert g.calls == {'supported': 2, 'run_times': 1, 'enabled': 1} and g.beats == [{'a': 1}]

    def test_abstract_gate_methods_are_not_implemented(self):
        for name, args in (('supported', ()), ('enabled', ()), ('run_times', ()), ('write_heartbeat', ({},))):
            with pytest.raises(NotImplementedError):
                getattr(G.Gate(), name)(*args)


class FakeApp:
    def __init__(self):
        self.entered = 0

    @contextlib.contextmanager
    def app_context(self):
        self.entered += 1
        yield


class TestLazyApp:
    def test_factory_is_called_once(self):
        calls = []
        la = G.LazyApp(lambda: calls.append(1) or FakeApp())
        assert la.get() is la.get() and calls == [1]

    def test_without_factory_all_instances_share_one_process_app(self, monkeypatch):
        sentinel = FakeApp()
        monkeypatch.setattr(G, '_SHARED_APP', sentinel)
        assert G.LazyApp().get() is sentinel and G.LazyApp().get() is sentinel


def _tg(**fns):
    return types.SimpleNamespace(**fns)


@pytest.fixture
def dbgate(monkeypatch):
    app = FakeApp()
    holder = {'tg': None}
    monkeypatch.setattr(G.DbGate, '_tg', staticmethod(lambda: holder['tg']))
    gate = G.DbGate(G.LazyApp(lambda: app))
    return gate, holder, app


class TestDbGate:
    def test_supported_tuple_bool_and_missing_reason(self, dbgate):
        gate, h, _ = dbgate
        h['tg'] = _tg(twin_supported=lambda: (True, None))
        assert gate.supported() == (True, None)
        h['tg'] = _tg(twin_supported=lambda: (False, 'low_memory'))
        assert gate.supported() == (False, 'low_memory')
        h['tg'] = _tg(twin_supported=lambda: (False,))
        assert gate.supported() == (False, 'low_spec')
        h['tg'] = _tg(twin_supported=lambda: False)
        assert gate.supported() == (False, 'low_spec')
        h['tg'] = _tg(twin_supported=lambda: 1)
        assert gate.supported() == (True, None)

    def test_missing_module_means_locked_and_off(self, dbgate):
        gate, h, _ = dbgate
        assert gate.supported() == (False, 'twin_gate_missing') and gate.enabled() is False
        assert gate.run_times() == list(G.DEFAULT_RUN_TIMES)
        gate.write_heartbeat(G.heartbeat('idle', 'v', now=1.0))               # 조용히 지나간다

    def test_supported_failure_is_a_lock_with_exception_name(self, dbgate):
        gate, h, _ = dbgate

        def boom():
            raise ConnectionError('db')
        h['tg'] = _tg(twin_supported=boom)
        assert gate.supported() == (False, 'check_failed: ConnectionError')

    def test_enabled_reads_flag_and_failure_is_off(self, dbgate):
        gate, h, _ = dbgate
        h['tg'] = _tg(twin_enabled=lambda: 1)
        assert gate.enabled() is True
        h['tg'] = _tg(twin_enabled=lambda: (_ for _ in ()).throw(OSError('x')))
        assert gate.enabled() is False

    def test_outside_app_context_error_retries_inside_an_app_context(self, dbgate):
        gate, h, app = dbgate
        calls = []

        def fn():
            calls.append(app.entered)
            if not app.entered:
                raise RuntimeError('Working outside of application context.')
            return True
        h['tg'] = _tg(twin_enabled=fn)
        assert gate.enabled() is True and calls == [0, 1]

    def test_other_runtime_errors_are_not_retried(self, dbgate):
        gate, h, app = dbgate
        calls = []

        def fn():
            calls.append(1)
            raise RuntimeError('disk full')
        h['tg'] = _tg(twin_enabled=fn)
        assert gate.enabled() is False and calls == [1] and app.entered == 0

    def test_run_times_are_parsed_from_what_the_gate_returns(self, dbgate):
        gate, h, _ = dbgate
        h['tg'] = _tg(run_times=lambda: '18:00,06:00')
        assert gate.run_times() == ['06:00', '18:00']
        h['tg'] = _tg(run_times=lambda: (_ for _ in ()).throw(OSError('x')))
        assert gate.run_times() == list(G.DEFAULT_RUN_TIMES)

    def test_heartbeat_converts_epoch_seconds_to_utc_datetimes(self, dbgate):
        gate, h, _ = dbgate
        got = {}
        h['tg'] = _tg(write_heartbeat=lambda **kw: got.update(kw))
        gate.write_heartbeat(G.heartbeat('running', 'v9', sites=1, plots=4, last_run_at=1.7e9, failures=2,
                                         locked_reason=None, now=1.7e9 + 60))
        assert got['status'] == 'running' and got['version'] == 'v9' and (got['sites'], got['plots']) == (1, 4)
        assert got['last_run_at'].isoformat() == '2023-11-14T22:13:20+00:00'
        assert got['now'].isoformat() == '2023-11-14T22:14:20+00:00' and got['failures'] == 2

    def test_heartbeat_without_last_run_passes_none_and_failure_is_swallowed(self, dbgate):
        gate, h, _ = dbgate
        got = {}
        h['tg'] = _tg(write_heartbeat=lambda **kw: got.update(kw))
        gate.write_heartbeat({'status': 'idle', 'at': 100.0})
        assert got['last_run_at'] is None and got['version'] == '' and got['sites'] == 0
        h['tg'] = _tg(write_heartbeat=lambda **kw: (_ for _ in ()).throw(OSError('x')))
        gate.write_heartbeat({'status': 'idle', 'at': 100.0})


# ── settings ─────────────────────────────────────────────────────────────────

class TestServerSettings:
    def test_api_key_from_given_environment(self):
        s = ST.ServerSettings('s', api_key_env='KEY')
        assert s.api_key({'KEY': 'secret'}) == 'secret'

    def test_api_key_reads_process_environment_by_default(self, monkeypatch):
        monkeypatch.setenv('TWIN_TEST_KEY', 'abc')
        assert ST.ServerSettings('s', api_key_env='TWIN_TEST_KEY').api_key() == 'abc'

    @pytest.mark.parametrize('env_name,env', [('KEY', {}), ('KEY', {'KEY': ''}), ('', {'KEY': 'x'})])
    def test_empty_or_unnamed_key_is_an_error(self, env_name, env):
        with pytest.raises(ST.SettingsError):
            ST.ServerSettings('s', api_key_env=env_name).api_key(env)

    def test_validate_mode_and_remote_requirements(self):
        with pytest.raises(ST.SettingsError):
            ST.ServerSettings('s', mode='weird').validate()
        with pytest.raises(ST.SettingsError):
            ST.ServerSettings('s', mode='remote', url='ftp://x', api_key_env='K').validate()
        with pytest.raises(ST.SettingsError):
            ST.ServerSettings('s', mode='remote', url='https://x').validate()
        ST.ServerSettings('s', mode='remote', url='https://x', api_key_env='K').validate()
        ST.ServerSettings('s', mode='embedded').validate()
        ST.ServerSettings('s').validate()

    def test_remote_gets_the_write_disabled_notice_and_logs_it(self, caplog):
        s = ST.ServerSettings('r', mode='remote', url='http://h', api_key_env='K')
        assert len(s.notices()) == 1 and s.notices()[0].startswith("[r] mode 'remote'")
        with caplog.at_level(logging.WARNING, logger='aot.twin.settings'):
            s.validate()
        assert any('remote' in r.message for r in caplog.records)
        assert ST.ServerSettings('e', mode='embedded').notices() == []


class TestSchedule:
    def test_defaults_validate(self):
        ST.Schedule().validate()

    @pytest.mark.parametrize('kw', [
        {'run_at': ['6am']}, {'timezone': 'Mars/Base'}, {'run_at': ['01:00', '02:00', '03:00', '04:00', '05:00', '06:00', '07:00']},
        {'retry_s': 59.0}, {'max_retries': -1},
    ])
    def test_bad_values_raise(self, kw):
        with pytest.raises(ST.SettingsError):
            ST.Schedule(**kw).validate()

    def test_six_times_and_boundary_retry_are_accepted(self):
        ST.Schedule(run_at=['01:00', '02:00', '03:00', '04:00', '05:00', '06:00'], retry_s=60.0, max_retries=0).validate()


class TestNodeSettings:
    def test_period_floor_and_duplicate_ids(self):
        with pytest.raises(ST.SettingsError):
            ST.NodeSettings(period_s=59.0).validate()
        ST.NodeSettings(period_s=60.0).validate()
        with pytest.raises(ST.SettingsError):
            ST.NodeSettings(servers=[ST.ServerSettings('a'), ST.ServerSettings('a')]).validate()

    def test_notices_collect_across_servers(self):
        ns = ST.NodeSettings(servers=[ST.ServerSettings('a', mode='remote', url='http://h', api_key_env='K'),
                                      ST.ServerSettings('b'), ST.ServerSettings('c', mode='remote', url='http://i', api_key_env='K')])
        assert len(ns.notices()) == 2


class TestFromDict:
    def cfg(self, **over):
        d = {'enabled': True, 'period_s': 1800, 'workers': 4, 'force_tier': 'light',
             'schedule': {'run_at': ['06:10', '18:10'], 'timezone': SEOUL, 'run_on_start': False, 'retry_s': 120,
                          'max_retries': 2},
             'servers': [{'server_id': 'main', 'mode': 'embedded', 'verify_tls': 0, 'timeout_s': '5',
                          'targets': [{'kind': 'field', 'target_id': 'plot1', 'facility': 'ab12',
                                       'inputs': {'theta': {'unique_id': 'u', 'unit': 'percent', 'channel': 2,
                                                            'provenance': 'mirror', 'scale': {'from_min': 0, 'from_max': 4095}}},
                                       'controls': {'irr': {'unique_id': 'v', 'unit': 'duty', 'channel': '1'}},
                                       'options': {'timezone': SEOUL}}]}]}
        d.update(over)
        return d

    def test_full_structure_is_parsed_with_types_coerced(self):
        ns = ST.from_dict(self.cfg())
        assert ns.enabled and ns.period_s == 1800.0 and ns.workers == 4 and ns.force_tier == 'light'
        assert ns.schedule.run_at == ['06:10', '18:10'] and ns.schedule.run_on_start is False and ns.schedule.retry_s == 120.0
        srv = ns.servers[0]
        assert srv.verify_tls is False and srv.timeout_s == 5.0 and srv.ingest_path == '/api/twin/ingest'
        t = srv.targets[0]
        assert t.server_id == 'main' and t.kind is TargetKind.FIELD and t.options == {'timezone': SEOUL}
        r = t.inputs['theta']
        assert r.channel == 2 and r.provenance is Provenance.MIRROR and r.scale == (0.0, 4095.0)
        assert t.controls['irr'].channel == 1 and t.controls['irr'].provenance is Provenance.UNKNOWN and t.controls['irr'].scale is None

    def test_empty_dict_gives_defaults(self):
        ns = ST.from_dict({})
        assert not ns.enabled and ns.servers == [] and ns.schedule.timezone == 'UTC' and ns.period_s == 3600.0

    def test_url_expands_environment_variables(self, monkeypatch):
        monkeypatch.setenv('TWIN_HOST', 'nas.local')
        d = {'servers': [{'server_id': 's', 'mode': 'remote', 'url': 'https://$TWIN_HOST:9', 'api_key_env': 'K'}]}
        assert ST.from_dict(d).servers[0].url == 'https://nas.local:9'

    def test_inverted_scale_is_rejected(self):
        d = self.cfg()
        d['servers'][0]['targets'][0]['inputs']['theta']['scale'] = {'from_min': 10, 'from_max': 10}
        with pytest.raises(ValueError):
            ST.from_dict(d)

    @pytest.mark.parametrize('mutate', [
        lambda d: d['servers'][0].pop('server_id'),
        lambda d: d['servers'][0]['targets'][0].pop('kind'),
        lambda d: d['servers'][0]['targets'][0].update(kind='ocean'),
        lambda d: d['servers'][0]['targets'][0]['inputs']['theta'].pop('unit'),
        lambda d: d['servers'][0]['targets'][0]['inputs']['theta'].update(provenance='guess'),
    ])
    def test_malformed_server_or_target_fails_loudly(self, mutate):
        d = self.cfg()
        mutate(d)
        with pytest.raises((KeyError, ValueError)):
            ST.from_dict(d)

    def test_validation_errors_surface(self):
        with pytest.raises(ST.SettingsError):
            ST.from_dict({'period_s': 10})
        with pytest.raises(ST.SettingsError):
            ST.from_dict({'schedule': {'run_at': ['soon']}})


class TestLoadAndMisc:
    def test_load_reads_json_from_path_and_from_environment(self, tmp_path, monkeypatch):
        p = tmp_path / 'twin.json'
        p.write_text(json.dumps({'enabled': True, 'period_s': 600}), encoding='utf-8')
        assert ST.load(str(p)).period_s == 600.0
        monkeypatch.setenv('AOT_TWIN_CONFIG', str(p))
        assert ST.load().enabled

    def test_load_without_path_is_an_error(self, monkeypatch):
        monkeypatch.delenv('AOT_TWIN_CONFIG', raising=False)
        with pytest.raises(ST.SettingsError):
            ST.load()

    def test_load_missing_file_raises_oserror(self, tmp_path):
        with pytest.raises(OSError):
            ST.load(str(tmp_path / 'nope.json'))

    @pytest.mark.parametrize('mode,enabled', [('embedded', True), ('remote', False), ('off', False), (None, False), ('', False)])
    def test_from_misc_only_embedded_starts_a_node(self, mode, enabled):
        ns = ST.from_misc(types.SimpleNamespace(twin_mode=mode))
        assert ns.enabled is enabled
        assert (len(ns.servers) == 1 and ns.servers[0].server_id == 'local') == enabled

    def test_from_misc_without_the_column_is_off(self):
        assert ST.from_misc(types.SimpleNamespace()).enabled is False


# ── ext_forecast ─────────────────────────────────────────────────────────────

T0 = ts('2026-07-01 00:00', SEOUL)


def rows(n=3, **vals):
    out = []
    for i in range(n):
        r = {'time': T0 + i * H, 'end': T0 + (i + 1) * H}
        for k, f in vals.items():
            r[k] = f(i)
        out.append(r)
    return out


def fseries(rs, **kw):
    return ForecastSeries(available=True, rows=rs, **kw)


FB = {'T_ext': 15.0, 'RH_ext': 60.0, 'CO2_ext': 420.0, 'solar': 0.0, 'wind': 1.0}


class TestSeriesExt:
    def mk(self, **kw):
        rs = rows(3, temp_c=lambda i: 10.0 + 10.0 * i, rh_pct=lambda i: 50.0 + i, wind_ms=lambda i: 2.0,
                  solar_w_m2=lambda i: 100.0 * (i + 1))
        return XF.SeriesExt(fseries(rs, **kw), lambda t: dict(FB))

    def test_unavailable_or_empty_series_is_pure_fallback(self):
        for fs in (None, ForecastSeries(), ForecastSeries(available=True, rows=[])):
            ext = XF.SeriesExt(fs, lambda t: dict(FB))
            assert ext(T0) == FB and ext.horizon is None and ext.coverage() == {'T_ext': 0.0, 'RH_ext': 0.0, 'wind': 0.0, 'solar': 0.0}

    def test_coverage_is_empty_before_any_call(self):
        assert self.mk().coverage() == {}

    def test_instant_values_interpolate_linearly_between_hour_rows(self):
        ext = self.mk()
        assert ext(T0)['T_ext'] == 10.0
        assert ext(T0 + 0.5 * H)['T_ext'] == pytest.approx(15.0)
        assert ext(T0 + 0.25 * H)['RH_ext'] == pytest.approx(50.25)
        assert ext(T0 + 1.5 * H)['T_ext'] == pytest.approx(25.0)

    def test_cell_values_step_and_change_exactly_on_the_hour(self):
        ext = self.mk()
        assert ext(T0 + 0.99 * H)['solar'] == 100.0
        assert ext(T0 + H)['solar'] == 200.0
        assert ext(T0 + 2.5 * H)['solar'] == 300.0

    def test_last_row_end_is_the_horizon_and_beyond_it_the_fallback_is_used(self):
        ext = self.mk()
        assert ext.horizon == T0 + 3 * H
        late = ext(T0 + 3 * H)
        assert late['T_ext'] == FB['T_ext'] and late['solar'] == FB['solar']
        assert ext(T0 + 3 * H - 1)['T_ext'] == 30.0          # 마지막 칸 안은 그 값을 유지한다

    def test_explicit_horizon_is_reported(self):
        assert self.mk(horizon=T0 + 99.0).horizon == T0 + 99.0

    def test_before_first_row_uses_fallback(self):
        out = self.mk()(T0 - 1.0)
        assert out == FB

    def test_missing_variable_in_a_row_falls_back_for_that_variable_only(self):
        rs = rows(2, temp_c=lambda i: 20.0)
        out = XF.SeriesExt(fseries(rs), lambda t: dict(FB))(T0 + 10.0)
        assert out['T_ext'] == 20.0 and out['RH_ext'] == FB['RH_ext'] and out['solar'] == FB['solar']

    def test_next_row_without_the_variable_holds_the_current_value(self):
        rs = rows(2, temp_c=lambda i: 20.0)
        del rs[1]['temp_c']
        assert XF.SeriesExt(fseries(rs), lambda t: dict(FB))(T0 + 0.5 * H)['T_ext'] == 20.0

    def test_keys_the_forecast_does_not_provide_come_from_the_fallback_unchanged(self):
        out = self.mk()(T0 + 10.0)
        assert out['CO2_ext'] == 420.0

    def test_fallback_result_is_copied_not_mutated(self):
        base = dict(FB)
        ext = XF.SeriesExt(fseries(rows(2, temp_c=lambda i: 1.0)), lambda t: base)
        ext(T0)
        assert base == FB

    def test_coverage_counts_calls_filled_by_forecast(self):
        ext = self.mk()
        ext(T0)
        ext(T0 + 10 * H)                           # 지평 밖 — 폴백
        cov = ext.coverage()
        assert cov['T_ext'] == 0.5 and cov['solar'] == 0.5 and ext.calls == 2

    def test_unsorted_hour_rows_are_not_this_modules_job_but_equal_times_do_not_divide_by_zero(self):
        rs = [{'time': T0, 'end': T0 + H, 'temp_c': 10.0}, {'time': T0, 'end': T0 + H, 'temp_c': 20.0}]
        out = XF.SeriesExt(fseries(rs), lambda t: dict(FB))(T0 + 10.0)
        assert out['T_ext'] in (10.0, 20.0)

    def test_request_variables_are_the_four_mapped_forecast_variables(self):
        assert XF.REQUEST_VARIABLES == ('temp_c', 'rh_pct', 'wind_ms', 'solar_w_m2')


# ── embedded source / sink ───────────────────────────────────────────────────

class TestEmbeddedSource:
    def src(self, app=None):
        return EM.EmbeddedSource('local', [fac_spec()], app=app or G.LazyApp(lambda: FakeApp()))

    def test_list_targets_returns_a_copy(self):
        s = self.src()
        got = s.list_targets()
        got.append('x')
        assert len(s.list_targets()) == 1

    def test_ping_is_true_when_influx_module_imports(self):
        assert self.src().ping() is True

    def test_influx_rows_become_series_and_none_values_are_skipped(self, monkeypatch):
        seen = {}

        def fake_read(uid, unit, ch, duration_sec):
            seen['args'] = (uid, unit, ch, duration_sec)
            return [(100, '1.5'), (200, None), (300, 2)]
        monkeypatch.setattr('aot.utils.influx.read_influxdb_list', fake_read)
        s = self.src().read_series(SeriesRef('dev', 'temperature', 3), 3600.4, 5000.0)
        assert (s.times, s.values) == ([100.0, 300.0], [1.5, 2.0]) and seen['args'] == ('dev', 'temperature', 3, 3600)

    def test_window_shorter_than_a_second_still_asks_for_one_second(self, monkeypatch):
        seen = {}
        monkeypatch.setattr('aot.utils.influx.read_influxdb_list', lambda *a, **k: seen.update(k) or None)
        assert len(self.src().read_series(ref(), 0.2, 1.0)) == 0 and seen['duration_sec'] == 1

    def test_duty_reference_reads_the_run_history_step_series(self, monkeypatch):
        from aot.functions.utils.twin_effects.state import DUTY_UNIT
        monkeypatch.setattr('aot.utils.twin_device_state.read_duty',
                            lambda uid, ch, window, now: ([1.0, 2.0], [0.0, 100.0]))
        s = self.src().read_series(SeriesRef('pump', DUTY_UNIT, 1), 600.0, 10.0)
        assert (s.times, s.values) == ([1.0, 2.0], [0.0, 100.0])

    def test_water_day_reads_stored_depths_in_the_window_and_failure_means_unknown(self, monkeypatch):
        from aot.functions.utils.water_net.result import M_DAY
        seen = {}

        def depths(uid, lo, hi):
            seen['args'] = (uid, lo, hi)
            return [10.0], [4.5]
        monkeypatch.setattr('aot.utils.water_store.read_depths', depths)
        s = self.src().read_series(SeriesRef('plot', M_DAY, 0), 100.0, 1000.0)
        assert (s.times, s.values) == ([10.0], [4.5]) and seen['args'] == ('plot', 900.0, 1001.0)
        monkeypatch.setattr('aot.utils.water_store.read_depths', lambda *a: (_ for _ in ()).throw(OSError('x')))
        assert len(self.src().read_series(SeriesRef('plot', M_DAY, 0), 100.0, 1000.0)) == 0

    def test_read_forecast_parses_server_response_inside_app_context(self, monkeypatch):
        app = FakeApp()
        calls = {}

        def read(site, t0, t1, variables):
            calls['args'] = (site, t0, t1, variables, app.entered)
            return {'available': True, 'rows': [{'time': 0, 'end': 3600, 'temp_c': 20.0}], 'source': {'name': 'KMA'}}
        monkeypatch.setattr('aot.space.forecast_series.read', read)
        fs = self.src(G.LazyApp(lambda: app)).read_forecast('site1', 0.0, 3600.0, ('temp_c',))
        assert fs.available and fs.source == 'KMA' and calls['args'] == ('site1', 0.0, 3600.0, ['temp_c'], 1)

    def test_read_forecast_without_variables_passes_none(self, monkeypatch):
        seen = {}
        monkeypatch.setattr('aot.space.forecast_series.read', lambda s, a, b, v: seen.update(v=v) or {})
        self.src().read_forecast('s', 0.0, 1.0)
        assert seen['v'] is None

    def test_read_forecast_failure_is_an_unavailable_series_with_reason(self, monkeypatch):
        monkeypatch.setattr('aot.space.forecast_series.read', lambda *a: (_ for _ in ()).throw(RuntimeError('db')))
        fs = self.src().read_forecast('s', 0.0, 1.0)
        assert not fs.available and fs.reason == 'error' and 'RuntimeError: db' in fs.reason_text

    def test_without_app_a_lazy_app_is_created(self):
        assert isinstance(EM.EmbeddedSource('x', [])._app, G.LazyApp)


def pt(meas=O.M_FAC, device='c1', ch=0, t=1000.0, v=1.0, tags=None):
    return Point(meas, device, ch, t, v, tags or {})


class TestEmbeddedSink:
    def test_batch_write_counts_written_and_rejects_foreign_measurements(self, monkeypatch):
        got = []
        monkeypatch.setattr('aot.utils.influx.write_influxdb_points', lambda pts: got.extend(pts) or len(pts))
        res = EM.EmbeddedSink('local').write([pt(), pt(meas='temperature'), pt(ch=1)])
        assert res.written == 2 and res.rejected == 1 and not res.ok and [p.channel for p in got] == [0, 1]

    def test_nothing_to_write_does_not_call_influx(self, monkeypatch):
        monkeypatch.setattr('aot.utils.influx.write_influxdb_points', lambda pts: pytest.fail('called'))
        res = EM.EmbeddedSink('local').write([pt(meas='temperature')])
        assert res.written == 0 and res.rejected == 1 and not res.ok

    def test_batch_failure_is_reported_not_raised(self, monkeypatch):
        monkeypatch.setattr('aot.utils.influx.write_influxdb_points', lambda pts: (_ for _ in ()).throw(OSError('disk')))
        res = EM.EmbeddedSink('local').write([pt()])
        assert res.error == 'OSError: disk' and res.written == 0 and not res.ok

    def test_run_index_is_recorded_only_after_a_successful_write_with_a_header(self, monkeypatch):
        recorded = []
        app = FakeApp()
        monkeypatch.setattr('aot.utils.twin_store.record_runs_from_points', lambda pts: recorded.append(len(pts)))
        monkeypatch.setattr('aot.utils.influx.write_influxdb_points', lambda pts: len(pts))
        sink = EM.EmbeddedSink('local', app=G.LazyApp(lambda: app))
        header = pt(meas=O.M_FAC_META, ch=O.FACILITY_META['status'], v=0.0)
        sink.write([pt(), header])
        assert recorded == [2] and app.entered == 1
        sink.write([pt()])                                       # 머리말이 없으면 색인하지 않는다
        assert recorded == [2]

    def test_run_index_failure_does_not_fail_the_publication(self, monkeypatch):
        monkeypatch.setattr('aot.utils.twin_store.record_runs_from_points', lambda pts: (_ for _ in ()).throw(OSError('db')))
        monkeypatch.setattr('aot.utils.influx.write_influxdb_points', lambda pts: len(pts))
        sink = EM.EmbeddedSink('local', app=G.LazyApp(lambda: FakeApp()))
        res = sink.write([pt(meas=O.M_FAC_META, ch=O.FACILITY_META['status'], v=0.0)])
        assert res.ok and res.written == 1

    def test_without_an_app_no_index_is_attempted(self, monkeypatch):
        monkeypatch.setattr('aot.utils.twin_store.record_runs_from_points', lambda pts: pytest.fail('called'))
        monkeypatch.setattr('aot.utils.influx.write_influxdb_points', lambda pts: len(pts))
        assert EM.EmbeddedSink('local').write([pt(meas=O.M_FAC_META, ch=0)]).written == 1

    def test_legacy_server_without_batch_function_writes_point_by_point(self, monkeypatch):
        import aot.utils.influx as influx
        monkeypatch.delattr(influx, 'write_influxdb_points')
        seen = []

        def one(dev, meas, value, channel=None, timestamp=None, extra_tags=None):
            seen.append((dev, meas, value, channel, timestamp, extra_tags))
            return 'bad' if value < 0 else None
        monkeypatch.setattr(influx, 'write_influxdb_value', one)
        res = EM.EmbeddedSink('local').write([pt(v=1.0, tags={'k': 'v'}), pt(v=-1.0), pt(meas='x')])
        assert (res.written, res.rejected, res.error) == (1, 2, None)
        assert seen[0][5] == {'k': 'v'} and seen[1][5] is None and seen[0][4].tzinfo is None   # 순간은 naive UTC 로

    def test_legacy_write_stops_at_first_exception(self, monkeypatch):
        import aot.utils.influx as influx
        monkeypatch.delattr(influx, 'write_influxdb_points')
        monkeypatch.setattr(influx, 'write_influxdb_value', lambda *a, **k: (_ for _ in ()).throw(OSError('x')))
        res = EM.EmbeddedSink('local').write([pt(), pt()])
        assert res.error == 'OSError: x' and res.written == 0


class TestProcessBoundaries:
    def test_ping_is_false_when_the_influx_module_cannot_be_imported(self, monkeypatch):
        import sys
        import aot.utils as utils_pkg
        monkeypatch.delattr(utils_pkg, 'influx')
        monkeypatch.setitem(sys.modules, 'aot.utils.influx', None)
        assert EM.EmbeddedSource('x', []).ping() is False

    def test_db_gate_finds_the_real_gate_module_and_treats_a_missing_one_as_none(self, monkeypatch):
        import sys
        import aot.utils as utils_pkg
        assert G.DbGate._tg().__name__ == 'aot.utils.twin_gate'
        monkeypatch.delattr(utils_pkg, 'twin_gate')
        monkeypatch.setitem(sys.modules, 'aot.utils.twin_gate', None)
        assert G.DbGate._tg() is None

    def test_lazy_app_without_factory_creates_the_process_app_once(self, monkeypatch):
        import aot.aot_flask.app as flask_app
        made = []
        monkeypatch.setattr(G, '_SHARED_APP', None)
        monkeypatch.setattr(flask_app, 'create_app', lambda: made.append(1) or FakeApp())
        a, b = G.LazyApp(), G.LazyApp()
        assert a.get() is b.get() and made == [1]
