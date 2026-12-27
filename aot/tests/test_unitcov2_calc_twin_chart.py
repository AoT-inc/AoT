# coding=utf-8
"""twin_chart 읽기 경계(read_*)와 plot_chart·2단계 묶음 — Influx·DB 는 가짜, 조립은 실제 코드.

assemble·build_lanes 자체는 기존 test_twin_chart*.py 가 다룬다. 여기서는 그 앞뒤(읽기 실패 처리,
입력 한계 조정, 시나리오 소유 확인, 2단계 실패 격리)를 본다.
"""
import datetime
from types import SimpleNamespace

import pytest

from aot.space import forecast_series
from aot.twin import output as O
from aot.utils import twin_chart as C
from aot.utils import twin_config, twin_store

P = 'plot-a'
DAY = 86400.0
M = O.FIELD_META
NOW = datetime.datetime(2026, 10, 25, 3, 0, tzinfo=datetime.timezone.utc).timestamp()     # KST 12:00
T0 = datetime.datetime(2026, 10, 25, tzinfo=datetime.timezone.utc).timestamp() - 9 * 3600.0


def _meta_rows(status=0, valid_h=36):
    return {(P, M['status']): [(T0, float(status))], (P, M['valid_until']): [(T0, T0 + valid_h * 3600.0)],
            (P, M['obs_n']): [(T0, 1.0)]}


def _curve_rows(days=10):
    rows = {}
    for name, ch in C.CHART_CHANNELS.items():
        rows[(P, ch)] = [(T0 + k * DAY, 10.0 + k) for k in range(days)]
    return rows


# ------------------------------------------------------------ 작은 도우미
def test_day_text_and_local_day_helpers_round_trip_across_dst():
    assert C.day_text(0) == '1970-01-01'
    n = C._local_day_n(datetime.datetime(2026, 3, 8, 7, 30, tzinfo=datetime.timezone.utc).timestamp(),
                       'America/New_York')                    # 3/8 03:30 EDT (전환 직후)
    assert C.day_text(n) == '2026-03-08'
    mid = C._local_midnight(n, 'America/New_York')
    nxt = C._local_midnight(n + 1, 'America/New_York')
    assert nxt - mid == 23 * 3600.0                             # 서머타임 시작일은 23 시간


def test_local_midnight_day_length_is_25_hours_when_dst_ends():
    n = (datetime.date(2026, 11, 1) - datetime.date(1970, 1, 1)).days
    assert C._local_midnight(n + 1, 'America/New_York') - C._local_midnight(n, 'America/New_York') == 25 * 3600.0


def test_finite_rejects_nan_inf_and_garbage():
    assert C._finite('3.5') == 3.5
    assert C._finite(None) is None and C._finite('x') is None
    assert C._finite(float('nan')) is None and C._finite(float('inf')) is None


def test_hourly_means_average_per_hour_bin_and_respect_window_bounds():
    base = 3600.0 * 1000
    pts = [(base + 10, 1.0), (base + 3500, 3.0), (base + 3600, 10.0), (base + 7300, None),
           (base + 7400, float('nan')), (base + 9999999, 5.0), (base - 3600, 7.0)]
    got = C.hourly_means(pts, base, base + 7500)
    assert got == [[base + 1800.0, 2.0], [base + 3600 + 1800.0, 10.0]]


def test_curves_by_date_drops_values_before_the_published_t0_unless_keeping_the_past():
    rows = {(P, C.CHART_CHANNELS['tmin_p50']): [(T0 - DAY, 1.0), (T0, 2.0), (T0 + DAY, 3.0),
                                                (T0 + 2 * DAY, float('nan'))]}
    cur = C.curves_by_date(rows, P, T0, T0 - 10 * DAY, T0 + 10 * DAY, 'Asia/Seoul')
    assert list(cur['tmin_p50'].values()) == [2.0, 3.0]
    past = C.curves_by_date(rows, P, T0, T0 - 10 * DAY, T0 + 10 * DAY, 'Asia/Seoul', keep_past=True)
    assert list(past['tmin_p50'].values()) == [1.0, 2.0, 3.0]


