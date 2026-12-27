# coding=utf-8
"""예보 보정(fc_cal: l2·methods)과 L0 저장소(fc_store)의 읽기 쪽 보강 시험.

DB·Influx 는 경계로 보고 가짜로 바꾼다. 시각은 timekit 으로만 만든다.
"""
import math
from datetime import datetime, timezone

import pytest
import pytz

from aot.utils import fc_store as F
from aot.utils.fc_cal import common as C
from aot.utils.fc_cal import l2, methods as M
from aot.utils.fc_cal.apply import Calibrator
from aot.utils.fc_cal.common import Ctx, Pair, Params
from aot.utils.timekit import wall_to_utc

HOUR = 3600
DAY = 86400
T0 = int(datetime(2026, 10, 13, 5, 0, tzinfo=timezone.utc).timestamp())


# =============================================================== methods.py
def test_pav_pools_adjacent_violators_into_a_monotone_curve():
    pts = [(0.1, 0, 1.0), (0.2, 1, 1.0), (0.3, 0, 1.0), (0.4, 1, 1.0)]
    # 0.2 와 0.3 은 순서가 어긋나(1 -> 0) 합쳐져 확률 0.5, 상한은 0.3
    assert M._pav(pts) == [[0.1, 0.0], [0.3, 0.5], [0.4, 1.0]]


def test_pav_output_is_non_decreasing_for_any_input_order():
    rng = [(0.05 * i, (i * 7) % 3 == 0, 1.0 + (i % 3)) for i in range(20)]
    curve = M._pav([(s, float(y), w) for s, y, w in rng])
    probs = [p for _s, p in curve]
    assert probs == sorted(probs)
    assert all(0.0 <= p <= 1.0 for p in probs)


def test_pav_merges_equal_scores_with_weights_before_pooling():
    assert M._pav([(0.5, 1, 2.0), (0.5, 0, 6.0)]) == [[0.5, 0.25]]


def test_iso_at_returns_first_bucket_at_or_above_score_and_last_beyond_range():
    iso = [[0.2, 0.1], [0.6, 0.5], [1.0, 0.9]]
    assert M._iso_at(iso, 0.0) == 0.1
    assert M._iso_at(iso, 0.2) == 0.1          # 상한 포함
    assert M._iso_at(iso, 0.2001) == 0.5
    assert M._iso_at(iso, 5.0) == 0.9


def test_rain_score_rises_with_forecast_amount_and_is_floored_by_probability():
    thr = 1.0
    assert M._rain_score(0.0, None, thr) == 0.0
    assert M._rain_score(-5.0, None, thr) == 0.0
    assert M._rain_score(2.0, None, thr) == pytest.approx(0.5)
    assert M._rain_score(100.0, None, thr) == 1.0
    assert M._rain_score(0.0, 0.7, thr) == pytest.approx(0.7)       # 확률이 더 크면 확률
    assert M._rain_score(4.0, 0.2, thr) == 1.0                      # 양이 더 크면 양
    assert M._rain_score(0.0, 5.0, thr) == 1.0                      # 확률은 1 로 자른다
    assert M._rain_score(0.0, -1.0, thr) == 0.0


def test_weighted_quantile_picks_value_where_cumulative_weight_reaches_q():
    assert M._wquantile([3, 1, 2], [1, 1, 1], 0.5) == 2
    assert M._wquantile([1, 2], [1, 9], 0.5) == 2
    assert M._wquantile([1, 2], [9, 1], 0.5) == 1
    assert M._wquantile([5], [1], 1.0) == 5


# ----- Rain
def _rain_pairs(n_dry=40, n_wet=0, wet_fc=2.0, wet_ob=3.0, miss=0, t=1000.0):
    prs = [Pair(t, 3, 0.0, 0.0, 0.1) for _ in range(n_dry)]
    prs += [Pair(t, 3, wet_fc, wet_ob, 0.9) for _ in range(n_wet)]
    prs += [Pair(t, 3, 0.0, 1.0, 0.1) for _ in range(miss)]          # 예보 없이 비가 온 쌍
    return prs


def test_rain_fit_refuses_when_too_few_pairs_or_events():
    r = M.Rain('h')
    p = Params()
    assert r.fit(_rain_pairs(n_dry=10, n_wet=5), 1000.0, p, None) is None   # 표본 < 30
    assert r.fit(_rain_pairs(n_dry=40, n_wet=2), 1000.0, p, None) is None   # 비 사건 < 3


def test_rain_fit_without_wet_pairs_uses_unit_ratio_and_forecast_is_unchanged():
    # 예보는 0 인데 관측은 비: 발생 사건은 있으나 예보 비 쌍은 없다
    m = M.Rain('h').fit(_rain_pairs(n_dry=40, miss=5), 1000.0, Params(), None)
    assert m['amt'] == {'ratio': 1.0}
    assert m['n_wet'] == 0 and m['events'] == 5 and m['n'] == 45


