# coding=utf-8
"""노지 물 수지 모델(FieldBucketModel)·앙상블 필터(FieldEnKF)·독립 참값(FieldPlant)의 수치 성질.

숫자 하나가 아니라 물리 성질로 본다: 물 보존(공급 = Δ저장 + 나간 물), 단조성(ET0 가 크면 더 마른다), 한계(포화·기건·위조점),
필터가 관측 쪽으로 움직이는가, 입력 오차가 확률로 번지는가.
"""
import math

import numpy as np
import pytest

from aot.functions.utils.field_twin import model as M
from aot.functions.utils.field_twin.enkf import FieldEnKF, CAL_A_BOUNDS, CAL_B_BOUNDS
from aot.functions.utils.field_twin.params import CROPS, CropParams, FieldPrior, SensorSpec, TEXTURES
from aot.functions.utils.field_twin.sim import field_plant as FP

LOAM = FieldPrior(texture='loam')


def _model(crop='perilla', **kw):
    return M.FieldBucketModel(crop=crop, **kw)


def _x(m, theta=(0.25, 0.25, 0.25), **params):
    x = m.init_state(prior=FieldPrior(texture='loam', theta0=list(theta)))
    for k, v in params.items():
        x[m.idx[k]] = v
    return x


def _gap(m, x0, x1, f):
    """저장 변화 − (들어온 물 − 나간 물). 닫혀 있으면 0."""
    ds = float(np.sum(m.storage_mm(x1) - m.storage_mm(x0)))
    flows = float(np.sum(f['rain'] + f['irr'] - f['runoff'] - f['evap'] - f['transp'] - f['drain']))
    return ds - flows


# ── 입력 정리와 생성자 ────────────────────────────────────────────────────────

class TestAmount:
    def test_unknown_and_negative_amounts_become_zero(self):
        assert M._amount(None) == 0.0
        assert M._amount(float('nan')) == 0.0
        assert M._amount(-3.0) == 0.0
        assert M._amount(4.5) == 4.5

    def test_array_amounts_are_cleaned_member_by_member(self):
        out = M._amount([1.0, float('nan'), -2.0, 3.0])
        assert isinstance(out, np.ndarray)
        assert out.tolist() == [1.0, 0.0, 0.0, 3.0]


class TestConstruction:
    def test_crop_may_be_given_as_object(self):
        crop = CropParams(name='x', kcb_mid=0.8)
        assert _model(crop=crop).crop is crop

    def test_unknown_crop_name_raises(self):
        with pytest.raises(KeyError):
            _model(crop='dragonfruit')

    @pytest.mark.parametrize('edges', [(0.0, 0.1, 0.3), (0.0, 0.1, 0.3, 0.6, 1.0), (0.0, 0.3, 0.3, 0.6),
                                       (0.0, 0.3, 0.1, 0.6)])
    def test_layers_must_be_three_and_increasing(self, edges):
        with pytest.raises(ValueError):
            _model(edges_m=edges)

    def test_names_and_indices_cover_states_then_parameters(self):
        m = _model()
        assert m.names == m.state_names + m.param_names and m.n == 11
        assert [m.idx[n] for n in m.names] == list(range(11))
        assert m.dz_m.tolist() == pytest.approx([0.10, 0.20, 0.30])


# ── 상태 정리 ────────────────────────────────────────────────────────────────

class TestSoilAndClip:
    def test_soil_orders_disordered_members(self):
        m = _model()
        x = _x(m)
        x[m.idx['theta_wp']], x[m.idx['theta_fc']], x[m.idx['theta_sat']] = 0.25, 0.20, 0.31   # wp>fc, sat-fc<gap
        wp, fc, sat = m.soil(x)
        assert wp + M._MIN_GAP <= fc <= sat - M._MIN_GAP
        assert (wp, sat) == (0.25, 0.31) or fc >= wp + M._MIN_GAP

    def test_clip_enforces_parameter_bounds_and_theta_limits(self):
        m = _model()
        x = _x(m)
        x[m.idx['tau_drain_d']] = 1e6
        x[m.idx['kcb_scale']] = -3.0
        x[m.idx['k_bottom']] = 7.0
        x[m.idx['theta1']] = 5.0                       # 포화 위
        x[m.idx['theta2']] = -1.0                      # 기건 아래
        y = m.clip(x)
        assert y[m.idx['tau_drain_d']] == 30.0 and y[m.idx['kcb_scale']] == 0.0 and y[m.idx['k_bottom']] == 1.0
        sat, wp = y[m.idx['theta_sat']], y[m.idx['theta_wp']]
        assert y[m.idx['theta1']] == sat and y[m.idx['theta2']] == pytest.approx(0.5 * wp)
        assert x[m.idx['theta1']] == 5.0               # 입력은 그대로(사본)

    def test_clip_works_on_ensembles(self):
        m = _model()
        X = np.tile(_x(m), (5, 1))
        X[2, m.idx['theta_fc']] = 0.9
        Y = m.clip(X)
        assert Y.shape == X.shape
        assert np.all(Y[:, m.idx['theta_fc']] <= Y[:, m.idx['theta_sat']] - M._MIN_GAP + 1e-12)


