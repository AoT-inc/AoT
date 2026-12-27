# coding=utf-8
"""`aot/aot_flask/geo/plot_resource_usage.py` — 구획이 쓴 자원 장치의 가동시간·물량 요약.

물량 계산은 `water_net_link.plot_water` 하나이므로(여기서는 경계로 대체) 이 모듈이 책임지는 것은 장치 걸러내기·중복 제거·
현지 날짜 경계·합계 규칙(근거 없는 장치를 0 으로 더하지 않기)이다.
"""
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
import pytz

from aot.aot_flask.geo import plot_resource_usage as U

SEOUL = pytz.timezone('Asia/Seoul')
TODAY = date(2026, 3, 10)


class FakeWater:
    """`PlotWater` 의 읽는 면만 흉내: 장치별 유량·물량·설계 물량."""

    def __init__(self, flows=None, litres_per_s=0.5, design_factor=None, area_m2=None):
        self.flows = flows or {}
        self._lps = litres_per_s
        self._design = design_factor
        self.area_m2 = area_m2

    def litres(self, oid, by_day):
        return round(sum(by_day.values()) * self._lps, 1)

    def design(self, oid, by_day):
        if self._design is None:
            return None
        return round(sum(by_day.values()) * self._lps * self._design, 1)


@pytest.fixture
def env(monkeypatch):
    """경계(구획 장치 조회·가동 기록·시계·회로 물량)만 대체한다."""
    from aot.space import plot_context
    from aot.utils import runtime, timekit, water_net_link
    st = SimpleNamespace(actuators=[], unassigned=0, kinds={'valve', 'pump'}, seconds={}, water=FakeWater(),
                         stage=None, roles={}, asked=[])
    monkeypatch.setattr(plot_context, 'actuators_for_plot', lambda plot: (st.actuators, st.unassigned))
    monkeypatch.setattr(plot_context, 'resource_fitting_kinds', lambda: st.kinds)
    monkeypatch.setattr(plot_context, 'stage_of', lambda plot: st.stage)
    monkeypatch.setattr(plot_context, 'outputs_for_role', lambda role, plot: st.roles[role])
    monkeypatch.setattr(timekit, 'tz_of', lambda where, *a, **k: SEOUL)
    monkeypatch.setattr(timekit, 'utc_now', lambda: datetime(2026, 3, 10, 5, 0, tzinfo=timezone.utc))   # 서울 14시

    def secs(oid, s, e, tz=None, granularity=None):
        st.asked.append((oid, s, e))
        v = st.seconds[oid]
        if isinstance(v, Exception):
            raise v
        return v
    monkeypatch.setattr(runtime, 'get_operational_seconds_by_day', secs)
    monkeypatch.setattr(water_net_link, 'plot_water', lambda plot, s, e, tz: st.water)
    return st


PLOT = SimpleNamespace(unique_id='plot-1')