def test_rain_fit_few_wet_pairs_gives_shrunk_ratio_bounded_to_half_and_double():
    p = Params()
    m = M.Rain('h').fit(_rain_pairs(n_dry=40, n_wet=5, wet_fc=1.0, wet_ob=10.0), 1000.0, p, None)
    assert 'ratio' in m['amt']
    # 관측이 10 배여도 수축 + 상한으로 2 배를 넘지 않는다
    assert 1.0 < m['amt']['ratio'] <= 2.0
    m2 = M.Rain('h').fit(_rain_pairs(n_dry=40, n_wet=5, wet_fc=10.0, wet_ob=0.2), 1000.0, p, None)
    assert 0.5 <= m2['amt']['ratio'] < 1.0


def test_rain_fit_many_wet_pairs_builds_quantile_map_with_increasing_forecast_axis():
    prs = [Pair(1000.0, 3, 0.5 + 0.1 * i, 0.6 + 0.2 * i, 0.8) for i in range(40)]
    prs += _rain_pairs(n_dry=20)
    m = M.Rain('h').fit(prs, 1000.0, Params(), None)
    q = m['amt']['q']
    assert [x for x, _y in q] == sorted(set(x for x, _y in q))
    assert 0 < m['amt']['sh'] < 1
    # 관측이 예보보다 크게 학습되었으므로 큰 예보는 올라간다
    assert M.Rain('h').apply(m, Pair(0, 0, 3.0, None, 0.9), None) > 3.0


def test_rain_fit_collapses_duplicate_forecast_quantiles():
    prs = [Pair(1000.0, 3, 2.0, 2.0 + (i % 3), 0.8) for i in range(40)] + _rain_pairs(n_dry=20)
    q = M.Rain('h').fit(prs, 1000.0, Params(), None)['amt']['q']
    assert len(q) == 1


def test_rain_apply_keeps_sub_threshold_forecast_and_zeroes_unlikely_rain():
    model = {'thr': 1.0, 'p_cut': 0.15, 'iso': [[0.3, 0.05], [1.0, 0.9]], 'amt': {'ratio': 1.0}}
    r = M.Rain('h')
    assert r.apply(model, Pair(0, 0, 0.4, None, None), None) == 0.4      # 문턱 아래: 건드리지 않는다
    assert r.apply(model, Pair(0, 0, 1.0, None, None), None) == 0.0      # score .25 -> p .05 < cut
    assert r.apply(model, Pair(0, 0, 3.0, None, None), None) == 3.0      # score .75 -> p .9


def test_rain_amount_interpolates_between_quantile_points_and_extrapolates_at_the_ends():
    amt = {'q': [[1.0, 2.0], [3.0, 3.0], [6.0, 8.0]], 'sh': 1.0}
    f = M.Rain._amount
    assert f(amt, 1.0) == pytest.approx(2.0)
    assert f(amt, 2.0) == pytest.approx(2.5)               # [1,3] 사이 선형
    assert f(amt, 4.5) == pytest.approx(5.5)               # [3,6] 사이 선형
    assert f(amt, 0.5) == pytest.approx(1.0)               # 0.5 * (2/1)
    assert f(amt, 12.0) == pytest.approx(16.0)             # 12 * (8/6)


def test_rain_amount_shrinks_toward_raw_forecast_by_sh():
    amt = {'q': [[1.0, 3.0]], 'sh': 0.5}
    assert M.Rain._amount(amt, 1.0) == pytest.approx(2.0)  # 1 + .5*(3-1)
    assert M.Rain._amount({'ratio': 1.5}, 2.0) == pytest.approx(3.0)


def test_rain_amount_with_zero_quantile_forecast_returns_forecast_unchanged():
    assert M.Rain._amount({'q': [[0.0, 1.0]], 'sh': 1.0}, 0.0) == 0.0
    assert M.Rain._amount({'q': [[0.0, 1.0]], 'sh': 1.0}, 2.0) == 2.0


def test_rain_probability_uses_probability_when_given():
    model = {'thr': 1.0, 'iso': [[0.5, 0.1], [1.0, 0.8]]}
    r = M.Rain('h')
    assert r.prob(model, Pair(0, 0, 0.0, None, 0.9)) == 0.8
    assert r.prob(model, Pair(0, 0, 0.0, None, None)) == 0.1


def test_rain_material_change_detects_probability_and_amount_shifts():
    r = M.Rain('h')
    base = {'thr': 1.0, 'iso': [[0.5, 0.2], [1.0, 0.8]], 'amt': {'ratio': 1.0}}
    assert r.material_change(base, dict(base)) is False
    assert r.material_change(None, base) is True
    assert r.material_change(None, None) is False
    assert r.material_change({}, {}) is False
    moved = dict(base, iso=[[0.5, 0.45], [1.0, 0.8]])
    assert r.material_change(base, moved) is True
    amt_shift = dict(base, amt={'ratio': 1.3})
    assert r.material_change(base, amt_shift) is True
    tiny = dict(base, amt={'ratio': 1.05})
    assert r.material_change(base, tiny) is False