class TestInitState:
    def test_mean_state_comes_from_texture_table(self):
        m = _model()
        x = m.init_state(prior=FieldPrior(texture='sand'))
        t = TEXTURES['sand']
        assert x[m.idx['theta_fc']] == t.theta_fc and x[m.idx['tau_drain_d']] == t.tau_drain_d
        assert [x[m.idx['theta%d' % k]] for k in (1, 2, 3)] == [t.theta_fc] * 3     # 기본은 포장용수량에서 시작
        assert x[m.idx['Ts1']] == 20.0 and x[m.idx['gdd']] == 0.0
        assert m.rew_mm == t.rew_mm                    # rew 를 토성에서 읽어 둔다

    def test_given_rew_is_not_overwritten(self):
        m = _model(rew_mm=3.3)
        m.init_state(prior=FieldPrior(texture='clay'))
        assert m.rew_mm == 3.3

    def test_initial_theta_is_used_when_given(self):
        m = _model()
        x = m.init_state(prior=FieldPrior(texture='loam', theta0=[0.2, 0.3, 0.4]))
        assert [x[m.idx['theta%d' % k]] for k in (1, 2, 3)] == [0.2, 0.3, 0.4]

    def test_ensemble_is_seeded_bounded_and_log_normal_positive(self):
        m = _model()
        a = m.init_state(prior=LOAM, n=200, rng=np.random.default_rng(3))
        b = _model().init_state(prior=LOAM, n=200, rng=np.random.default_rng(3))
        assert a.shape == (200, 11) and np.array_equal(a, b)
        assert np.all(a[:, m.idx['tau_drain_d']] > 0) and np.all(a[:, m.idx['kcb_scale']] >= 0)
        assert a[:, m.idx['theta_fc']].std() > 0.02
        assert np.all(a[:, m.idx['k_bottom']] == 1.0)          # k_bottom_sd = 0 → 퍼지지 않는다
        assert np.all(np.isclose(m.clip(a), a))                # 이미 물리 범위 안

    def test_ensemble_without_rng_still_works(self):
        assert _model().init_state(prior=LOAM, n=3).shape == (3, 11)


# ── 관측식·파생·위험 ──────────────────────────────────────────────────────────

class TestObserveDerivedRisks:
    def test_observe_is_a_times_100_theta_plus_b_for_the_sensor_layer(self):
        m = _model()
        x = _x(m, (0.10, 0.20, 0.30))
        assert m.observe(x, SensorSpec('s', layer=0)) == pytest.approx(10.0)
        assert m.observe(x, SensorSpec('s', layer=2, a=1.2, b=-1.0)) == pytest.approx(1.2 * 30.0 - 1.0)

    def test_observe_takes_member_wise_calibration(self):
        m = _model()
        X = np.tile(_x(m, (0.2, 0.2, 0.2)), (3, 1))
        out = m.observe(X, SensorSpec('s', layer=1, a=np.array([1.0, 2.0, 3.0]), b=np.array([0.0, 1.0, 2.0])))
        assert out.tolist() == pytest.approx([20.0, 41.0, 62.0])

    def test_derived_at_field_capacity_has_no_depletion(self):
        m = _model()
        x = _x(m)                                            # θ = θfc
        d = m.derived(x, dap=60)
        assert d['Dr_mm'] == pytest.approx(0.0) and d['Ks'] == 1.0 and not d['overwet']
        assert d['theta_root_pct'] == pytest.approx(25.0)
        assert d['RAW_mm'] == pytest.approx(m.crop.p_tab * d['TAW_mm'])

    def test_derived_at_wilting_point_exhausts_water_and_ks_is_zero(self):
        m = _model()
        wp = TEXTURES['loam'].theta_wp
        d = m.derived(_x(m, (wp, wp, wp)), dap=60)
        assert d['Dr_mm'] == pytest.approx(d['TAW_mm']) and d['Ks'] == pytest.approx(0.0)

    def test_taw_of_rooted_layers_in_mm(self):
        # 중기(Zr = 1.0 m → 맨 아래 0.6 m 로 잘림): TAW = (θfc − θwp)·600 mm
        m = _model()
        d = m.derived(_x(m), dap=60)
        assert d['TAW_mm'] == pytest.approx((0.25 - 0.12) * 600.0)

    def test_derived_flags_overwet_midway_between_fc_and_saturation(self):
        m = _model()
        sat, fc = TEXTURES['loam'].theta_sat, TEXTURES['loam'].theta_fc
        thr = fc + 0.5 * (sat - fc)
        assert bool(m.derived(_x(m, (thr,) * 3), dap=60)['overwet'])
        assert not bool(m.derived(_x(m, (thr - 0.005,) * 3), dap=60)['overwet'])

    def test_derived_on_ensemble_returns_per_member_arrays(self):
        m = _model()
        X = m.init_state(prior=LOAM, n=6, rng=np.random.default_rng(0))
        d = m.derived(X, dap=30)
        assert all(np.shape(v) == (6,) for v in d.values())

    def test_risks_are_probabilities_and_rise_as_the_soil_dries(self):
        m = _model()
        rng = np.random.default_rng(1)
        X = m.init_state(prior=FieldPrior(texture='loam', theta0=[0.25] * 3), n=40, rng=rng)
        traj = []
        for _ in range(25):
            X = m.step(X, {}, {'rain_mm': 0.0, 'et0_mm': 6.0, 'dap': 60})
            traj.append(X)
        traj = np.stack(traj, axis=1)
        r = m.risks(traj, dap0=60.0)
        assert set(r) == {'p_water_short', 'p_water_short_severe', 'p_overwet'}
        for v in r.values():
            assert v.shape == (25,) and np.all((v >= 0) & (v <= 1))
        assert r['p_water_short'][-1] >= r['p_water_short'][0]
        assert np.all(r['p_water_short_severe'] <= r['p_water_short'] + 1e-12)   # 0.7 미만 ⊂ 1 미만
        assert r['p_water_short'][-1] > 0.9


