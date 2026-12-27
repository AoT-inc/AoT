# coding=utf-8
"""`aot/utils/water_estimate.py` — 켜기 전 물량 사전 계산과 승인 문구.

계산은 `water_net_link.planned_water`/`planned_output_water` 하나(여기서는 I/O 경계로 대체)이고, 이 모듈은 가정·검증·
오류 변환·문구만 책임진다. 실패를 설계값으로 내려앉히지 않는다(ops-archive 「물 결과는 저장하지만…」).
"""
import logging
from types import SimpleNamespace

import pytest

from aot.utils import water_estimate as E

NOW = 1_800_000_000.0


def _res(litres=1200.0, design=1500.0, kwh=None, supply=None, rev='rev-a', runs=1):
    return {'runs': [{'litres': litres}] * runs, 'network_rev': rev, 'supply': supply or [],
            'totals': {'litres': litres, 'design_litres': design, 'kwh': kwh, 'kwh_basis': None}}


def _water(res=None, area=600.0, caveats=None, flows=('f',), plot_id='plot-1'):
    return SimpleNamespace(result=res, area_m2=area, caveats=caveats or [], flows=list(flows), plot_id=plot_id)


def _plot(active=True, name='A동', subject='딸기', uid='plot-1'):
    return SimpleNamespace(unique_id=uid, name=name, subject=subject, is_active=lambda: active)


@pytest.fixture
def flows(monkeypatch):
    from aot.aot_flask.geo import plot_journal
    table = {'o1': {'lph': 600.0}, 'o2': {'lph': None}}
    monkeypatch.setattr(plot_journal, 'irrigation_flow_for_plot', lambda plot: table)
    return table


@pytest.fixture(autouse=True)
def seoul(monkeypatch):
    import pytz
    monkeypatch.setattr('aot.utils.timekit.tz_of', lambda where, *a, **k: pytz.timezone('Asia/Seoul'))


class TestWateringOutputs:
    def test_keeps_only_outputs_with_a_known_flow(self, flows):
        assert E.watering_outputs(_plot()) == {'o1': {'lph': 600.0}}

    def test_none_flow_table_is_empty(self, monkeypatch):
        from aot.aot_flask.geo import plot_journal
        monkeypatch.setattr(plot_journal, 'irrigation_flow_for_plot', lambda plot: None)
        assert E.watering_outputs(_plot()) == {}


class TestPlotLabel:
    def test_name_then_subject_then_generic(self):
        assert E.plot_label(SimpleNamespace(name='A동', subject='딸기')) == 'A동'
        assert E.plot_label(SimpleNamespace(name='', subject='딸기')) == '딸기'
        assert E.plot_label(SimpleNamespace(name=None, subject=None)) == '구획'


class TestPlotsForOutputs:
    def test_only_plots_the_output_actually_waters(self, monkeypatch):
        a, b = _plot(uid='a'), _plot(uid='b')
        monkeypatch.setattr(E, '_candidate_plots', lambda ids: [a, b])
        monkeypatch.setattr(E, 'watering_outputs', lambda p: {'o1': {}} if p is a else {'o9': {}})
        assert E.plots_for_outputs(['o1']) == [(a, ['o1'])]

    def test_scan_is_capped(self, monkeypatch):
        seen = []
        plots = [_plot(uid=str(i)) for i in range(E.MAX_PLOTS_SCANNED + 10)]
        monkeypatch.setattr(E, '_candidate_plots', lambda ids: plots)
        monkeypatch.setattr(E, 'watering_outputs', lambda p: seen.append(p) or {})
        E.plots_for_outputs(['o1'])
        assert len(seen) == E.MAX_PLOTS_SCANNED

    def test_candidates_are_active_facility_plots_or_plots_on_the_devices_map(self, monkeypatch):
        from aot.aot_flask.geo.plot_journal import mapview
        from aot.space import plot_context
        fac = SimpleNamespace(facility_uuid='F', geo_id=None)
        field_on_map = SimpleNamespace(facility_uuid=None, geo_id='m1')
        field_elsewhere = SimpleNamespace(facility_uuid=None, geo_id='m2')
        monkeypatch.setattr(plot_context, 'active_plots', lambda: [fac, field_on_map, field_elsewhere])
        monkeypatch.setattr(mapview, '_device_area_shapes', lambda oid: [SimpleNamespace(geo_id='m1')])
        assert E._candidate_plots(['o1']) == [fac, field_on_map]

    def test_device_without_area_polygon_has_only_facility_candidates(self, monkeypatch):
        from aot.aot_flask.geo.plot_journal import mapview
        from aot.space import plot_context
        fac = SimpleNamespace(facility_uuid='F', geo_id=None)
        field = SimpleNamespace(facility_uuid=None, geo_id='m1')
        monkeypatch.setattr(plot_context, 'active_plots', lambda: [fac, field])
        monkeypatch.setattr(mapview, '_device_area_shapes', lambda oid: [])
        assert E._candidate_plots(['o1']) == [fac]