# ----- Rescale (격자 토양 -> 한 지점 척도)
def _pairs_linear(a, b, n=20, t=1000.0):
    return [Pair(t, 0, 0.1 + 0.02 * i, a * (0.1 + 0.02 * i) + b, None) for i in range(n)]


def test_rescale_fit_matches_probe_mean_and_scales_by_std_ratio():
    p = Params()
    m = M.Rescale('s', 'ST').fit(_pairs_linear(2.0, 1.0), 1000.0, p, None)
    assert m['k'] == pytest.approx(2.0, abs=1e-3)
    # 평균 예보를 넣으면 관측 평균이 나온다 (평균 보존)
    assert M.Rescale('s', 'ST').apply(m, Pair(0, 0, m['mf'], None, None), None) == pytest.approx(m['mo'], abs=1e-3)


def test_rescale_fit_clamps_extreme_variance_ratio_and_ignores_constant_source():
    p = Params()
    big = M.Rescale('s', 'ST').fit(_pairs_linear(50.0, 0.0), 1000.0, p, None)
    assert big['k'] == 5.0
    small = M.Rescale('s', 'ST').fit(_pairs_linear(0.001, 0.0), 1000.0, p, None)
    assert small['k'] == 0.2
    const = [Pair(1000.0, 0, 0.3, 0.2 + 0.01 * i, None) for i in range(20)]
    assert M.Rescale('s', 'ST').fit(const, 1000.0, p, None)['k'] == 1.0


def test_rescale_fit_needs_minimum_sample_count():
    assert M.Rescale('s', 'SM').fit(_pairs_linear(1, 0, n=3), 1000.0, Params(), None) is None


def test_rescale_apply_is_clamped_to_physical_range():
    model = {'mf': 0.2, 'mo': 0.4, 'k': 5.0}
    sm = M.Rescale('s', 'SM')
    assert sm.apply(model, Pair(0, 0, 1.0, None, None), None) == 1.0       # 체적함수율 <= 1
    assert sm.apply(model, Pair(0, 0, -5.0, None, None), None) == 0.0
    st = M.Rescale('s', 'ST')
    assert st.apply({'mf': 0, 'mo': 0, 'k': 5.0}, Pair(0, 0, 100.0, None, None), None) == 70.0
    assert st.apply({'mf': 0, 'mo': 0, 'k': 5.0}, Pair(0, 0, -100.0, None, None), None) == -40.0


def test_rescale_material_change_uses_per_variable_tolerance():
    sm, st = M.Rescale('s', 'SM'), M.Rescale('s', 'ST')
    a = {'mf': 0.3, 'mo': 0.3, 'k': 1.0}
    assert sm.material_change(a, dict(a)) is False
    assert sm.material_change(a, dict(a, mo=0.32)) is True        # 0.02 > 0.01
    assert st.material_change(a, dict(a, mo=0.32)) is False       # 0.02 < 0.2
    assert sm.material_change(None, a) is True and sm.material_change(None, None) is False


@pytest.mark.parametrize('kind,var,cls', [
    ('h', 'T', M.Additive), ('h', 'RH', M.DewPoint), ('h', 'WS', M.LogRatio),
    ('h', 'SOL', M.ClearSkyRatio), ('h', 'RAIN', M.Rain), ('d', 'RAIN', M.Rain),
    ('d', 'TMAX', M.Additive), ('d', 'TMIN', M.Additive),
    ('n', 'T', M.Additive), ('n', 'RH', M.DewPoint), ('n', 'WS', M.LogRatio),
    ('p', 'T', M.Additive), ('p', 'RH', M.AdditiveRH), ('p', 'WS', M.LogRatio),
    ('p', 'SOL', M.DailyRatio), ('s', 'SM', M.Rescale), ('s', 'ST', M.Rescale),
])
def test_method_for_picks_the_documented_method(kind, var, cls):
    assert type(M.method_for(kind, var)) is cls


@pytest.mark.parametrize('kind,var', [('d', 'WS'), ('n', 'SOL'), ('h', 'TMAX'), ('x', 'T')])
def test_method_for_rejects_variables_that_are_not_corrected(kind, var):
    with pytest.raises(KeyError):
        M.method_for(kind, var)


def test_strata_method_material_change_compares_coefficients_and_strata():
    a = M.Additive('h', 'T')
    m1 = {'strata': {'': {'b': 1.0}}}
    assert a.material_change(m1, {'strata': {'': {'b': 1.1}}}) is False      # 0.1 < 0.15
    assert a.material_change(m1, {'strata': {'': {'b': 1.2}}}) is True
    assert a.material_change(m1, {'strata': {'': {'b': 1.0}, '3': {'b': 0}}}) is True
    assert a.material_change(None, m1) is True