class TestRootAndCover:
    def test_root_depth_grows_with_kcb_and_is_bounded_by_profile(self):
        m = _model()
        c = m.crop
        assert m._root_depth(c.kcb_ini) == pytest.approx(max(c.zr_min_m, 0.10))
        assert m._root_depth(c.kcb_mid) == pytest.approx(0.6)       # zr_max 1.0 → 층 바닥 0.6 m 으로 자름
        assert m._root_depth(c.kcb_ini - 5) == m._root_depth(c.kcb_ini)
        assert m._root_depth(c.kcb_mid + 5) == m._root_depth(c.kcb_mid)

    def test_bare_crop_roots_are_at_least_the_top_layer(self):
        m = _model(crop='bare')
        assert m._root_depth(0.10) == pytest.approx(0.10)

    def test_overlap_is_layer_thickness_inside_root_zone(self):
        m = _model()
        assert m._overlap(0.0).tolist() == [0.0, 0.0, 0.0]
        assert m._overlap(0.20).tolist() == pytest.approx([0.10, 0.10, 0.0])
        assert m._overlap(5.0).tolist() == pytest.approx([0.10, 0.20, 0.30])

    def test_cover_is_between_zero_and_cap_and_monotone_in_kcb(self):
        m = _model()
        vals = [m._cover(k) for k in (0.0, 0.15, 0.4, 0.8, 1.05, 1.3)]
        assert all(0.0 <= v <= 0.99 for v in vals)
        assert vals == sorted(vals) and vals[0] == 0.0 and vals[-1] <= 0.99


# ── 한 스텝: 물 보존과 단조성 ─────────────────────────────────────────────────

class TestStepConservation:
    @pytest.mark.parametrize('rain,irr,et0,dt,theta', [
        (0.0, 0.0, 6.0, 86400.0, (0.18, 0.30, 0.40)),
        (40.0, 10.0, 3.0, 86400.0, (0.25, 0.25, 0.25)),
        (400.0, 0.0, 1.0, 86400.0, (0.25, 0.30, 0.46)),      # 맨 아래까지 포화 → 지표 유출
        (400.0, 100.0, 1.0, 86400.0, (0.46, 0.46, 0.46)),    # 처음부터 포화
        (12.0, 0.0, 5.0, 3600.0, (0.10, 0.12, 0.15)),         # 짧은 스텝(부분 스텝 1)
        (12.0, 5.0, 5.0, 4.5 * 86400.0, (0.20, 0.20, 0.20)),  # 4.5 일 한 번에(부분 스텝 36)
        (0.0, 0.0, 0.0, 86400.0, (0.30, 0.30, 0.30)),
    ])
    def test_storage_change_equals_inflow_minus_outflow(self, rain, irr, et0, dt, theta):
        m = _model()
        x0 = _x(m, theta)
        x1, f = m.step_fluxes(x0, {'irr_mm': irr}, {'rain_mm': rain, 'et0_mm': et0, 'dap': 50}, dt)
        assert _gap(m, x0, x1, f) == pytest.approx(0.0, abs=1e-8)

    def test_ensemble_with_member_wise_rain_conserves_water_for_each_member(self):
        m = _model()
        X = m.init_state(prior=FieldPrior(texture='loam', theta0=[0.2] * 3), n=12, rng=np.random.default_rng(2))
        rain = np.linspace(0.0, 150.0, 12)
        X1, f = m.step_fluxes(X, {}, {'rain_mm': rain, 'et0_mm': 4.0, 'dap': 40})
        ds = m.storage_mm(X1) - m.storage_mm(X)
        flows = f['rain'] + f['irr'] - f['runoff'] - f['evap'] - f['transp'] - f['drain']
        assert np.allclose(ds, flows, atol=1e-8)
        assert np.allclose(f['rain'], rain)

    def test_excess_beyond_saturation_leaves_as_runoff_not_as_lost_water(self):
        m = _model(crop='bare')
        x0 = _x(m, (0.463, 0.463, 0.463))
        x1, f = m.step_fluxes(x0, {}, {'rain_mm': 50.0, 'et0_mm': 0.0})
        assert float(f['runoff']) > 40.0
        assert np.all(x1[:3] <= x1[m.idx['theta_sat']] + 1e-9)

    def test_soil_never_exceeds_saturation_in_a_storm(self):
        m = _model()
        x = m.step(_x(m, (0.3, 0.3, 0.3)), {}, {'rain_mm': 1000.0, 'et0_mm': 0.0})
        assert np.all(x[:3] <= x[m.idx['theta_sat']] + 1e-9)

    def test_negative_rain_and_et0_are_treated_as_zero(self):
        m = _model()
        x = _x(m)
        a = m.step(x, {'irr_mm': -5.0}, {'rain_mm': -9.0, 'et0_mm': -2.0})
        b = m.step(x, {}, {'rain_mm': 0.0, 'et0_mm': 0.0})
        assert np.allclose(a, b)

    def test_input_vector_is_not_modified(self):
        m = _model()
        x = _x(m)
        before = x.copy()
        m.step(x, {}, {'rain_mm': 10.0, 'et0_mm': 4.0, 't_mean': 25.0})
        assert np.array_equal(x, before)

    def test_rew_defaults_to_loam_when_init_state_was_never_called(self):
        m = _model()
        assert m.rew_mm is None
        x = np.zeros(m.n)
        x[m.idx['theta_wp']], x[m.idx['theta_fc']], x[m.idx['theta_sat']] = 0.12, 0.25, 0.46
        x[m.idx['tau_drain_d']], x[m.idx['kcb_scale']], x[m.idx['k_bottom']] = 2.0, 1.0, 1.0
        x[:3] = 0.25
        m.step(x, {}, {'et0_mm': 4.0})
        assert m.rew_mm == TEXTURES['loam'].rew_mm