def test_series_src_is_none_without_config_and_carries_name_otherwise(monkeypatch):
    assert C._series_src(None, {}) is None
    monkeypatch.setattr(twin_config, '_series_label', lambda cfg, names: 'label')
    assert C._series_src({'unique_id': 'u', 'channel': 3}, {}) == {'unique_id': 'u', 'channel': 3, 'name': 'label'}


# ------------------------------------------------------------ 읽기 경계
@pytest.fixture
def influx(monkeypatch):
    import aot.utils.influx as inf
    st = SimpleNamespace(meta=_meta_rows(), curves=_curve_rows(), calls=[])

    def read_twin_many(measurement, ids, channels, lo, hi, tag_filters=None):
        st.calls.append((measurement, list(ids), list(channels), lo, hi, tag_filters))
        return st.meta if measurement == O.M_FLD_META else st.curves
    monkeypatch.setattr(inf, 'read_twin_many', read_twin_many)
    monkeypatch.setattr(inf, 'read_layer_points', lambda *a, **k: [])
    monkeypatch.setattr(inf, 'read_influxdb_list', lambda *a, **k: [])
    return st


def test_read_curves_reads_curves_only_for_a_usable_publication(influx):
    meta, curves = C.read_curves(P, NOW, NOW + 9 * DAY)
    assert meta is influx.meta and curves is influx.curves
    assert [c[0] for c in influx.calls] == [O.M_FLD_META, O.M_FLD]
    assert influx.calls[1][2] == sorted(set(C.CHART_CHANNELS.values()))
    assert influx.calls[1][3] == NOW - 2 * DAY


def test_read_curves_skips_the_curve_round_trip_when_publication_is_expired(influx):
    influx.meta = _meta_rows(valid_h=1)
    meta, curves = C.read_curves(P, NOW + 3 * 3600, NOW + 9 * DAY)
    assert curves == {} and len(influx.calls) == 1


def test_read_curves_skips_curves_when_there_is_no_publication(influx):
    influx.meta = {}
    _meta, curves = C.read_curves(P, NOW, NOW + DAY)
    assert curves == {} and len(influx.calls) == 1


def test_read_variant_forwards_tag_filters(influx):
    C.read_variant(P, O.M_FLD_SCN, 1.0, 2.0, {'scenario': 's1'})
    assert influx.calls[-1][0] == O.M_FLD_SCN and influx.calls[-1][5] == {'scenario': 's1'}


def test_read_observed_returns_float_points_and_drops_missing_values(monkeypatch):
    import aot.utils.influx as inf
    seen = []

    def rl(uid, unit, ch, duration_sec=None):
        seen.append((uid, unit, ch, duration_sec))
        return [(1, 2), (2, None), ('3', '4.5')]
    monkeypatch.setattr(inf, 'read_influxdb_list', rl)
    cfg = {'theta': {'unique_id': 'u1', 'unit': '%', 'channel': '2'}, 'rain': None}
    out = C.read_observed(cfg, NOW, 90000.7)
    assert out == {'theta': [(1.0, 2.0), (3.0, 4.5)]}
    assert seen == [('u1', '%', 2, 90000)]


def test_read_observed_one_failing_input_does_not_hide_the_others(monkeypatch):
    import aot.utils.influx as inf

    def rl(uid, unit, ch, duration_sec=None):
        if uid == 'bad':
            raise RuntimeError('influx')
        return [(1, 5)] if uid != 'none' else None
    monkeypatch.setattr(inf, 'read_influxdb_list', rl)
    cfg = {key: {'unique_id': uid, 'unit': 'mm', 'channel': 0}
           for key, uid in (('theta', 'ok'), ('rain', 'bad'), ('t_air', 'none'))}
    out = C.read_observed(cfg, NOW, 3600)
    assert out == {'theta': [(1.0, 5.0)], 'rain': [], 't_air': []}