def test_daily_ratio_and_clear_sky_ratio_shrink_toward_unit_and_stay_in_bounds():
    p = Params()
    dr = M.DailyRatio('p', 'SOL')
    acc = M._Acc()
    acc.n, acc.sw, acc.sw2, acc.s1, acc.s2 = 100, 100.0, 100.0, 1000.0, 100.0   # 관측이 10 배
    assert dr.finalize(acc, p)['g'] == pytest.approx(math.log(1.5), abs=1e-3)
    acc.s1 = 0.0
    assert dr.finalize(acc, p) == {'g': 0.0}
    assert dr.apply_coef({'g': math.log(2.0)}, Pair(0, 0, 100.0, None, None), None) == pytest.approx(200.0)


def test_clear_sky_ratio_apply_never_exceeds_five_percent_over_clear_sky():
    ctx = Ctx('Asia/Seoul', 35.8, 127.1)
    noon_kst = int(wall_to_utc(datetime(2026, 6, 21, 13, 0), pytz.timezone('Asia/Seoul')).timestamp())
    m = M.ClearSkyRatio('h', 'SOL')
    cs = C.clear_sky_ghi(35.8, 127.1, noon_kst - 1800.0)
    assert cs > 500
    out = m.apply_coef({'g': math.log(1.5)}, Pair(noon_kst, 3, cs * 0.95, None, None), ctx)
    assert out <= cs * 1.05 + 1e-9
    assert m.apply_coef({'g': 0.3}, Pair(noon_kst, 3, 0.0, None, None), ctx) == 0.0
    night = int(wall_to_utc(datetime(2026, 6, 21, 2, 0), pytz.timezone('Asia/Seoul')).timestamp())
    assert m.contrib(Pair(night, 3, 10.0, 0.0, None), ctx) is None          # 밤은 비율에 쓰지 않는다


# =============================================================== l2.py
def _additive(b):
    return {'method': 'additive', 'strata': {'': {'b': b, 'n': 99, 'ne': 99.0}}}


def _dew(b):
    return {'method': 'dew_point', 'strata': {'': {'b': b, 'n': 99, 'ne': 99.0}}}


H_BANDS = ('0-6', '6-12', '12-24', '24-48')


def _models(var, coef, kind='h', bands=None):
    bands = bands or (H_BANDS if kind == 'h' else ('0', '1', '2-3', '4-7'))
    return {(kind, var, b): coef for b in bands}


def _series(base=T0, **fn):
    return {v: {base + k * HOUR: f(k) for k in range(49)} for v, f in fn.items()}


def test_hourly_points_emit_only_bands_with_a_model_and_tag_lead_and_rev():
    cal = Calibrator(_models('T', _additive(-2.0), bands=('0-6',)), Ctx('UTC', 35.8, 127.1), rev=7)
    pts = l2.hourly_points('in-1', T0, _series(T=lambda k: 20.0), cal)
    assert sorted(int(p.tags['lead_h']) for p in pts) == list(range(6))
    assert {p.tags['cal_rev'] for p in pts} == {'7'}
    assert {p.measurement for p in pts} == {'fc_hourly_cal'}
    assert all(p.value == pytest.approx(18.0) and p.channel is None for p in pts)
    assert all(p.timestamp == T0 + int(p.tags['lead_h']) * HOUR for p in pts)


def test_hourly_humidity_uses_corrected_temperature_so_dew_point_is_preserved():
    models = {**_models('T', _additive(+3.0)), **_models('RH', _dew(0.0))}
    cal = Calibrator(models, Ctx('UTC', 35.8, 127.1), rev=1)
    pts = l2.hourly_points('in-1', T0, _series(T=lambda k: 20.0, RH=lambda k: 70.0), cal)
    t = next(p.value for p in pts if p.tags['var'] == 'T' and p.tags['lead_h'] == '2')
    rh = next(p.value for p in pts if p.tags['var'] == 'RH' and p.tags['lead_h'] == '2')
    assert t == pytest.approx(23.0)
    # 같은 이슬점에서 기온이 올랐으니 습도는 내려간다 (물리적 단조성)
    assert rh < 70.0 and 0.0 <= rh <= 100.0


def test_hourly_points_clamp_negative_wind_and_humidity_to_zero():
    models = _models('WS', {'method': 'log_ratio', 'strata': {'': {'g': math.log(0.5), 'n': 9, 'ne': 9.0}}})
    cal = Calibrator(models, Ctx('UTC'), rev=1)
    pts = l2.hourly_points('in-1', T0, _series(WS=lambda k: 0.0), cal)
    assert pts and all(p.value >= 0.0 for p in pts)


def test_hourly_rain_uses_probability_from_pop_series_clamped_to_unit_interval():
    seen = []

    class Spy(Calibrator):
        def value(self, kind, var, t, lead, fc, aux=None, t_cal=None):
            seen.append(aux)
            return fc
    rain_model = {'thr': 0.1, 'p_cut': 0.15, 'iso': [[1.0, 1.0]], 'amt': {'ratio': 1.0}}
    cal = Spy(_models('RAIN', rain_model, bands=('0-6',)), Ctx('UTC'), rev=1)
    series = {'RAIN': {T0 + 0: 1.0, T0 + HOUR: 1.0, T0 + 2 * HOUR: 1.0},
              'POP': {T0 + 0: 250.0, T0 + HOUR: -10.0}}
    l2.hourly_points('in-1', T0, series, cal)
    assert seen == [1.0, 0.0, None]