class TestStepPhysics:
    def test_more_et0_dries_the_soil_more(self):
        m = _model()
        x = _x(m)
        totals = []
        for et0 in (0.0, 2.0, 5.0, 8.0):
            x1 = m.step(x, {}, {'rain_mm': 0.0, 'et0_mm': et0, 'dap': 60})
            totals.append(float(m.storage_mm(x1)))
        assert totals == sorted(totals, reverse=True) and totals[0] > totals[-1]

    def test_bare_soil_has_no_transpiration_and_perilla_has(self):
        w = {'rain_mm': 0.0, 'et0_mm': 5.0, 'dap': 60}
        m = _model(crop='bare')
        _, f_bare = m.step_fluxes(_x(m), {}, w)
        # 맨땅 작물의 Kcb 는 0.10 — 증산은 있어도 작다
        mp = _model()
        _, f_crop = mp.step_fluxes(_x(mp), {}, w)
        assert float(f_crop['transp']) > 3 * float(f_bare['transp'])

    def test_kcb_scale_zero_stops_transpiration(self):
        m = _model()
        _, f = m.step_fluxes(_x(m, kcb_scale=0.0), {}, {'rain_mm': 0.0, 'et0_mm': 5.0, 'dap': 60})
        assert float(f['transp']) == 0.0

    def test_transpiration_is_cut_by_water_stress(self):
        m = _model()
        wet = m.step_fluxes(_x(m), {}, {'et0_mm': 5.0, 'dap': 60})[1]['transp']
        wp = TEXTURES['loam'].theta_wp
        dry = m.step_fluxes(_x(m, (wp, wp, wp)), {}, {'et0_mm': 5.0, 'dap': 60})[1]['transp']
        assert float(dry) < 0.05 * float(wet)

    def test_evaporation_is_limited_by_air_dry_floor_of_top_layer(self):
        m = _model(crop='bare')
        x = _x(m, (0.13, 0.13, 0.13))
        for _ in range(60):
            x = m.step(x, {}, {'et0_mm': 8.0})
        assert x[m.idx['theta1']] >= 0.5 * x[m.idx['theta_wp']] - 1e-9

    def test_drainage_leaves_a_wetter_profile_slower_with_longer_time_constant(self):
        m = _model(crop='bare')
        fast = _x(m, (0.40, 0.40, 0.40), tau_drain_d=0.5)
        slow = _x(m, (0.40, 0.40, 0.40), tau_drain_d=8.0)
        f1 = m.step_fluxes(fast, {}, {})[1]['drain']
        f2 = m.step_fluxes(slow, {}, {})[1]['drain']
        assert float(f1) > float(f2) > 0.0

    def test_blocked_bottom_means_no_deep_drainage(self):
        m = _model(crop='bare')
        _, f = m.step_fluxes(_x(m, (0.40, 0.40, 0.40), k_bottom=0.0), {}, {})
        assert float(f['drain']) == 0.0

    def test_soil_temperature_relaxes_toward_air_with_one_day_time_constant(self):
        m = _model()
        x = _x(m)
        x[m.idx['Ts1']] = 10.0
        y = m.step(x, {}, {'t_mean': 20.0})
        assert y[m.idx['Ts1']] == pytest.approx(10.0 + 10.0 * (1 - math.exp(-1.0)))
        y2 = m.step(x, {}, {'t_mean': 20.0}, dt_s=3600.0)
        assert 10.0 < y2[m.idx['Ts1']] < y[m.idx['Ts1']]

    def test_growing_degree_days_accumulate_above_base_only(self):
        m = _model()
        x = _x(m)
        assert m.step(x, {}, {'t_mean': 25.0})[m.idx['gdd']] == pytest.approx(15.0)
        assert m.step(x, {}, {'t_mean': 5.0})[m.idx['gdd']] == 0.0
        assert m.step(x, {}, {'t_mean': 25.0}, dt_s=43200.0)[m.idx['gdd']] == pytest.approx(7.5)

    @pytest.mark.parametrize('tm', [None, float('nan')])
    def test_unknown_air_temperature_leaves_temperature_and_gdd_unchanged(self, tm):
        m = _model()
        x = _x(m)
        y = m.step(x, {}, {'t_mean': tm})
        assert y[m.idx['Ts1']] == x[m.idx['Ts1']] and y[m.idx['gdd']] == 0.0

    def test_parameters_are_not_changed_by_a_step(self):
        m = _model()
        x = _x(m)
        y = m.step(x, {'irr_mm': 5.0}, {'rain_mm': 20.0, 'et0_mm': 4.0, 't_mean': 22.0})
        assert np.array_equal(y[5:], x[5:])

    def test_irrigation_and_rain_are_interchangeable_for_water_input(self):
        m = _model()
        x = _x(m, (0.2, 0.2, 0.2))
        a = m.step(x, {'irr_mm': 12.0}, {'et0_mm': 3.0})
        b = m.step(x, {}, {'rain_mm': 12.0, 'et0_mm': 3.0})
        assert np.allclose(a, b)


# ── EnKF ──────────────────────────────────────────────────────────────────────