class TestEstimate:
    def _planned(self, monkeypatch, water):
        from aot.utils import water_net_link
        seen = {}

        def fake(plot, spans, tz):
            seen.update(spans=spans)
            return water
        monkeypatch.setattr(water_net_link, 'planned_water', fake)
        return seen

    @pytest.mark.parametrize('seconds', [0, -5, None, ''])
    def test_nonpositive_duration_is_an_error(self, flows, seconds):
        with pytest.raises(E.EstimateError, match='run time'):
            E.estimate(_plot(), ['o1'], seconds, now=NOW)

    def test_finished_crop_is_refused(self, flows):
        with pytest.raises(E.EstimateError, match='not being grown'):
            E.estimate(_plot(active=False), ['o1'], 600, now=NOW)

    def test_plot_without_is_active_is_accepted(self, flows, monkeypatch):
        self._planned(monkeypatch, _water(_res()))
        plot = SimpleNamespace(unique_id='p')
        assert E.estimate(plot, ['o1'], 600, now=NOW)['litres'] == 1200.0

    def test_output_that_does_not_water_the_plot_is_refused(self, flows):
        with pytest.raises(E.EstimateError, match='none of these outputs'):
            E.estimate(_plot(), ['o2', 'zzz'], 600, now=NOW)

    def test_window_and_spans_start_now_for_the_given_seconds(self, flows, monkeypatch):
        seen = self._planned(monkeypatch, _water(_res()))
        out = E.estimate(_plot(), ['o1', 'o2'], 900, now=NOW)
        assert seen['spans'] == {'o1': [(NOW, NOW + 900.0)]}
        assert out['window'] == {'from': NOW, 'to': NOW + 900.0} and out['outputs'] == ['o1']
        assert out['basis'] == 'estimated' and out['plot'] == 'plot-1'

    def test_depth_is_litres_over_area(self, flows, monkeypatch):
        # 1200 L / 600 m² = 2 mm (1 L/m² = 1 mm)
        self._planned(monkeypatch, _water(_res(litres=1200.0), area=600.0))
        out = E.estimate(_plot(), ['o1'], 600, now=NOW)
        assert out['mm'] == pytest.approx(2.0) and out['area_m2'] == 600.0

    def test_unknown_area_leaves_depth_empty_without_inventing_zero(self, flows, monkeypatch):
        self._planned(monkeypatch, _water(_res(), area=None))
        out = E.estimate(_plot(), ['o1'], 600, now=NOW)
        assert out['mm'] is None and out['area_m2'] is None

    def test_planned_water_failure_propagates(self, flows, monkeypatch):
        from aot.utils import water_net_link
        monkeypatch.setattr(water_net_link, 'planned_water', lambda *a: (_ for _ in ()).throw(ValueError('solver')))
        with pytest.raises(ValueError):
            E.estimate(_plot(), ['o1'], 600, now=NOW)

    def test_default_start_is_wall_clock_time(self, flows, monkeypatch):
        seen = self._planned(monkeypatch, _water(_res()))
        monkeypatch.setattr(E.time, 'time', lambda: 5000.0)
        E.estimate(_plot(), ['o1'], 60)
        assert seen['spans']['o1'] == [(5000.0, 5060.0)]