def test_daily_points_use_lead_in_days_and_midnight_utc_timestamps():
    models = _models('TMAX', _additive(-1.0), kind='d', bands=('0', '1', '2-3', '4-7'))
    cal = Calibrator(models, Ctx('UTC'), rev=4)
    today = 20000
    days = {today + k: {'TMAX': 20.0 + k, 'TMIN': 5.0, 'RAIN': 1.0, 'POP': 50.0} for k in range(8)}
    pts = l2.daily_points('in-d', today, days, cal)
    assert len(pts) == 8                                   # TMAX 만 모델이 있다
    assert {p.measurement for p in pts} == {'fc_daily_cal'}
    p3 = next(p for p in pts if p.tags['lead_d'] == '3')
    assert p3.timestamp == (today + 3) * DAY and p3.value == pytest.approx(22.0)
    assert {p.tags['cal_rev'] for p in pts} == {'4'}


def test_daily_points_skip_missing_values_and_pass_pop_for_rain():
    aux_seen = []

    class Spy(Calibrator):
        def value(self, kind, var, t, lead, fc, aux=None, t_cal=None):
            aux_seen.append((var, aux))
            return fc
    rain_model = {'thr': 1.0, 'p_cut': 0.15, 'iso': [[1.0, 1.0]], 'amt': {'ratio': 1.0}}
    cal = Spy({**_models('RAIN', rain_model, kind='d'), **_models('TMAX', _additive(0), kind='d')}, Ctx('UTC'), 1)
    days = {10: {'RAIN': 3.0, 'POP': 80.0, 'TMAX': None}, 11: {'RAIN': 2.0}}
    pts = l2.daily_points('in-d', 10, days, cal)
    assert [p.tags['var'] for p in pts] == ['RAIN', 'RAIN']
    assert aux_seen == [('RAIN', 0.8), ('RAIN', None)]


class _IO:
    def __init__(self, tz='UTC', hourly='in-1', daily=None):
        self.info = {'tz': tz, 'lat': 35.8, 'lon': 127.1, 'hourly_input': hourly, 'daily_input': daily}

    def site_info(self, site_id):
        return self.info


def _entry(kind, var, band, coef, status='adopted'):
    return {'kind': kind, 'var': var, 'band': band, 'status': status, 'coef': coef,
            'meta': {'picker': C.PICKER_VERSION}, 'rev': 3}


@pytest.fixture
def site(monkeypatch):
    state = {'mode': 'auto', 'row': type('R', (), {'active_rev': 3})(), 'entries': {}}
    monkeypatch.setattr(l2.store, 'site_mode', lambda sid: state['mode'])
    monkeypatch.setattr(l2.store, 'site_row', lambda sid: state['row'])
    monkeypatch.setattr(l2.store, 'entries_of_rev', lambda sid, rev: state['entries'])
    l2._done.clear()
    yield state
    l2._done.clear()


def _use(site_state, var='T', coef=None, kind='h'):
    bands = H_BANDS if kind == 'h' else ('0', '1', '2-3', '4-7')
    for b in bands:
        site_state['entries'][(kind, var, b)] = _entry(kind, var, b, coef or _additive(-2.0))


def _issue(base=T0):
    return {'fetched': base + 600.0, 'base': base,
            'series': _series(base, T=lambda k: 20.0, RH=lambda k: 60.0, POP=lambda k: 10.0), 'meta': {}}


def test_refresh_site_writes_nothing_when_off_or_without_active_revision(site, monkeypatch):
    _use(site)
    monkeypatch.setattr(F, 'latest_hourly_issue', lambda *a, **k: _issue())
    site['mode'] = 'off'
    assert l2.refresh_site('s', _IO(), now=T0 + 100.0, writer=lambda pts: len(pts)) == 0
    site['mode'] = 'auto'
    site['row'] = type('R', (), {'active_rev': 0})()
    assert l2.refresh_site('s', _IO(), now=T0 + 100.0, writer=lambda pts: len(pts)) == 0
    site['row'] = None
    assert l2.refresh_site('s', _IO(), now=T0 + 100.0, writer=lambda pts: len(pts)) == 0


def test_refresh_site_writes_nothing_when_no_model_is_in_force(site, monkeypatch):
    site['entries'] = {('h', 'T', '0-6'): _entry('h', 'T', '0-6', _additive(1.0), status='candidate')}
    monkeypatch.setattr(F, 'latest_hourly_issue', lambda *a, **k: _issue())
    assert l2.refresh_site('s', _IO(), now=T0 + 100.0, writer=lambda pts: len(pts)) == 0