def _enkf(n=64, seed=0, sensors=None, **kw):
    sensors = sensors if sensors is not None else [SensorSpec('s1', layer=0, r_sd=1.0)]
    return FieldEnKF(model=_model(), sensors=sensors, n_members=n,
                     prior=FieldPrior(texture='loam', theta0=[0.25] * 3), seed=seed, **kw)


class TestEnKFSetup:
    def test_calibration_columns_are_appended_per_estimating_sensor(self):
        f = _enkf(sensors=[SensorSpec('a', layer=0), SensorSpec('b', layer=1, estimate_cal=False),
                           SensorSpec('c', layer=2)])
        assert f.names[-4:] == ['cal_a:a', 'cal_b:a', 'cal_a:c', 'cal_b:c']
        assert set(f.cal_idx) == {'a', 'c'} and f.X.shape == (64, 11 + 4)
        assert 'b' not in f.cal_idx

    def test_same_seed_gives_identical_ensemble_and_different_seed_does_not(self):
        assert np.array_equal(_enkf(seed=5).X, _enkf(seed=5).X)
        assert not np.array_equal(_enkf(seed=5).X, _enkf(seed=6).X)

    def test_sensor_view_carries_ensemble_calibration_only_for_estimated_sensors(self):
        f = _enkf(sensors=[SensorSpec('a', layer=0), SensorSpec('b', layer=1, estimate_cal=False)])
        va = f.sensor_view(f.sensors[0])
        assert np.shape(va.a) == (64,) and np.shape(va.b) == (64,)
        assert f.sensor_view(f.sensors[1]) is f.sensors[1]

    def test_predict_obs_uses_member_calibration(self):
        f = _enkf()
        hx = f.predict_obs(f.sensors[0])
        ia, ib = f.cal_idx['s1']
        assert np.allclose(hx, f.X[:, ia] * 100.0 * f.X[:, 3 - 3] + f.X[:, ib])

    def test_clip_bounds_calibration_columns(self):
        f = _enkf()
        ia, ib = f.cal_idx['s1']
        f.X[0, ia], f.X[1, ia] = 99.0, -1.0
        f.X[0, ib], f.X[1, ib] = 999.0, -999.0
        f._clip(f.X)
        assert f.X[0, ia] == CAL_A_BOUNDS[1] and f.X[1, ia] == CAL_A_BOUNDS[0]
        assert f.X[0, ib] == CAL_B_BOUNDS[1] and f.X[1, ib] == CAL_B_BOUNDS[0]


class TestEnKFForecast:
    def test_without_noise_every_member_equals_the_deterministic_model_step(self):
        f = _enkf()
        before = f.X.copy()
        f.forecast({}, {'rain_mm': 0.0, 'et0_mm': 4.0, 't_mean': 20.0, 'dap': 30}, noise=False)
        expect = f.model.step(before[:, :f.model.n], {}, {'rain_mm': 0.0, 'et0_mm': 4.0, 't_mean': 20.0, 'dap': 30})
        assert np.allclose(f.X[:, :f.model.n], f.model.clip(expect))
        assert np.array_equal(f.X[:, f.model.n:], before[:, f.model.n:])      # 보정 열은 그대로

    def test_process_noise_perturbs_layer_water_by_about_its_daily_sd(self):
        a, b = _enkf(n=400, seed=1), _enkf(n=400, seed=1)
        a.forecast({}, {'et0_mm': 0.0}, noise=False)
        b.forecast({}, {'et0_mm': 0.0}, noise=True)
        j = a.model.idx['theta1']
        diff = b.X[:, j] - a.X[:, j]
        assert diff.std() == pytest.approx(0.010, rel=0.2)       # DEFAULT_PROCESS_SD['theta1']

    def test_rain_error_is_mean_one_and_spreads_the_wetting(self):
        f = _enkf(n=400, seed=2, rain_log_sd=0.5)
        f.X[:, :3] = 0.06                                 # 포장용수량보다 한참 아래 — 빠지는 물이 없다
        f.forecast({}, {'rain_mm': 10.0, 'et0_mm': 0.0}, noise=False, rain_noise=True)
        gain = (f.X[:, 0] - 0.06) * 100.0                 # 1 층 두께 0.1 m → Δθ×100 = mm
        assert gain.mean() == pytest.approx(10.0, rel=0.08)
        assert gain.std() > 2.0

    def test_zero_rain_log_sd_trusts_the_rain(self):
        f = _enkf(rain_log_sd=0.0)
        f.X[:, :3] = 0.08
        f.forecast({}, {'rain_mm': 5.0, 'et0_mm': 0.0}, noise=False, rain_noise=True)
        # 비를 그대로 믿으면 거의 모든 멤버가 같은 만큼 젖는다(0.08 + 5/100). 몇 멤버만 θwp 가 높아 아래서 잘린다
        assert np.mean(np.isclose(f.X[:, 0], 0.13, atol=1e-9)) > 0.9
        assert f._last_rain == 5.0

    def test_step_supplied_rain_log_sd_overrides_default_for_that_step_only(self):
        f = _enkf(n=300, seed=3, rain_log_sd=0.0)
        f.X[:, :3] = 0.08
        f.forecast({}, {'rain_mm': 5.0, 'et0_mm': 0.0, 'rain_log_sd': 0.8}, noise=False, rain_noise=True)
        assert f.X[:, 0].std() > 0.02
        assert f.rain_log_sd == 0.0

    def test_known_irrigation_counts_as_water_day_for_gate(self):
        f = _enkf()
        f.forecast({'irr_mm': 6.0}, {'rain_mm': 1.0, 'et0_mm': 0.0}, noise=False)
        assert f._last_rain == pytest.approx(7.0)
        f.forecast({'irr_mm': float('nan')}, {'et0_mm': 0.0}, noise=False)
        assert f._last_rain == 0.0

    def test_zero_process_sd_leaves_state_unchanged_by_noise(self):
        f = _enkf(process_sd={})
        before = f.X.copy()
        f._noise(1.0)
        assert np.array_equal(f.X, before)

    def test_log_walk_parameters_stay_positive_under_noise(self):
        f = _enkf(n=200, process_sd={'tau_drain_d': 2.0, 'cal_a': 2.0})
        for _ in range(5):
            f._noise(1.0)
        assert np.all(f.X[:, f.model.idx['tau_drain_d']] > 0)
        assert np.all(f.X[:, f.cal_idx['s1'][0]] > 0)

    def test_negative_time_step_adds_no_noise(self):
        f = _enkf()
        before = f.X.copy()
        f._noise(-1.0)
        assert np.array_equal(f.X, before)