class TestAnswer:
    def test_no_runs_reports_missing_basis_instead_of_zero(self):
        out = E._answer(_water(_res(runs=0)), ['o1'], NOW, 60, {})
        assert out['litres'] is None and out['caveats'] == ['water-no-flow-basis']

    def test_no_result_keeps_solver_caveats(self):
        out = E._answer(_water(None, caveats=['supply-unknown']), ['o1'], NOW, 60, {})
        assert out['litres'] is None and out['caveats'] == ['supply-unknown']

    def test_empty_network_rev_becomes_none_and_tanks_are_summarised(self):
        res = _res(rev='', supply=[{'tank': {'start_l': 900, 'end_l': 100, 'empty_at': None, 'inflow_l': 3}},
                                   {'tank': None}])
        out = E._answer(_water(res), ['o1'], NOW, 60, {})
        assert out['network_rev'] is None
        assert out['tank'] == [{'start_l': 900, 'end_l': 100, 'empty_at': None}]

    def test_no_tank_key_without_tanks(self):
        assert 'tank' not in E._answer(_water(_res()), ['o1'], NOW, 60, {})


class TestEstimateOutput:
    def test_nonpositive_seconds_is_an_error(self):
        with pytest.raises(E.EstimateError):
            E.estimate_output('o1', 0)

    def test_unknown_flow_is_an_error(self, monkeypatch):
        from aot.utils import water_net_link
        monkeypatch.setattr(water_net_link, 'planned_output_water', lambda *a: _water(None, flows=[]))
        with pytest.raises(E.EstimateError, match='flow is unknown'):
            E.estimate_output(SimpleNamespace(unique_id='o1', name='밸브1'), 600, now=NOW)

    def test_answers_for_output_area_scope(self, monkeypatch):
        from aot.utils import water_net_link
        seen = {}
        monkeypatch.setattr(water_net_link, 'planned_output_water',
                            lambda oid, spans, tz: seen.update(oid=oid, spans=spans) or _water(_res(), area=None))
        out = E.estimate_output(SimpleNamespace(unique_id='o1', name='밸브1'), 600, now=NOW)
        assert seen['oid'] == 'o1' and seen['spans'] == {'o1': [(NOW, NOW + 600.0)]}
        assert out['scope'] == 'output-area' and out['output'] == '밸브1' and out['litres'] == 1200.0

    def test_string_id_is_accepted_and_used_as_label(self, monkeypatch):
        from aot.utils import water_net_link
        monkeypatch.setattr(water_net_link, 'planned_output_water', lambda *a: _water(_res()))
        assert E.estimate_output('o1', 60, now=NOW)['output'] == 'o1'


class TestHourlyForOutput:
    def _flow(self, monkeypatch, lph):
        from aot.aot_flask.geo.plot_journal import mapview
        monkeypatch.setattr(mapview, 'output_flow', lambda oid: ({'lph': lph}, None))

    def test_none_when_flow_unknown(self, monkeypatch):
        self._flow(monkeypatch, None)
        assert E.hourly_for_output('o1') is None

    def test_keeps_short_form_and_drops_empty_values(self, monkeypatch):
        self._flow(monkeypatch, 600)
        seen = {}
        monkeypatch.setattr(E, 'estimate_output', lambda o, s: seen.update(s=s) or {
            'litres': 600.0, 'design_litres': 650.0, 'mm': None, 'area_m2': 300.0, 'kwh': 0.0, 'caveats': [],
            'network_rev': 'x'})
        got = E.hourly_for_output('o1')
        assert seen['s'] == 3600
        assert got == {'basis': 'estimated', 'per': '1h', 'scope': 'output-area', 'litres': 600.0,
                       'design_litres': 650.0, 'area_m2': 300.0, 'kwh': 0.0}

    def test_failure_returns_none(self, monkeypatch, caplog):
        self._flow(monkeypatch, 600)
        monkeypatch.setattr(E, 'estimate_output', lambda o, s: (_ for _ in ()).throw(E.EstimateError('x')))
        with caplog.at_level(logging.ERROR):
            assert E.hourly_for_output('o1') is None

    def test_flow_lookup_failure_returns_none(self, monkeypatch):
        from aot.aot_flask.geo.plot_journal import mapview
        monkeypatch.setattr(mapview, 'output_flow', lambda oid: (_ for _ in ()).throw(RuntimeError('db')))
        assert E.hourly_for_output('o1') is None