class TestUsageForPlot:
    def test_no_plot_is_empty_shape(self, env):
        out = U.usage_for_plot(None)
        assert out['devices'] == [] and out['today'] is None and out['totals']['litres_window'] is None

    def test_actuator_lookup_failure_gives_empty_not_error(self, env, monkeypatch):
        from aot.space import plot_context
        monkeypatch.setattr(plot_context, 'actuators_for_plot', lambda p: (_ for _ in ()).throw(RuntimeError('db')))
        assert U.usage_for_plot(PLOT)['devices'] == []

    def test_no_actuators_keeps_unassigned_count(self, env):
        env.unassigned = 3
        out = U.usage_for_plot(PLOT)
        assert out['devices'] == [] and out['unassigned_areas'] == 3

    def test_window_covers_seven_local_days_ending_today(self, env):
        env.actuators = [{'output_id': 'v1', 'name': '밸브', 'kind': 'valve'}]
        env.seconds = {'v1': {}}
        out = U.usage_for_plot(PLOT)
        assert out['today'] == '2026-03-10'
        oid, start, end = env.asked[0]
        # 서울 3/4 0시 = UTC 3/3 15:00, 끝 = 3/11 0시(서울) = UTC 3/10 15:00 — 7일(168시간)
        assert start.startswith('2026-03-03T15:00:00') and end.startswith('2026-03-10T15:00:00')

    def test_today_is_the_plots_local_date_not_the_server_date(self, env, monkeypatch):
        from aot.utils import timekit
        # UTC 3/9 16:00 은 서울 3/10 01:00
        monkeypatch.setattr(timekit, 'utc_now', lambda: datetime(2026, 3, 9, 16, 0, tzinfo=timezone.utc))
        env.actuators = [{'output_id': 'v1', 'name': 'a', 'kind': 'valve'}]
        env.seconds = {'v1': {}}
        assert U.usage_for_plot(PLOT)['today'] == '2026-03-10'

    def test_days_argument_changes_window_and_never_below_one(self, env):
        env.actuators = [{'output_id': 'v1', 'name': 'a', 'kind': 'valve'}]
        env.seconds = {'v1': {}}
        U.usage_for_plot(PLOT, days=1)
        _o, s, e = env.asked[-1]
        assert s.startswith('2026-03-09T15:00:00') and e.startswith('2026-03-10T15:00:00')
        U.usage_for_plot(PLOT, days=0)
        assert env.asked[-1][1].startswith('2026-03-09T15:00:00')

    def test_non_resource_kinds_are_dropped_unknown_kinds_kept_duplicates_counted_once(self, env):
        env.actuators = [{'output_id': 'w1', 'name': '측창', 'kind': 'side_window'},
                         {'output_id': 'v1', 'name': '밸브', 'kind': 'valve'},
                         {'output_id': 'v1', 'name': '밸브(시설 피팅)', 'kind': 'valve'},
                         {'output_id': 'f1', 'name': '노지 밸브', 'kind': None},
                         {'output_id': None, 'name': '고아', 'kind': 'valve'}]
        env.seconds = {'v1': {TODAY: 60.0}, 'f1': {TODAY: 30.0}}
        out = U.usage_for_plot(PLOT)
        assert [d['output_id'] for d in out['devices']] == ['f1', 'v1']       # 이름순: '노지 밸브' < '밸브'
        assert out['totals']['seconds_today'] == 90                           # 두 번 세면 150

    def test_devices_sorted_by_name_then_id(self, env):
        env.actuators = [{'output_id': 'b', 'name': 'x', 'kind': 'valve'}, {'output_id': 'a', 'name': 'x', 'kind': 'valve'},
                         {'output_id': 'c', 'name': None, 'kind': 'valve'}]
        env.seconds = {'a': {}, 'b': {}, 'c': {}}
        assert [d['output_id'] for d in U.usage_for_plot(PLOT)['devices']] == ['c', 'a', 'b']

    def test_declared_roles_are_attached(self, env):
        env.actuators = [{'output_id': 'v1', 'name': 'a', 'kind': 'valve'}]
        env.seconds = {'v1': {}}
        env.stage = {'resources': [{'role': 'irrigation', 'found': True}, {'role': 'light', 'found': False},
                                   {'role': None, 'found': True}, {'role': 'fert', 'found': True}]}
        env.roles = {'irrigation': (['v1'], 'ok'), 'fert': (['v1', 'v2'], 'ok')}
        assert U.usage_for_plot(PLOT)['devices'][0]['roles'] == ['fert', 'irrigation']


class TestRolesByOutput:
    def test_stage_failure_is_empty(self, monkeypatch):
        from aot.space import plot_context
        monkeypatch.setattr(plot_context, 'stage_of', lambda p: (_ for _ in ()).throw(RuntimeError('x')))
        assert U._roles_by_output(PLOT) == {}

    def test_role_lookup_failure_or_non_ok_reason_skips_that_role(self, monkeypatch):
        from aot.space import plot_context
        monkeypatch.setattr(plot_context, 'stage_of', lambda p: {'resources': [
            {'role': 'a', 'found': True}, {'role': 'b', 'found': True}, {'role': 'c', 'found': True}]})
        table = {'a': (['o1'], 'ambiguous'), 'c': (['o3'], 'ok')}

        def outputs_for_role(role, plot):
            if role == 'b':
                raise RuntimeError('boom')
            return table[role]
        monkeypatch.setattr(plot_context, 'outputs_for_role', outputs_for_role)
        assert U._roles_by_output(PLOT) == {'o3': ['c']}

    def test_no_stage_is_empty(self, monkeypatch):
        from aot.space import plot_context
        monkeypatch.setattr(plot_context, 'stage_of', lambda p: None)
        assert U._roles_by_output(PLOT) == {}