class TestEnKFUpdate:
    def test_observation_pulls_mean_toward_it_and_shrinks_spread(self):
        f = _enkf(n=200, seed=1)
        s = f.sensors[0]
        prior = f.predict_obs(s)
        y = float(prior.mean()) + 2.0
        infos = f.update({'s1': y})
        post = f.predict_obs(s)
        assert len(infos) == 1 and infos[0].used and infos[0].sensor_id == 's1'
        assert infos[0].innovation == pytest.approx(2.0)
        assert abs(post.mean() - y) < abs(prior.mean() - y)
        assert post.std() < prior.std()

    def test_unknown_sensor_none_and_nan_are_skipped(self):
        f = _enkf()
        before = f.X.copy()
        assert f.update({'zzz': 20.0, 's1': None}) == []
        assert f.update({'s1': float('nan')}) == []
        assert np.array_equal(f.X, before) and f.log == []

    def test_updates_are_logged_and_state_stays_in_physical_range(self):
        f = _enkf()
        f.update({'s1': 200.0})                        # 터무니없는 값도 범위를 깨지 않는다
        m = f.model
        assert len(f.log) == 1
        assert np.all(f.X[:, m.idx['theta1']] <= f.X[:, m.idx['theta_sat']] + 1e-12)
        assert np.all(f.X[:, f.cal_idx['s1'][1]] <= CAL_B_BOUNDS[1])

    def test_unexplained_drop_without_rain_is_flagged_as_sensor_shift_and_reopens_offset(self):
        f = _enkf(n=100, seed=4)
        ib = f.cal_idx['s1'][1]
        sd_before = f.X[:, ib].std()
        mu = float(f.predict_obs(f.sensors[0]).mean())
        f._last_rain = 0.0
        info = f.update({'s1': mu - 40.0})[0]
        assert info.shift and not info.wetting and info.innovation == pytest.approx(-40.0)
        assert f.X[:, ib].std() != sd_before

    def test_unexplained_rise_without_rain_opens_water_not_calibration(self):
        f = _enkf(n=100, seed=4)
        mu = float(f.predict_obs(f.sensors[0]).mean())
        th_before = f.X[:, f.model.idx['theta1']].copy()
        f._last_rain = 0.0
        info = f.update({'s1': mu + 40.0})[0]
        assert info.wetting and not info.shift
        assert f.X[:, f.model.idx['theta1']].mean() > th_before.mean()

    def test_same_jump_on_a_rainy_day_is_not_treated_as_an_artifact(self):
        f = _enkf(n=100, seed=4)
        mu = float(f.predict_obs(f.sensors[0]).mean())
        f._last_rain = 20.0
        i1 = f.update({'s1': mu - 40.0})[0]
        assert not i1.shift and not i1.wetting

    def test_drop_on_sensor_without_calibration_is_not_a_shift(self):
        f = _enkf(sensors=[SensorSpec('s1', layer=0, r_sd=1.0, estimate_cal=False)])
        mu = float(f.predict_obs(f.sensors[0]).mean())
        f._last_rain = 0.0
        info = f.update({'s1': mu - 40.0})[0]
        assert not info.shift and not info.wetting

    def test_observations_are_assimilated_one_sensor_at_a_time_in_order(self):
        f = _enkf(sensors=[SensorSpec('a', layer=0), SensorSpec('b', layer=1)])
        infos = f.update({'b': 25.0, 'a': 25.0})
        assert [i.sensor_id for i in infos] == ['b', 'a']

    def test_reopen_calibration_unknown_sensor_is_a_noop(self):
        f = _enkf()
        before = f.X.copy()
        f.reopen_calibration('nope')
        assert np.array_equal(f.X, before)

    def test_reopen_calibration_b_only_keeps_a(self):
        f = _enkf()
        ia, ib = f.cal_idx['s1']
        a0 = f.X[:, ia].copy()
        f.reopen_calibration('s1', b_only=True)
        assert np.array_equal(f.X[:, ia], a0)
        f.reopen_calibration('s1')
        assert not np.array_equal(f.X[:, ia], a0)

    def test_inflate_water_raises_layers_up_to_and_including_the_sensor_layer_only(self):
        f = _enkf(seed=7)
        m = f.model
        b = [f.X[:, m.idx['theta%d' % k]].copy() for k in (1, 2, 3)]
        f.inflate_water(1, sd=0.02)
        a = [f.X[:, m.idx['theta%d' % k]] for k in (1, 2, 3)]
        assert a[0].mean() > b[0].mean() and a[1].mean() > b[1].mean()
        assert np.array_equal(a[2], b[2])