class TestOrError:
    def test_success_gets_status(self, flows, monkeypatch):
        monkeypatch.setattr(E, 'estimate', lambda *a: {'litres': 1.0})
        assert E.estimate_or_error(_plot(), ['o1'], 60) == {'status': 'success', 'litres': 1.0}

    def test_estimate_error_message_goes_to_user(self, monkeypatch):
        out = E.estimate_or_error(_plot(uid='p9'), ['o1'], 0)
        assert out['status'] == 'error' and 'run time' in out['message'] and out['plot'] == 'p9'

    def test_unexpected_error_says_no_fallback_was_used(self, monkeypatch):
        monkeypatch.setattr(E, 'estimate', lambda *a: (_ for _ in ()).throw(KeyError('k')))
        out = E.estimate_or_error(_plot(), ['o1'], 60)
        assert out['status'] == 'error' and 'no design-value fallback' in out['message']

    def test_output_variant_uses_name_then_id(self, monkeypatch):
        monkeypatch.setattr(E, 'estimate_output', lambda *a: (_ for _ in ()).throw(E.EstimateError('bad')))
        assert E.estimate_output_or_error(SimpleNamespace(unique_id='u', name='밸브'), 60)['output'] == '밸브'
        assert E.estimate_output_or_error(SimpleNamespace(unique_id='u', name=None), 60)['output'] == 'u'


class TestCompare:
    def test_diff_of_actual_minus_estimate(self):
        out = E.compare({'litres': 1000.0, 'mm': 2.0, 'network_rev': 'a'},
                        {'litres': 900.5, 'mm': 1.8, 'network_rev': 'a'})
        assert out['same_network'] is True
        assert out['litres'] == {'estimated': 1000.0, 'actual': 900.5, 'diff': -99.5}
        assert out['mm']['diff'] == pytest.approx(-0.2)

    def test_changed_network_is_false(self):
        assert E.compare({'network_rev': 'a'}, {'network_rev': 'b'})['same_network'] is False

    @pytest.mark.parametrize('a,b', [(None, 'x'), ('x', None), ('', 'x'), (None, None)])
    def test_missing_hash_is_unknown_not_false(self, a, b):
        assert E.compare({'network_rev': a}, {'network_rev': b})['same_network'] is None

    def test_missing_values_have_no_diff(self):
        out = E.compare({'litres': None}, {'litres': 5.0})
        assert out['litres']['diff'] is None and out['mm'] == {'estimated': None, 'actual': None, 'diff': None}


class TestSecondsOf:
    @pytest.mark.parametrize('tool,args,expect', [
        ('operate_device', {'state': 'off', 'duration_seconds': 60}, None),
        ('operate_device', {'state': 'on', 'duration_seconds': 90}, 90.0),
        ('operate_device', {'state': 'on', 'duration_minutes': 2}, 120.0),
        ('operate_device', {'state': 'on'}, None),
        ('operate_device', {'state': 'on', 'duration_seconds': 'abc'}, None),
        ('operate_device', {'state': 'on', 'duration_seconds': -5}, None),
        ('set_output_state', {'state': 'on', 'duration': 30}, 30.0),
        ('set_output_state', {'state': 'on', 'duration_seconds': 45}, 45.0),
        ('other_tool', {'state': 'on', 'duration': 30}, None),
    ])
    def test_cases(self, tool, args, expect):
        assert E._seconds_of(tool, args) == expect


class TestNoteText:
    def test_full_line_with_depth_tank_and_limited_caveats(self):
        est = {'litres': 12345.6, 'mm': 2.06, 'tank': [{'end_l': 800.4}],
               'caveats': ['a', 'b', 'c', 'd', 5]}
        assert E._note_text('A동', est) == 'A동 예상 약 12,346 L(2.1 mm), 탱크 남는 물 약 800 L [추정], 경고: a, b, c'

    def test_missing_litres_says_no_estimate(self):
        assert E._note_text('A동', {'litres': None}) == 'A동 예상 물량 없음'

    def test_minimal_line_without_depth_or_tank(self):
        assert E._note_text('A동', {'litres': 100.0, 'mm': None, 'tank': [{'end_l': None}]}) == 'A동 예상 약 100 L [추정]'