def test_refresh_site_writes_hourly_curve_then_skips_same_issue_unless_forced(site, monkeypatch):
    _use(site)
    monkeypatch.setattr(F, 'latest_hourly_issue', lambda *a, **k: _issue())
    calls = []
    w = lambda pts: calls.append(len(pts)) or len(pts)
    assert l2.refresh_site('s', _IO(), now=T0 + 100.0, writer=w) == 49
    assert l2.refresh_site('s', _IO(), now=T0 + 200.0, writer=w) == 0
    assert l2.refresh_site('s', _IO(), now=T0 + 200.0, writer=w, force=True) == 49
    assert calls == [49, 49]
    # 새 발표(기준 시각이 바뀜)는 다시 쓴다
    monkeypatch.setattr(F, 'latest_hourly_issue', lambda *a, **k: _issue(T0 + HOUR))
    assert l2.refresh_site('s', _IO(), now=T0 + HOUR + 100.0, writer=w) == 49


def test_refresh_site_does_not_mark_issue_done_when_writer_fails(site, monkeypatch, caplog):
    _use(site)
    monkeypatch.setattr(F, 'latest_hourly_issue', lambda *a, **k: _issue())

    def boom(pts):
        raise OSError('influx down')
    assert l2.refresh_site('s', _IO(), now=T0 + 100.0, writer=boom) == 0
    assert not l2._done
    assert l2.refresh_site('s', _IO(), now=T0 + 100.0, writer=lambda pts: len(pts)) == 49   # 다음 시간에 재시도


def test_refresh_site_without_issue_or_inputs_writes_nothing(site, monkeypatch):
    _use(site)
    monkeypatch.setattr(F, 'latest_hourly_issue', lambda *a, **k: None)
    assert l2.refresh_site('s', _IO(), now=T0, writer=lambda p: len(p)) == 0
    assert l2.refresh_site('s', _IO(hourly=None), now=T0, writer=lambda p: len(p)) == 0


def test_refresh_site_marks_issue_done_when_everything_is_already_raw(site, monkeypatch):
    # T 보정이 있지만 발표본에 T 가 없어 점이 없으면 같은 발표는 다시 시도하지 않는다
    _use(site)
    issue = _issue()
    issue['series'] = {'RH': issue['series']['RH']}
    monkeypatch.setattr(F, 'latest_hourly_issue', lambda *a, **k: issue)
    assert l2.refresh_site('s', _IO(), now=T0 + 10, writer=lambda p: len(p)) == 0
    assert l2._done


def test_refresh_site_clears_done_table_when_it_grows_past_512(site, monkeypatch):
    _use(site)
    for i in range(600):
        l2._done[('x', i)] = 1
    monkeypatch.setattr(F, 'latest_hourly_issue', lambda *a, **k: _issue())
    assert l2.refresh_site('s', _IO(), now=T0 + 100.0, writer=lambda p: len(p)) == 49
    assert l2._done == {}