class TestEnKFReadersAndRunAhead:
    def test_mean_has_every_name_and_quantiles_are_ordered(self):
        f = _enkf()
        mu = f.mean()
        assert list(mu) == f.names
        q = f.quantiles('theta_fc')
        assert q[0] <= q[1] <= q[2]
        oq = f.obs_quantiles('s1')
        assert oq[0] <= oq[1] <= oq[2]

    def test_run_ahead_shape_and_filter_is_left_untouched(self):
        f = _enkf(n=16)
        X0, st = f.X.copy(), f.rng.bit_generator.state
        inputs = [{'rain_mm': 5.0, 'et0_mm': 4.0, 'dap': 20 + k} for k in range(4)]
        traj = f.run_ahead(inputs)
        assert traj.shape == (16, 4, f.model.n)
        assert np.array_equal(f.X, X0) and f.rng.bit_generator.state == st
        assert np.array_equal(traj, f.run_ahead(inputs))       # 같은 상태에서 다시 하면 같은 궤적

    def test_run_ahead_restores_state_even_when_a_step_fails(self):
        f = _enkf(n=8)
        X0 = f.X.copy()
        with pytest.raises(Exception):
            f.run_ahead([{'rain_mm': 5.0, 'et0_mm': 4.0}, {'rain_mm': 'bad'}])
        assert np.array_equal(f.X, X0)

    def test_dry_run_ahead_ends_drier_than_it_started(self):
        f = _enkf(n=16)
        traj = f.run_ahead([{'rain_mm': 0.0, 'et0_mm': 6.0, 'dap': 50}] * 10)
        j = f.model.idx['theta1']
        assert traj[:, -1, j].mean() < f.X[:, j].mean()


# ── 독립 참값 ─────────────────────────────────────────────────────────────────

class TestFieldSoilHydraulics:
    soil = FP.FieldSoil()

    def test_saturated_head_is_air_entry_and_conductivity_is_ks(self):
        assert self.soil.psi_mm(self.soil.theta_sat) == pytest.approx(-self.soil.psi_e_mm)
        assert self.soil.k_mm_s(self.soil.theta_sat) == pytest.approx(self.soil.ks_mm_s)

    def test_over_saturated_and_dry_inputs_are_clamped(self):
        assert self.soil.psi_mm(9.9) == self.soil.psi_mm(self.soil.theta_sat)
        assert self.soil.k_mm_s(0.0) == pytest.approx(self.soil.ks_mm_s * (1e-4) ** (2 * self.soil.b + 3))
        assert math.isfinite(self.soil.psi_mm(-1.0))

    def test_head_and_conductivity_are_monotone_in_water_content(self):
        th = np.linspace(0.02, 0.46, 30)
        psi = [self.soil.psi_mm(t) for t in th]
        k = [self.soil.k_mm_s(t) for t in th]
        assert psi == sorted(psi) and k == sorted(k)
        assert all(p < 0 for p in psi)

    def test_campbell_reference_value(self):
        # Campbell (1974): ψ = ψe (θ/θs)^-b. θ/θs = 0.5, b = 5 → ψ = -240·32 = -7680 mm
        assert self.soil.psi_mm(0.23) == pytest.approx(-240.0 * 32.0)
        # K = Ks (θ/θs)^(2b+3) = Ks · 0.5^13
        assert self.soil.k_mm_s(0.23) == pytest.approx(0.0020 * 0.5 ** 13)