def test_read_forecast_days_returns_none_when_reader_raises(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError('x')
    monkeypatch.setattr(forecast_series, 'read', boom)
    assert C.read_forecast_days('s', 0.0, 1.0) is None


def test_read_forecast_days_passes_site_window_and_variable(monkeypatch):
    seen = {}
    monkeypatch.setattr(forecast_series, 'read', lambda *a: seen.setdefault('a', a) and {'available': True})
    assert C.read_forecast_days('s', 1.0, 2.0) == {'available': True}
    assert seen['a'] == ('s', 1.0, 2.0, ['temp_c'])


def test_field_roster_returns_field_group_rows_empty_without_one_and_none_on_error(monkeypatch):
    import aot.utils.twin_effects_link as link
    site = SimpleNamespace(site_id='s')
    monkeypatch.setattr(link, 'site_effects', lambda site, cfg: {'groups': [
        {'kind': 'facility', 'rows': [{'id': 'f'}]}, {'kind': 'field', 'rows': [{'id': 'v1'}]}]})
    assert C.field_roster(site, {}) == [{'id': 'v1'}]
    monkeypatch.setattr(link, 'site_effects', lambda site, cfg: {'groups': [{'kind': 'facility', 'rows': []}]})
    assert C.field_roster(site, {}) == []
    monkeypatch.setattr(link, 'site_effects', lambda site, cfg: {})
    assert C.field_roster(site, {}) == []

    def boom(site, cfg):
        raise RuntimeError('db')
    monkeypatch.setattr(link, 'site_effects', boom)
    assert C.field_roster(site, {}) is None


def test_read_acts_filters_by_scenario_tag(monkeypatch):
    import aot.utils.influx as inf
    seen = []
    monkeypatch.setattr(inf, 'read_layer_points', lambda *a: seen.append(a) or ['row'])
    assert C.read_acts(P, 'baseline', 1.0, 2.0) == ['row']
    assert seen == [(O.M_ACT, P, {'scenario': 'baseline'}, 1.0, 2.0)]


# ------------------------------------------------------------ 보정 기준선 / 계보 보강
def test_baseline_refs_for_sensor_basis_uses_observation_equation():
    meta = {'theta_fc': 30.0, 'theta_wp': 10.0, 'theta_thr': 20.0, 'obs_a': 2.0, 'obs_b': 1.0}
    assert C.baseline_refs(meta, 'sensor') == {'fc': 61.0, 'wp': 21.0, 'thr': 41.0}
    assert C.baseline_refs(meta, 'root') == {'fc': 30.0, 'wp': 10.0, 'thr': 20.0}
    assert C.baseline_refs(dict(meta, obs_a=0.0), 'sensor') is None          # 기울기 0 이하는 못 쓴다
    assert C.baseline_refs(dict(meta, theta_wp=25.0), 'root') is None        # wp < thr < fc 가 깨짐
    assert C.baseline_refs(meta, 'bogus') is None and C.baseline_refs(None, 'root') is None


def test_lineage_marks_uncalibrated_zero_revision_and_unknown_missing_revision():
    assert C.lineage_of({'fc_cal_rev': 0})['calibrated'] is False
    assert C.lineage_of({'fc_cal_rev': 3})['calibrated'] is True and C.lineage_of({'fc_cal_rev': 3})['cal_rev'] == 3
    assert C.lineage_of({})['calibrated'] is None and C.lineage_of(None)['t0'] is None


def test_curve_block_has_sensor_or_root_theta_and_optional_scenario_id():
    cur = {'theta_sensor_p10': {'d': 1}, 'theta_root_p50': {'d': 2}, 'tmin_p90': {'d': 3}, 'p_frost': {'d': 0.1}}
    s = C._curve_block(cur, 'sensor', 's1')
    assert s['theta']['p10'] == {'d': 1} and s['theta']['p50'] == {} and s['id'] == 's1'
    assert s['tmin']['p90'] == {'d': 3} and s['events'] == {'frost': {'d': 0.1}}
    r = C._curve_block(cur, 'root', None)
    assert r['theta']['p50'] == {'d': 2} and 'id' not in r


def test_row_status_treats_unapplied_modeled_output_as_unmodeled():
    assert C._row_status({'status': 'modeled', 'applied': False}) == 'unmodeled'
    assert C._row_status({'status': 'partial', 'applied': False}) == 'unmodeled'
    assert C._row_status({'status': 'modeled', 'applied': True}) == 'modeled'
    assert C._row_status({'status': 'weird'}) == 'unknown'
    assert C._row_status({'status': 'unmodeled', 'applied': False}) == 'unmodeled'


# ------------------------------------------------------------ plot_chart
@pytest.fixture
def world(monkeypatch, influx):
    site = SimpleNamespace(site_id='site-1', name='김제 대지')
    state = {'site': site, 'scn_row': None, 'scenarios': [], 'forecast': {'available': False, 'reason': 'none'},
             'plot_enabled': None}
    monkeypatch.setattr(twin_config, 'site_of_plot', lambda pid, sites=None: state['site'])

    def read(scope, tid):
        if scope == 'site':
            return True, {'inputs': {'theta': {'unique_id': 'dev1', 'unit': '%', 'channel': 2}}, 'options': {}}
        return state['plot_enabled'], {'inputs': {}, 'options': {'rain': {'agg': 'daily_sum'}}}
    monkeypatch.setattr(twin_config, 'read', read)
    monkeypatch.setattr(twin_config, '_device_names', lambda ids: {i: ('센서', 'x') for i in ids})
    monkeypatch.setattr(forecast_series, '_site_tz_name', lambda sid: 'Asia/Seoul')
    monkeypatch.setattr(forecast_series, 'read', lambda *a: state['forecast'])
    monkeypatch.setattr(twin_store, 'get_scenario', lambda sid: state['scn_row'])
    monkeypatch.setattr(twin_store, 'list_scenarios', lambda scope, pid: state['scenarios'])
    monkeypatch.setattr(twin_store, 'base_t0_map', lambda rows: {})
    import aot.utils.twin_effects_link as link
    monkeypatch.setattr(link, 'site_effects', lambda site, cfg: {'groups': []})
    state['influx'] = influx
    return state


def test_plot_chart_none_when_plot_is_not_in_a_twin_site(world):
    world['site'] = None
    assert C.plot_chart(P, NOW) is None


def test_plot_chart_assembles_usable_publication_with_site_and_stage2_blocks(world):
    out = C.plot_chart(P, NOW)
    assert out['plot_id'] == P and out['tz'] == 'Asia/Seoul' and out['tz_offset_s'] == 9 * 3600.0
    assert out['state']['usable'] is True
    assert out['site'] == {'id': 'site-1', 'name': '김제 대지', 'enabled': True}
    assert out['included'] is True                             # 구획 설정이 없으면 포함
    assert out['today'] == '2026-10-25'
    assert len(out['days']) == 14 + 7 + 1
    assert out['scenarios'] == {'items': [], 'limit': twin_store.SCENARIO_LIMIT}
    assert out['lanes'] == [] and 'lanes_error' not in out
    assert out['sources']['theta']['name'] == '센서 · CH2'
    assert out['theta']['p50']                                  # 곡선이 실렸다


def test_plot_chart_plot_explicitly_excluded_is_reported_but_still_assembled(world):
    world['plot_enabled'] = False
    assert C.plot_chart(P, NOW)['included'] is False


def test_plot_chart_clamps_back_and_ahead_days(world):
    out = C.plot_chart(P, NOW, back_d=9999, ahead_d=9999)
    assert len(out['days']) == C.MAX_BACK_D + C.MAX_AHEAD_D + 1
    out = C.plot_chart(P, NOW, back_d=-5, ahead_d=0)
    assert len(out['days']) == 0 + 1 + 1                        # back 0, ahead 최소 1


def test_plot_chart_expired_publication_has_reason_and_no_curves(world):
    world['influx'].meta = _meta_rows(valid_h=1)
    out = C.plot_chart(P, NOW + 6 * 3600)
    assert out['state'] == {'usable': False, 'reason': 'expired', 'sensorless': False}
    assert out['theta']['p50'] == {}


@pytest.mark.parametrize('scenario', ['', 'baseline', None])
def test_plot_chart_baseline_aliases_do_not_look_up_a_scenario(world, scenario, monkeypatch):
    def fail(sid):
        raise AssertionError('should not be looked up')
    monkeypatch.setattr(twin_store, 'get_scenario', fail)
    out = C.plot_chart(P, NOW, scenario=scenario)
    assert 'scenario' not in out


def test_plot_chart_unknown_scenario_is_a_404_store_error(world):
    with pytest.raises(twin_store.StoreError) as ei:
        C.plot_chart(P, NOW, scenario='nope')
    assert ei.value.status == 404


def test_plot_chart_scenario_of_another_plot_is_a_404(world):
    world['scn_row'] = SimpleNamespace(target_id='other-plot')
    with pytest.raises(twin_store.StoreError) as ei:
        C.plot_chart(P, NOW, scenario='s1')
    assert ei.value.status == 404


def test_plot_chart_scenario_adds_its_curves_and_reads_its_plan(world, monkeypatch):
    world['scn_row'] = SimpleNamespace(target_id=P)
    import aot.utils.influx as inf
    acts = []
    monkeypatch.setattr(inf, 'read_layer_points', lambda m, tid, tags, lo, hi: acts.append(tags) or [])
    out = C.plot_chart(P, NOW, scenario='s1')
    assert out['scenario']['id'] == 's1'
    assert [t['scenario'] for t in acts] == ['baseline', 's1']
    scn_call = [c for c in world['influx'].calls if c[0] == O.M_FLD_SCN]
    assert scn_call and scn_call[0][5] == {'scenario': 's1'}


def test_plot_chart_post_history_is_read_only_when_asked(world):
    C.plot_chart(P, NOW)
    assert not [c for c in world['influx'].calls if c[0] == O.M_FLD_POST]
    out = C.plot_chart(P, NOW, post=True)
    assert [c for c in world['influx'].calls if c[0] == O.M_FLD_POST]
    assert 'post' in out


def test_plot_chart_scenario_list_failure_is_isolated(world, monkeypatch):
    def boom(scope, pid):
        raise RuntimeError('db')
    monkeypatch.setattr(twin_store, 'list_scenarios', boom)
    out = C.plot_chart(P, NOW)
    assert out['scenarios'] == {'items': [], 'limit': None, 'error': True}
    assert out['state']['usable'] is True and 'lanes' in out


def test_plot_chart_lane_failure_is_flagged_without_losing_the_chart(world, monkeypatch):
    import aot.utils.influx as inf

    def boom(*a):
        raise RuntimeError('influx')
    monkeypatch.setattr(inf, 'read_layer_points', boom)
    out = C.plot_chart(P, NOW)
    assert out['lanes'] == [] and out['lanes_error'] is True
    assert out['theta']['p50']


def test_plot_chart_lanes_only_list_valves_serving_this_plot(world, monkeypatch):
    import aot.utils.twin_effects_link as link
    rows = [{'id': 'v-mine', 'name': 'A', 'channel': 'irrigation_mm', 'status': 'modeled', 'plots': [P]},
            {'id': 'v-other', 'name': 'B', 'channel': 'irrigation_mm', 'status': 'modeled', 'plots': ['x']},
            {'id': 'v-all', 'name': 'C', 'channel': 'irrigation_mm', 'status': 'modeled', 'plots': []}]
    monkeypatch.setattr(link, 'site_effects', lambda site, cfg: {'groups': [{'kind': 'field', 'rows': rows}]})
    out = C.plot_chart(P, NOW)
    ids = [d['id'] for d in out['lanes'][0]['devices']]
    assert ids == ['v-mine', 'v-all']


def test_plot_chart_unmodeled_device_count_from_header_adds_a_lane_when_roster_unreadable(world, monkeypatch):
    import aot.utils.twin_effects_link as link

    def boom(site, cfg):
        raise RuntimeError('x')
    monkeypatch.setattr(link, 'site_effects', boom)
    world['influx'].meta = {**_meta_rows(), (P, M['effects_unmodeled']): [(T0, 2.0)]}
    out = C.plot_chart(P, NOW)
    assert out['lanes'] and out['lanes'][-1]['status'] == 'unmodeled' and out['lanes'][-1]['device_count'] == 2