class TestApprovalNote:
    @pytest.mark.parametrize('tool,args', [
        ('delete_device', {'state': 'on', 'device_id': 'o1'}),
        ('operate_device', {'state': 'off', 'device_id': 'o1'}),
        ('operate_device', {'state': 'on'}),
    ])
    def test_unrelated_calls_get_nothing(self, tool, args):
        assert E.approval_note(tool, args) == ''
        assert E.approval_note(tool, None) == ''

    def test_plot_lookup_failure_outside_app_is_silent(self, monkeypatch):
        monkeypatch.setattr(E, 'plots_for_outputs', lambda ids: (_ for _ in ()).throw(RuntimeError('db')))
        assert E.approval_note('operate_device', {'state': 'on', 'device_id': 'o1', 'duration_seconds': 60}) == ''

    def test_plot_lookup_failure_inside_app_says_no_estimate(self, monkeypatch):
        from flask import Flask
        monkeypatch.setattr(E, 'plots_for_outputs', lambda ids: (_ for _ in ()).throw(RuntimeError('db')))
        with Flask('x').app_context():
            assert E.approval_note('operate_device', {'state': 'on', 'device_id': 'o1',
                                                      'duration_seconds': 60}) == ' — 예상 물량 없음'

    def test_without_plots_uses_output_note(self, monkeypatch):
        monkeypatch.setattr(E, 'plots_for_outputs', lambda ids: [])
        monkeypatch.setattr(E, '_output_note', lambda oid, sec: 'NOTE %s %s' % (oid, sec))
        assert E.approval_note('operate_device', {'state': 'on', 'device_id': 'o1',
                                                  'duration_minutes': 1}) == 'NOTE o1 60.0'

    def test_plot_without_duration_says_time_not_set(self, monkeypatch):
        monkeypatch.setattr(E, 'plots_for_outputs', lambda ids: [(_plot(), ['o1'])])
        assert E.approval_note('operate_device', {'state': 'on', 'device_id': 'o1'}) == \
            ' — 예상 물량 없음(켜는 시간이 정해지지 않음)'

    def test_at_most_two_plots_are_described(self, monkeypatch):
        monkeypatch.setattr(E, 'plots_for_outputs', lambda ids: [(_plot(name=n), ['o1']) for n in 'ABC'])
        monkeypatch.setattr(E, 'estimate', lambda p, ids, s: {'litres': 100.0, 'mm': None})
        out = E.approval_note('operate_device', {'state': 'on', 'device_id': 'o1', 'duration_seconds': 60})
        assert out == ' — A 예상 약 100 L [추정]; B 예상 약 100 L [추정]'

    def test_plot_estimate_failure_is_written_as_no_estimate(self, monkeypatch):
        monkeypatch.setattr(E, 'plots_for_outputs', lambda ids: [(_plot(name='A동'), ['o1'])])
        monkeypatch.setattr(E, 'estimate', lambda *a: (_ for _ in ()).throw(E.EstimateError('x')))
        assert E.approval_note('set_output_state', {'state': 'on', 'device_id': 'o1', 'duration': 60}) == \
            ' — A동 예상 물량 없음'


class TestOutputNote:
    @pytest.fixture
    def env(self, monkeypatch):
        from aot.aot_flask.geo.plot_journal import mapview
        from aot.databases import models
        state = SimpleNamespace(lph=600, row=SimpleNamespace(name='밸브1'))
        monkeypatch.setattr(mapview, 'output_flow', lambda oid: ({'lph': state.lph}, None))

        class Q:
            def filter_by(self, **kw): return self
            def first(self): return state.row
        monkeypatch.setattr(models, 'Output', SimpleNamespace(query=Q()))
        return state

    def test_valve_without_flow_gets_no_note(self, env):
        env.lph = None
        assert E._output_note('o1', 60) == ''

    def test_flow_lookup_failure_gets_no_note(self, monkeypatch):
        from aot.aot_flask.geo.plot_journal import mapview
        monkeypatch.setattr(mapview, 'output_flow', lambda oid: (_ for _ in ()).throw(RuntimeError('x')))
        assert E._output_note('o1', 60) == ''

    def test_no_duration_says_time_not_set(self, env):
        assert E._output_note('o1', None) == ' — 예상 물량 없음(켜는 시간이 정해지지 않음)'

    def test_estimate_failure_names_the_valve_area(self, env, monkeypatch):
        monkeypatch.setattr(E, 'estimate_output', lambda *a: (_ for _ in ()).throw(E.EstimateError('x')))
        assert E._output_note('o1', 60) == ' — 밸브1 담당 구역 예상 물량 없음'

    def test_success_text_and_default_label(self, env, monkeypatch):
        env.row = None
        monkeypatch.setattr(E, 'estimate_output', lambda o, s: {'litres': 600.0, 'mm': 1.0})
        assert E._output_note('o1', 3600) == ' — 밸브 담당 구역 예상 약 600 L(1.0 mm) [추정]'