class TestFieldPlant:
    def test_fewer_than_ten_layers_is_rejected(self):
        with pytest.raises(ValueError):
            FP.FieldPlant(n_layers=9)

    def test_layers_get_thicker_downward_and_sum_to_depth(self):
        dz = FP._layers(1.2, 16)
        assert sum(dz) == pytest.approx(1200.0)
        assert all(b == pytest.approx(a * 1.15) for a, b in zip(dz, dz[1:]))

    def test_initial_storage_and_midpoints(self):
        p = FP.FieldPlant(theta0=0.30)
        assert p.storage_mm() == pytest.approx(0.30 * 1200.0)
        assert p.mid[0] == pytest.approx(p.dz[0] / 2) and p.bottom_mm == pytest.approx(1200.0)
        assert p.check_balance() == 0.0

    def test_theta_at_averages_overlapping_layers_by_thickness(self):
        p = FP.FieldPlant(theta0=0.2)
        p.theta[0] = 0.4
        top = p.dz[0] / 1000.0
        assert p.theta_at(0.0, top) == pytest.approx(0.4)
        assert p.theta_at(0.0, 1.2) == pytest.approx(p.storage_mm() / 1200.0)
        assert p.theta_at(top, 1.2) == pytest.approx(0.2)
        assert math.isnan(p.theta_at(2.0, 3.0)) and math.isnan(p.theta_at(0.5, 0.5))

    def test_roots_sum_to_one_and_vanish_below_root_depth(self):
        p = FP.FieldPlant()
        r = p._roots()
        assert sum(r) == pytest.approx(1.0)
        assert all(r[i] > 0 for i in range(len(r)) if p.mid[i] < 450.0)
        assert all(r[i] == 0.0 for i in range(len(r)) if p.mid[i] >= 450.0)

    def test_shallow_root_crop_puts_all_roots_in_top_layers(self):
        p = FP.FieldPlant(crop=FP.FieldCrop(root_m=0.05))
        assert sum(p._roots()[:2]) == pytest.approx(1.0)

    def test_stress_is_one_when_wet_zero_at_wilting_and_linear_between(self):
        p = FP.FieldPlant()
        c = p.crop
        assert p._stress(0.46) == 1.0
        assert p._stress(0.02) == pytest.approx(0.0, abs=0.02)
        # θ 를 직접 골라 ψ 를 만들고 선형 식을 확인
        th = 0.46 * (0.0 + (-c.psi_stress_mm * 2 / 240.0)) ** (-1 / 5)
        psi = p.soil.psi_mm(th)
        expected = (psi - c.psi_wilt_mm) / (c.psi_stress_mm - c.psi_wilt_mm)
        assert p._stress(th) == pytest.approx(expected)
        assert 0 < expected < 1

    @pytest.mark.parametrize('rain,irr,et0', [(0.0, 0.0, 5.0), (30.0, 0.0, 3.0), (20.0, 15.0, 4.0),
                                              (150.0, 0.0, 1.0), (0.0, 12.0, 6.0)])
    def test_water_balance_closes_after_a_day(self, rain, irr, et0):
        p = FP.FieldPlant(theta0=0.28)
        p.step_day(rain, irr, et0)
        assert abs(p.check_balance()) < 1e-6

    def test_balance_closes_over_a_mixed_week_and_run_returns_daily_storage(self):
        p = FP.FieldPlant(theta0=0.25)
        days = [(0.0, 0.0, 5.0), (40.0, 0.0, 2.0), (0.0, 10.0, 6.0), (0.0, 0.0, 6.0), (5.0, 0.0, 4.0),
                (0.0, 0.0, 7.0), (0.0, 0.0, 7.0)]
        s = p.run(days)
        assert len(s) == 7 and s[-1] == pytest.approx(p.storage_mm())
        assert abs(p.check_balance()) < 1e-5

    def test_intense_rain_beyond_infiltration_capacity_runs_off(self):
        p = FP.FieldPlant(theta0=0.28)
        p.step_day(rain_mm=150.0, et0_mm=0.0)
        assert p.ledger['runoff'] > 50.0 and p.ledger['rain'] == pytest.approx(150.0)

    def test_gentle_rain_is_fully_absorbed(self):
        p = FP.FieldPlant(theta0=0.20)
        p.step_day(rain_mm=3.0, et0_mm=0.0)
        assert p.ledger['runoff'] == pytest.approx(0.0, abs=1e-9)

    def test_irrigation_is_booked_separately_from_rain(self):
        p = FP.FieldPlant(theta0=0.20)
        p.step_day(rain_mm=4.0, irr_mm=6.0, et0_mm=0.0)
        assert p.ledger['rain'] == pytest.approx(4.0) and p.ledger['irr'] == pytest.approx(6.0)

    def test_zero_length_event_brings_no_water(self):
        p = FP.FieldPlant(theta0=0.20)
        p.step_day(rain_mm=20.0, et0_mm=0.0, event_h=0.0)
        assert p.ledger['rain'] == 0.0 and p.ledger['runoff'] == 0.0

    def test_negative_inputs_are_ignored(self):
        p = FP.FieldPlant(theta0=0.20)
        p.step_day(rain_mm=-5.0, irr_mm=-1.0, et0_mm=-3.0)
        assert p.ledger['rain'] == 0.0 and p.ledger['evap'] == 0.0 and p.ledger['transp'] == 0.0

    def test_drought_dries_top_first_and_never_below_air_dry(self):
        p = FP.FieldPlant(theta0=0.25)
        for _ in range(40):
            p.step_day(0.0, 0.0, 7.0)
        assert p.theta[0] < p.theta[-1]
        assert min(p.theta) >= p.soil.theta_dry - 1e-9
        assert max(p.theta) <= p.soil.theta_sat + 1e-9

    def test_transpiration_slows_as_soil_dries(self):
        p = FP.FieldPlant(theta0=0.30)
        p.step_day(0.0, 0.0, 6.0)
        first = p.ledger['transp']
        for _ in range(60):
            p.step_day(0.0, 0.0, 6.0)
        before = p.ledger['transp']
        p.step_day(0.0, 0.0, 6.0)
        assert p.ledger['transp'] - before < first

    def test_free_drainage_at_bottom_is_non_negative_and_wetter_soil_drains_more(self):
        a, b = FP.FieldPlant(theta0=0.20), FP.FieldPlant(theta0=0.40)
        a.step_day(0.0, 0.0, 0.0)
        b.step_day(0.0, 0.0, 0.0)
        assert 0.0 <= a.ledger['drain'] < b.ledger['drain']

    def test_flux_sign_follows_head_gradient_dry_over_wet_pulls_water_up(self):
        p = FP.FieldPlant(theta0=0.40)
        p.theta[0] = 0.05                                   # 위가 아주 마름 — 모세관이 중력보다 센 구간
        q = p._fluxes()
        assert q[0] < 0.0 or q[0] < p.soil.k_mm_s(0.40)     # 중력 몫보다 작거나 위로
        assert len(q) == len(p.theta)

    def test_timestep_is_shrunk_when_fluxes_are_large(self):
        p = FP.FieldPlant(theta0=0.40)
        calm = [0.0] * len(p.theta)
        assert p._dt(calm, 0.0) == FP._DT_MAX_S
        wild = [1.0] * len(p.theta)
        wild[0] = 0.0
        assert p._dt(wild, 0.0) < FP._DT_MAX_S and p._dt(wild, 0.0) >= 1.0