@pytest.mark.parametrize('tz,now_utc,expected_local_day', [
    # 뉴욕 서머타임 시작 직전: 3/8 02:00 EST 에 EDT 로 바뀐다. UTC 날짜와 현지 날짜가 다른 순간.
    ('America/New_York', datetime(2026, 3, 9, 3, 0, tzinfo=timezone.utc), datetime(2026, 3, 8)),      # 3/8 23:00 EDT
    ('America/New_York', datetime(2026, 3, 8, 6, 30, tzinfo=timezone.utc), datetime(2026, 3, 8)),      # 3/8 01:30 EST
    ('America/New_York', datetime(2026, 3, 8, 4, 30, tzinfo=timezone.utc), datetime(2026, 3, 7)),      # 3/7 23:30 EST
    ('Asia/Seoul', datetime(2026, 3, 8, 16, 0, tzinfo=timezone.utc), datetime(2026, 3, 9)),            # 3/9 01:00 KST
])
def test_refresh_site_daily_uses_the_site_local_date_as_today(site, monkeypatch, tz, now_utc, expected_local_day):
    _use(site, 'TMAX', kind='d')
    asked = {}
    fetched = now_utc.timestamp() - 600.0

    def latest_daily(inp, now, max_age, from_day):
        asked['from_day'] = from_day
        return {'fetched': fetched, 'days': {int(from_day // DAY) + k: {'TMAX': 20.0} for k in range(3)}}
    monkeypatch.setattr(F, 'latest_daily_days', latest_daily)
    monkeypatch.setattr(F, 'latest_hourly_issue', lambda *a, **k: None)
    got = []
    n = l2.refresh_site('s', _IO(tz=tz, hourly=None, daily='in-d'), now=now_utc.timestamp(),
                        writer=lambda pts: got.extend(pts) or len(pts))
    want_day = int(datetime(expected_local_day.year, expected_local_day.month, expected_local_day.day,
                            tzinfo=timezone.utc).timestamp() // DAY)
    assert asked['from_day'] == want_day * DAY
    assert n == 3
    # 발표일(받은 시각의 현지 날짜)이 곧 리드 0 이다
    assert min(int(p.tags['lead_d']) for p in got) == 0


def test_refresh_site_daily_falls_back_to_utc_for_unknown_timezone(site, monkeypatch):
    _use(site, 'TMAX', kind='d')
    now = datetime(2026, 3, 9, 3, 0, tzinfo=timezone.utc).timestamp()
    asked = {}

    def latest_daily(inp, n, max_age, from_day):
        asked['d'] = from_day
        return None
    monkeypatch.setattr(F, 'latest_daily_days', latest_daily)
    assert l2.refresh_site('s', _IO(tz='Not/AZone', hourly=None, daily='in-d'), now=now,
                           writer=lambda p: len(p)) == 0
    assert asked['d'] == int(now // DAY) * DAY


def test_refresh_all_isolates_failures_and_reports_only_sites_that_wrote(site, monkeypatch):
    class IO:
        def sites(self):
            return ['a', 'b', 'c', 'd']

        def has_forecast(self, sid):
            if sid == 'c':
                raise RuntimeError('db')
            return sid != 'd'

        def site_info(self, sid):
            return {'tz': 'UTC', 'lat': 1, 'lon': 2, 'hourly_input': 'in-' + sid, 'daily_input': None}
    _use(site)
    monkeypatch.setattr(F, 'latest_hourly_issue',
                        lambda inp, *a, **k: _issue() if inp == 'in-a' else None)
    out = l2.refresh_all(IO(), now=T0 + 100.0, writer=lambda pts: len(pts))
    assert out == {'a': 49}


# =============================================================== fc_store 읽기
class FakeInflux:
    """aot_fc 를 흉내 내는 메모리 저장소: write_influxdb_points + read_layer_points."""

    def __init__(self):
        self.rows = []

    def write(self, pts):
        for p in pts:
            tags = dict(p.tags)
            if p.channel is not None:
                tags['channel'] = str(p.channel)
            self.rows.append((p.measurement, p.device_id, float(p.timestamp), p.value, tags))
        return len(pts)

    def read(self, measurement, device_id, tag_filters, start, end):
        out = []
        for m, d, ts, v, tags in self.rows:
            if m != measurement or (device_id is not None and d != device_id):
                continue
            if not (start <= ts <= end):
                continue
            if any(tags.get(k) != v2 for k, v2 in (tag_filters or {}).items()):
                continue
            out.append((ts, v, dict(tags)))
        return sorted(out, key=lambda r: r[0])


@pytest.fixture
def fx(monkeypatch):
    import aot.utils.influx as influx
    fake = FakeInflux()
    monkeypatch.setattr(influx, 'write_influxdb_points', fake.write)
    monkeypatch.setattr(influx, 'read_layer_points', fake.read)
    return fake


def test_hourly_issue_round_trips_through_latest_hourly_issue(fx):
    series = _series(T0, T=lambda k: 10.0 + k, RAIN=lambda k: float(k % 3))
    assert F.store_hourly('in-1', T0 + 900, series, lat=35.8, lon=127.1, elev=20.0) > 0
    got = F.latest_hourly_issue('in-1', T0 + 1800, 7200)
    assert got['base'] == T0 and got['fetched'] == T0 + 900
    assert got['series']['T'][T0 + 5 * HOUR] == 15.0
    assert len(got['series']['T']) == 49
    assert got['meta'] == {'grid_latitude': 35.8, 'grid_longitude': 127.1, 'elevation': 20.0}


def test_latest_meta_respects_max_age_and_ignores_older_receipts(fx):
    F.store_hourly('in-1', T0 + 10, _series(T0, T=lambda k: 1.0))
    F.store_hourly('in-1', T0 + 2 * HOUR + 10, _series(T0 + 2 * HOUR, T=lambda k: 2.0))
    now = T0 + 2 * HOUR + 600
    assert F.latest_meta(F.M_HOURLY_META, 'in-1', now, 7200)['fetched'] == T0 + 2 * HOUR + 10
    assert F.latest_meta(F.M_HOURLY_META, 'in-1', now + 10 * HOUR, 7200) is None
    assert F.latest_meta(F.M_HOURLY_META, 'other', now, 7200) is None


def test_latest_meta_skips_rows_with_unreadable_channel_tag(fx):
    fx.rows.append((F.M_HOURLY_META, 'in-1', 1000.0, 5.0, {'channel': 'x'}))
    fx.rows.append((F.M_HOURLY_META, 'in-1', 1000.0, 7.0, {'channel': '0'}))
    assert F.latest_meta(F.M_HOURLY_META, 'in-1', 1100.0, 600) == {'fetched': 1000.0, 0: 7.0}


def test_latest_hourly_issue_none_when_meta_exists_but_no_points(fx):
    fx.rows.append((F.M_HOURLY_META, 'in-1', T0 + 5.0, 3.0, {'channel': '0'}))
    assert F.latest_hourly_issue('in-1', T0 + 100, 7200) is None


def test_read_hourly_issue_ignores_points_from_other_issues_and_bad_tags(fx):
    F.store_hourly('in-1', T0, _series(T0, T=lambda k: 1.0))
    F.store_hourly('in-1', T0 + HOUR, _series(T0 + HOUR, T=lambda k: 2.0))
    fx.rows.append((F.M_HOURLY, 'in-1', float(T0 + 3 * HOUR), 9.0, {'var': 'T', 'lead_h': 'bad'}))
    fx.rows.append((F.M_HOURLY, 'in-1', float(T0 + 3 * HOUR), 9.0, {'var': 'ZZ', 'lead_h': '3'}))
    first = F.read_hourly_issue('in-1', T0)
    assert first['T'][1] == 1.0 or first['T'][0] == 1.0
    # T0+1h 의 점은 T0 발표(lead 1, 값 1.0)와 T0+1h 발표(lead 0, 값 2.0)가 겹친다 — 기준이 맞는 쪽만
    assert set(first) == {'T'}
    assert all(v == 1.0 for v in first['T'].values())
    only = F.read_hourly_issue('in-1', T0, vars_=['RH'])
    assert only == {}


def test_latest_daily_days_prefers_the_latest_issue_for_each_target_day(fx):
    day0 = int(datetime(2026, 10, 13, tzinfo=timezone.utc).timestamp())
    # 10/13 발표: 10/13~10/15, 10/14 발표: 10/14~10/16 — 겹치는 날은 리드가 작은(최신) 발표가 이긴다
    F.store_daily('in-d', day0 + 3600, 0.0, {('TMAX', 0): 20.0, ('TMAX', 1): 21.0, ('TMAX', 2): 22.0})
    F.store_daily('in-d', day0 + DAY + 3600, 0.0, {('TMAX', 0): 31.0, ('TMAX', 1): 32.0, ('TMAX', 2): 33.0})
    got = F.latest_daily_days('in-d', day0 + DAY + 7200, 36 * 3600, day0)
    d = day0 // DAY
    assert got['fetched'] == day0 + DAY + 3600
    assert got['days'][d]['TMAX'] == 20.0
    assert got['days'][d + 1]['TMAX'] == 31.0          # 두 발표 중 리드 0 인 최신 값
    assert got['days'][d + 2]['TMAX'] == 32.0
    assert got['days'][d + 3]['TMAX'] == 33.0


def test_latest_daily_days_none_when_stale_empty_or_before_window(fx):
    day0 = int(datetime(2026, 10, 13, tzinfo=timezone.utc).timestamp())
    assert F.latest_daily_days('in-d', day0, 3600, day0) is None
    F.store_daily('in-d', day0 + 3600, 0.0, {('TMAX', 0): 20.0})
    assert F.latest_daily_days('in-d', day0 + 7200, 36 * 3600, day0 + 5 * DAY) is None   # 창 밖
    assert F.latest_daily_days('in-d', day0 + 100 * DAY, 3600, day0) is None              # 너무 오래됨


def test_latest_daily_days_skips_unknown_vars_and_unreadable_leads(fx):
    day0 = int(datetime(2026, 10, 13, tzinfo=timezone.utc).timestamp())
    F.store_daily('in-d', day0 + 3600, 0.0, {('TMAX', 0): 20.0})
    fx.rows.append((F.M_DAILY, 'in-d', float(day0), 1.0, {'var': 'TMAX', 'lead_d': 'x'}))
    fx.rows.append((F.M_DAILY, 'in-d', float(day0), 1.0, {'var': 'WMO', 'lead_d': '0'}))
    got = F.latest_daily_days('in-d', day0 + 7200, 36 * 3600, day0)
    assert got['days'] == {day0 // DAY: {'TMAX': 20.0}}


def test_daily_issue_and_leads_round_trip_with_local_issue_date(fx):
    # 서울(UTC+9) 10/14 03:00 KST = 10/13 18:00 UTC: 발표일은 현지 날짜 10/14
    fetched = datetime(2026, 10, 13, 18, 0, tzinfo=timezone.utc).timestamp()
    F.store_daily('in-d', fetched, 9 * 3600.0, {('TMAX', 0): 20.0, ('TMAX', 1): 21.0, ('RAIN', 2): 5.0})
    from datetime import date
    issue = F.read_daily_issue('in-d', date(2026, 10, 14))
    assert issue == {'TMAX': {0: 20.0, 1: 21.0}, 'RAIN': {2: 5.0}}
    assert F.read_daily_issue('in-d', date(2026, 10, 13)) == {}
    start = int(datetime(2026, 10, 14, tzinfo=timezone.utc).timestamp())
    assert F.read_daily_leads('in-d', 'TMAX', start, start + 3 * DAY, 1) == [(start + DAY, 21.0)]


def test_read_daily_issue_skips_bad_rows(fx):
    from datetime import date
    base = int(datetime(2026, 10, 14, tzinfo=timezone.utc).timestamp())
    fx.rows.append((F.M_DAILY, 'in-d', float(base), 1.0, {'var': 'TMAX', 'lead_d': 'zz'}))
    fx.rows.append((F.M_DAILY, 'in-d', float(base), 1.0, {'var': 'NOPE', 'lead_d': '0'}))
    assert F.read_daily_issue('in-d', date(2026, 10, 14)) == {}