class TestWaterAndSecondsReaders:
    def test_water_failure_degrades_to_empty_water(self, monkeypatch):
        from aot.utils import water_net_link
        monkeypatch.setattr(water_net_link, 'plot_water', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('influx')))
        w = U._water_for(PLOT, 's', 'e', SEOUL)
        assert isinstance(w, water_net_link.PlotWater) and w.flows == {}

    def test_seconds_failure_or_none_gives_empty_dict(self, monkeypatch):
        from aot.utils import runtime
        monkeypatch.setattr(runtime, 'get_operational_seconds_by_day', lambda *a, **k: (_ for _ in ()).throw(OSError()))
        assert U._seconds_by_day('o', 's', 'e', SEOUL) == {}
        monkeypatch.setattr(runtime, 'get_operational_seconds_by_day', lambda *a, **k: None)
        assert U._seconds_by_day('o', 's', 'e', SEOUL) == {}


class TestDeviceRow:
    def test_without_flow_basis_litres_are_none_and_not_dry(self):
        row = U._device_row('o', 'n', {TODAY: 61.4}, TODAY, FakeWater(), None)
        assert row['litres_window'] is None and row['dry_here'] is False and row['source'] is None
        assert row['seconds_today'] == 61 and row['has_records'] is True and row['roles'] == []

    def test_flow_without_lph_means_no_emitter_in_this_plot(self):
        row = U._device_row('o', 'n', {}, TODAY, FakeWater(flows={'o': {'lph': 0}}), ['b', 'a'])
        assert row['dry_here'] is True and row['litres_window'] is None
        assert row['roles'] == ['a', 'b'] and row['has_records'] is False

    def test_litres_split_today_and_window(self):
        w = FakeWater(flows={'o': {'lph': 600, 'share': 0.5, 'source': 'map'}}, litres_per_s=0.2)
        row = U._device_row('o', 'n', {TODAY: 100.0, date(2026, 3, 9): 50.0}, TODAY, w, None)
        assert row['litres_today'] == 20.0 and row['litres_window'] == 30.0
        assert row['share'] == 0.5 and row['source'] == 'map' and 'design_litres_window' not in row

    def test_missing_or_zero_share_defaults_to_whole(self):
        w = FakeWater(flows={'o': {'lph': 600, 'share': 0}})
        assert U._device_row('o', 'n', {}, TODAY, w, None)['share'] == 1.0

    def test_supply_limited_flag_and_depth_when_solved(self):
        # 실제 물량이 설계 물량보다 0.05 L 넘게 모자라면 공급 한계
        w = FakeWater(flows={'o': {'lph': 600}}, litres_per_s=1.0, design_factor=1.25, area_m2=100.0)
        row = U._device_row('o', 'n', {TODAY: 100.0}, TODAY, w, None)
        assert row['design_litres_window'] == 125.0 and row['limited'] is True
        assert row['mm_window'] == pytest.approx(1.0)               # 100 L ÷ 100 m²

    def test_not_limited_when_design_equals_delivered(self):
        w = FakeWater(flows={'o': {'lph': 600}}, litres_per_s=1.0, design_factor=1.0)
        row = U._device_row('o', 'n', {TODAY: 100.0}, TODAY, w, None)
        assert row['limited'] is False and 'mm_window' not in row


class TestFold:
    def _row(self, lit, share=1.0, secs=10, rec=True, design=None, mm=None, limited=False):
        r = {'litres_window': lit, 'litres_today': lit, 'share': share, 'seconds_today': secs,
             'seconds_window': secs * 2, 'has_records': rec}
        if design is not None:
            r.update(design_litres_window=design, limited=limited)
            if mm is not None:
                r['mm_window'] = mm
        return r

    def test_empty(self):
        out = U._fold([])
        assert out['litres_window'] is None and out['estimated'] is False and out['has_records'] is False

    def test_devices_without_basis_are_not_added_as_zero(self):
        out = U._fold([self._row(10.04), self._row(None, share=None), self._row(5.0)])
        assert out['litres_window'] == 15.0 and out['seconds_today'] == 30 and out['estimated'] is True

    def test_share_only_when_all_equal(self):
        assert U._fold([self._row(1, 0.5), self._row(2, 0.5)])['share'] == 0.5
        assert U._fold([self._row(1, 0.5), self._row(2, 1.0)])['share'] is None

    def test_only_unsolved_devices_have_no_design_keys(self):
        assert 'design_litres_window' not in U._fold([self._row(1)])

    def test_design_total_limited_any_and_depth_only_when_every_water_device_has_it(self):
        both = U._fold([self._row(10, design=12, mm=0.5, limited=True), self._row(20, design=20, mm=1.0)])
        assert both['design_litres_window'] == 32.0 and both['limited'] is True and both['mm_window'] == 1.5
        partial = U._fold([self._row(10, design=12, mm=0.5), self._row(20)])      # 한 장치는 회로를 못 풀었다
        assert 'mm_window' not in partial and partial['design_litres_window'] == 12.0
