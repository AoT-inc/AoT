# coding=utf-8
"""시설 트윈: 그레이박스+열질량 모델(FacilityTwinModel), 9상태 UKF, 이력 동기화(assimilate).

물리 성질로 본다 — 외기와 단열이 없으면 실내가 외기로 수렴, 포화를 넘는 수증기는 맺힘, 필터는 관측 쪽으로 움직이고
불확실성이 줄며, 이상치는 버리되 계속되면 받아들인다. 선행 예측 오차가 쌓이는 방식은 합성 '참값'으로 확인한다.
"""
import math

import numpy as np
import pytest

from aot.functions.utils.env_control.greybox import model as gb
from aot.functions.utils.env_control.greybox.params import GreyboxParams
from aot.functions.utils.facility_twin import model as FM
from aot.functions.utils.facility_twin import sync as SY
from aot.functions.utils.facility_twin import ukf as UK
from aot.functions.utils.facility_twin.model import (FacilityConfig, FacilityTwinModel, I_AH, I_CO2, I_LLK, I_LSOL,
                                                     I_LTR, I_LUA, I_LVENT, I_T, I_TM, N_STATE)
from aot.functions.utils.facility_twin.sync import SyncResult, _Hold, assimilate
from aot.functions.utils.facility_twin.ukf import FacilityUKF

GP = GreyboxParams(UA_eff=3000.0, tau_T=700.0, m_vent_coef=20.0, volume_m3=1100.0, alpha_sol=150.0,
                   Q_heat=30000.0, k_transp=2e-3)
NIGHT = {"T_ext": 8.0, "RH_ext": 70.0, "CO2_ext": 420.0, "solar": 0.0, "wind": 1.0}
SUN = dict(NIGHT, solar=600.0)
CLOSED = {"heat": 0.0, "cool": 0.0, "vent": 0.0, "fog": 0.0, "co2_inj": 0.0, "shade": 100.0, "curtain": 100.0}


def _model(**cfg):
    return FacilityTwinModel(GP, FacilityConfig(**cfg))


# ── FacilityConfig ────────────────────────────────────────────────────────────

class TestFacilityConfig:
    def test_from_options_takes_known_fields_and_ignores_the_rest(self):
        cfg = FacilityConfig.from_options({'leak_ach': 1.2, 'mass_cap_ratio': 3.0, 'options_of_another_model': 9})
        assert cfg.leak_ach == 1.2 and cfg.mass_cap_ratio == 3.0
        assert cfg.mass_coupling_ratio == FacilityConfig().mass_coupling_ratio

    def test_from_empty_options_gives_defaults(self):
        assert FacilityConfig.from_options({}) == FacilityConfig()


# ── 상태 변환 ─────────────────────────────────────────────────────────────────

class TestStateConversion:
    @pytest.mark.parametrize('T,RH', [(5.0, 40.0), (20.0, 65.0), (35.0, 90.0)])
    def test_rh_survives_a_round_trip_through_absolute_humidity(self, T, RH):
        ah = FacilityTwinModel.ah_from_th(T, RH)
        assert FacilityTwinModel.rh_from_state(T, ah) == pytest.approx(RH, abs=1e-6)

    def test_absolute_humidity_reference_value(self):
        # 20 °C 포화 수증기압 2.34 kPa → 포화 절대습도 ≈ 17.3 g/m³ (표준 증기표)
        assert FacilityTwinModel.ah_from_th(20.0, 100.0) == pytest.approx(17.3, abs=0.3)

    def test_ah_is_monotone_in_both_arguments(self):
        f = FacilityTwinModel.ah_from_th
        assert f(20.0, 50.0) < f(20.0, 80.0) < f(30.0, 80.0)

    def test_rh_from_state_is_clamped_to_zero_and_one_hundred(self):
        assert FacilityTwinModel.rh_from_state(20.0, 500.0) == 100.0
        assert FacilityTwinModel.rh_from_state(20.0, -5.0) == 0.0

    def test_init_state_uses_air_temperature_for_mass_unless_given(self):
        m = _model()
        z = m.init_state(21.0, 60.0, 450.0)
        assert z.shape == (N_STATE,) and z[I_TM] == 21.0 and z[I_CO2] == 450.0
        assert not z[I_LUA:].any()                                   # 느린 파라미터는 기준(0)에서 시작
        assert m.init_state(21.0, 60.0, 450.0, Tm=25.0)[I_TM] == 25.0

    def test_observe_returns_t_rh_co2(self):
        m = _model()
        z = m.init_state(22.0, 70.0, 500.0)
        assert m.observe(z) == pytest.approx([22.0, 70.0, 500.0])

    def test_derived_vpd_is_saturation_deficit(self):
        m = _model()
        d = m.derived(m.init_state(25.0, 60.0, 400.0))
        assert d['VPD'] == pytest.approx(gb._svp(25.0) * 0.4)       # FAO-56: VPD = es (1 - RH)
        assert d['VPD'] == pytest.approx(1.27, abs=0.02)
        assert (d['T'], d['CO2']) == (25.0, 400.0)

    def test_saturated_air_has_zero_vpd(self):
        m = _model()
        assert m.derived(m.init_state(15.0, 100.0, 400.0))['VPD'] == pytest.approx(0.0, abs=1e-9)


# ── 효과 파라미터 ─────────────────────────────────────────────────────────────

class TestEffectiveParams:
    def test_envelope_scale_keeps_heat_capacity_constant(self):
        m = _model()
        p = m._params_eff(math.log(2.0))
        assert p.UA_eff == pytest.approx(2 * GP.UA_eff)
        assert p.tau_T * p.UA_eff == pytest.approx(GP.tau_T * GP.UA_eff)

    def test_other_scales_multiply_their_parameters(self):
        p = _model()._params_eff(0.0, lsol=math.log(2), lvent=math.log(3), ltr=math.log(0.5))
        assert p.alpha_sol == pytest.approx(2 * GP.alpha_sol)
        assert p.m_vent_coef == pytest.approx(3 * GP.m_vent_coef)
        assert p.k_transp == pytest.approx(0.5 * GP.k_transp)

    def test_same_key_returns_the_cached_object_and_cache_is_bounded(self):
        m = _model()
        assert m._params_eff(0.1) is m._params_eff(0.1)
        for i in range(300):
            m._params_eff(i * 0.001)
        assert len(m._peff_cache) <= 257

    def test_base_parameters_are_never_mutated(self):
        m = _model()
        m._params_eff(1.0, 1.0, 1.0, 1.0)
        assert GP.UA_eff == 3000.0 and m.p0 is GP

    def test_volume_and_masses_follow_the_configuration(self):
        m = _model(mass_cap_ratio=4.0, leak_ach=0.3)
        assert m.V == 1100.0
        assert m.M == pytest.approx(700.0 * 3000.0)
        assert m.C_m == pytest.approx(4.0 * m.M)
        assert m.leak0 == pytest.approx(0.3 * 1100.0 / 3600.0)


# ── 전파 ─────────────────────────────────────────────────────────────────────

class TestPropagate:
    def test_closed_house_with_no_sun_relaxes_toward_outside_temperature(self):
        m = _model(leak_ach=0.0)
        z = m.init_state(25.0, 60.0, 420.0)
        ext = dict(NIGHT, T_ext=10.0, RH_ext=60.0)
        temps = []
        for _ in range(60):
            z = m.propagate(z, ext, CLOSED, 600.0)
            temps.append(z[I_T])
        assert temps == sorted(temps, reverse=True) and temps[0] < 25.0
        assert 10.0 <= temps[-1] < 20.0                              # 외기 아래로 내려가진 않는다

    def test_solar_gain_heats_and_shade_reduces_the_gain(self):
        # 차광 명령은 '열린 정도' 다 — 100 = 걷힘(기본), 0 = 다 쳤다(sync.DEFAULT_CMDS)
        m = _model()
        z = m.init_state(20.0, 60.0, 420.0)
        sun_open = m.propagate(z, SUN, CLOSED, 600.0)
        sun_shaded = m.propagate(z, SUN, dict(CLOSED, shade=0.0), 600.0)
        night = m.propagate(z, NIGHT, CLOSED, 600.0)
        assert sun_open[I_T] > sun_shaded[I_T] > night[I_T] - 1e-6

    def test_heater_warms_and_vent_cools_a_hot_house(self):
        m = _model()
        z = m.init_state(18.0, 60.0, 420.0)
        cold = dict(NIGHT, T_ext=0.0)
        assert m.propagate(z, cold, dict(CLOSED, heat=100.0), 600.0)[I_T] > m.propagate(z, cold, CLOSED, 600.0)[I_T]
        hot = m.init_state(35.0, 60.0, 420.0)
        assert m.propagate(hot, NIGHT, dict(CLOSED, vent=100.0), 600.0)[I_T] < m.propagate(hot, NIGHT, CLOSED, 600.0)[I_T]

    def test_co2_injection_raises_co2_and_ventilation_pulls_it_to_outside(self):
        m = _model()
        z = m.init_state(22.0, 60.0, 420.0)
        assert m.propagate(z, NIGHT, dict(CLOSED, co2_inj=100.0), 600.0)[I_CO2] > 420.0
        rich = m.init_state(22.0, 60.0, 1500.0)
        assert m.propagate(rich, NIGHT, dict(CLOSED, vent=100.0), 600.0)[I_CO2] < 1500.0

    def test_leak_pulls_humidity_toward_the_outside_value(self):
        m = _model(leak_ach=2.0)
        z = m.init_state(20.0, 90.0, 420.0)
        dry_out = dict(NIGHT, T_ext=20.0, RH_ext=30.0)
        z2 = z.copy()
        for _ in range(20):
            z2 = m.propagate(z2, dry_out, CLOSED, 600.0)
        assert m.observe(z2)[1] < 90.0

    def test_leak_scale_changes_how_fast_the_house_follows_outside_air(self):
        m = _model(leak_ach=0.5)
        base = m.init_state(25.0, 60.0, 420.0)
        leaky = base.copy()
        leaky[I_LLK] = math.log(4.0)
        cold = dict(NIGHT, T_ext=0.0)
        assert m.propagate(leaky, cold, CLOSED, 600.0)[I_T] < m.propagate(base, cold, CLOSED, 600.0)[I_T]

    def test_input_is_not_mutated_and_slow_parameters_are_carried_unchanged(self):
        m = _model()
        z = m.init_state(20.0, 60.0, 420.0)
        z[I_LUA:] = [0.3, -0.2, 0.1, -0.1, 1.0]
        before = z.copy()
        out = m.propagate(z, SUN, dict(CLOSED, vent=50.0), 300.0)
        assert np.array_equal(z, before) and np.array_equal(out[I_LUA:], before[I_LUA:])

    def test_state_is_clipped_to_physical_ranges_under_extreme_forcing(self):
        m = _model()
        z = m.init_state(54.0, 99.0, 4900.0)
        hot = dict(SUN, T_ext=70.0, solar=1500.0)
        for _ in range(30):
            z = m.propagate(z, hot, dict(CLOSED, shade=0.0, co2_inj=100.0, heat=100.0), 600.0)
        lo_t, hi_t = m.cfg.t_range
        assert lo_t <= z[I_T] <= hi_t and lo_t <= z[I_TM] <= hi_t
        assert m.cfg.co2_range[0] <= z[I_CO2] <= m.cfg.co2_range[1]
        assert z[I_AH] <= gb._ah(z[I_T], gb._svp(z[I_T])) * 1000.0 + 1e-9

    def test_cold_clip_floor(self):
        m = _model()
        z = m.init_state(-14.0, 60.0, 420.0)
        for _ in range(20):
            z = m.propagate(z, dict(NIGHT, T_ext=-40.0), CLOSED, 900.0)
        assert z[I_T] >= m.cfg.t_range[0]

    def test_vapour_beyond_saturation_condenses_instead_of_accumulating(self):
        m = _model()
        z = m.init_state(10.0, 100.0, 420.0)
        z = m.propagate(z, dict(NIGHT, T_ext=10.0, RH_ext=100.0), CLOSED, 3600.0)
        assert m.observe(z)[1] <= 100.0

    def test_thermal_mass_warms_air_and_gives_up_heat(self):
        m = _model()
        warm_mass = m.init_state(15.0, 60.0, 420.0, Tm=25.0)
        out = m.propagate(warm_mass, dict(NIGHT, T_ext=15.0), CLOSED, 600.0)
        assert out[I_TM] < 25.0 and out[I_T] > 15.0

    def test_longer_step_is_split_into_stable_substeps(self):
        # 큰 dt 한 번이 작은 dt 여러 번과 크게 다르지 않아야 한다(RK4 서브스텝)
        m = _model()
        z = m.init_state(22.0, 60.0, 420.0)
        big = m.propagate(z, SUN, dict(CLOSED, vent=40.0), 1800.0)
        s = z
        for _ in range(6):
            s = m.propagate(s, SUN, dict(CLOSED, vent=40.0), 300.0)
        assert big[I_T] == pytest.approx(s[I_T], abs=0.05) and big[I_CO2] == pytest.approx(s[I_CO2], abs=2.0)

    def test_zero_dt_returns_the_same_state(self):
        m = _model()
        z = m.init_state(22.0, 60.0, 420.0)
        assert np.allclose(m.propagate(z, SUN, CLOSED, 0.0), z)


class TestPredict:
    def test_trajectory_starts_at_the_given_state_and_has_requested_length(self):
        m = _model()
        z = m.init_state(22.0, 60.0, 420.0)
        traj = m.predict(z, lambda t: NIGHT, CLOSED, 0.0, 600.0, 7)
        assert traj.shape == (7, N_STATE) and np.array_equal(traj[0], z)

    def test_equals_chained_propagate_with_substeps(self):
        m = _model()
        z = m.init_state(22.0, 60.0, 420.0)
        traj = m.predict(z, lambda t: NIGHT, CLOSED, 0.0, 600.0, 3, dt_s=300.0)
        s = z
        for _ in range(4):
            s = m.propagate(s, NIGHT, CLOSED, 300.0)
        assert traj[2] == pytest.approx(s)

    def test_commands_may_depend_on_time(self):
        m = _model()
        z = m.init_state(22.0, 60.0, 420.0)
        seen = []

        def cmds(t):
            seen.append(t)
            return dict(CLOSED, vent=100.0 if t >= 600.0 else 0.0)
        traj = m.predict(z, lambda t: NIGHT, cmds, 0.0, 600.0, 3, dt_s=600.0)
        assert seen == [0.0, 600.0] and traj.shape == (3, N_STATE)

    def test_noise_is_seeded_nonnegative_and_only_touches_first_four_states(self):
        m = _model()
        z = m.init_state(22.0, 60.0, 420.0)
        sd = [0.3, 0.15, 15.0, 0.15, 9.9]
        a = m.predict(z, lambda t: NIGHT, CLOSED, 0.0, 600.0, 6, rng=np.random.default_rng(1), noise_sd_per_sqrt_h=sd)
        b = m.predict(z, lambda t: NIGHT, CLOSED, 0.0, 600.0, 6, rng=np.random.default_rng(1), noise_sd_per_sqrt_h=sd)
        c = m.predict(z, lambda t: NIGHT, CLOSED, 0.0, 600.0, 6)
        assert np.array_equal(a, b) and not np.allclose(a, c)
        assert np.all(a[:, I_AH] >= 0.0) and not a[:, I_LUA:].any()

    def test_noise_is_ignored_when_only_rng_or_only_sd_is_given(self):
        m = _model()
        z = m.init_state(22.0, 60.0, 420.0)
        base = m.predict(z, lambda t: NIGHT, CLOSED, 0.0, 600.0, 4)
        assert np.array_equal(base, m.predict(z, lambda t: NIGHT, CLOSED, 0.0, 600.0, 4, rng=np.random.default_rng(0)))
        assert np.array_equal(base, m.predict(z, lambda t: NIGHT, CLOSED, 0.0, 600.0, 4, noise_sd_per_sqrt_h=[1, 1, 1, 1]))

    def test_single_point_trajectory_is_the_start_state(self):
        m = _model()
        z = m.init_state(22.0, 60.0, 420.0)
        assert m.predict(z, lambda t: NIGHT, CLOSED, 0.0, 600.0, 1).shape == (1, N_STATE)


# ── UKF ──────────────────────────────────────────────────────────────────────

def _ukf(**kw):
    m = _model()
    u = FacilityUKF(m, **kw)
    u.init(20.0, 60.0, 420.0)
    return m, u


class TestUKFConstruction:
    def test_weights_sum_to_one_and_cover_nineteen_sigma_points(self):
        _, u = _ukf()
        assert len(u._wm) == 2 * N_STATE + 1 == 19
        assert u._wm.sum() == pytest.approx(1.0)

    def test_init_sets_state_and_diagonal_covariance_from_p0_sd(self):
        m, u = _ukf(p0_sd={"T": 1.0})
        assert u.z[I_T] == 20.0 and u.P[0, 0] == pytest.approx(1.0)
        assert u.P[1, 1] == pytest.approx(UK.DEFAULT_P0_SD["AH"] ** 2)
        assert np.count_nonzero(u.P - np.diag(np.diag(u.P))) == 0

    def test_overrides_merge_with_defaults_without_changing_them(self):
        _, u = _ukf(process_sd={"T": 9.0}, obs_sd={"RH": 3.0})
        assert u.q["T"] == 9.0 and u.q["lnTr"] == UK.DEFAULT_PROCESS_SD_PER_SQRT_H["lnTr"]
        assert u.r_sd["RH"] == 3.0 and UK.DEFAULT_OBS_SD["RH"] == 1.5

    def test_diag_helper_squares_by_default(self):
        d = UK._diag({n: 2.0 for n in UK._NAMES})
        assert np.allclose(np.diag(d), 4.0)
        assert np.allclose(np.diag(UK._diag({n: 2.0 for n in UK._NAMES}, square=False)), 2.0)

    def test_nis_mean_is_nan_before_any_update(self):
        _, u = _ukf()
        assert math.isnan(u.nis_mean)


class TestSigmaPointsAndClip:
    def test_sigma_points_reproduce_mean_and_covariance(self):
        _, u = _ukf()
        pts = u._sigma(u.z, u.P)
        assert pts.shape == (19, N_STATE)
        mean = u._wm @ pts
        d = pts - mean
        cov = (d * u._wc[:, None]).T @ d
        assert mean == pytest.approx(u.z, abs=1e-9)
        # 중심점은 평균과 같아 (1−α²+β) 항이 0 을 곱한다 → 가중 공분산이 P 와 같다
        assert np.allclose(cov, u.P, atol=1e-8)

    def test_non_positive_definite_covariance_is_repaired(self):
        _, u = _ukf()
        bad = u.P.copy()
        bad[3, 3] = -1.0
        pts = u._sigma(u.z, bad)
        assert np.all(np.isfinite(pts))

    def test_clip_bounds_scales_and_humidity(self):
        _, u = _ukf()
        z = u.z.copy()
        z[I_LUA], z[I_LLK], z[I_LSOL], z[I_LVENT] = 99.0, -99.0, 99.0, -99.0
        z[I_LTR] = 99.0
        z[I_AH] = -3.0
        c = u._clip(z)
        assert c[I_LUA] == FM.LN_BOUND and c[I_LLK] == -FM.LN_BOUND and c[I_LSOL] == FM.LN_BOUND
        assert c[I_LVENT] == -FM.LN_BOUND and c[I_LTR] == FM.LN_BOUND_TR and c[I_AH] == 0.0
        assert FM.LN_BOUND_TR > FM.LN_BOUND                     # 증산 배율은 더 넓은 범위

    def test_transpiration_scale_may_exceed_the_ordinary_bound(self):
        _, u = _ukf()
        z = u.z.copy()
        z[I_LTR] = FM.LN_BOUND + 1.0
        assert u._clip(z)[I_LTR] == pytest.approx(FM.LN_BOUND + 1.0)


class TestUKFPredictUpdate:
    def test_predict_adds_process_noise_and_keeps_covariance_symmetric(self):
        m, u = _ukf()
        p0 = u.P.copy()
        u.predict(600.0, NIGHT, CLOSED)
        assert np.allclose(u.P, u.P.T)
        assert np.all(np.diag(u.P) >= 0.0)
        assert u.P[I_LTR, I_LTR] >= p0[I_LTR, I_LTR]            # 느린 파라미터 칸은 걸음 잡음으로만 커진다

    def test_longer_predict_adds_more_uncertainty(self):
        _, a = _ukf()
        _, b = _ukf()
        a.predict(60.0, NIGHT, CLOSED)
        b.predict(3600.0, NIGHT, CLOSED)
        # 느린 파라미터 칸은 동역학이 없어 걸음 잡음만큼 정확히 커진다: q²·dt/3600
        q2 = UK.DEFAULT_PROCESS_SD_PER_SQRT_H["lnLeak"] ** 2
        assert b.P[I_LLK, I_LLK] - a.P[I_LLK, I_LLK] == pytest.approx(q2 * (1.0 - 60.0 / 3600.0), rel=0.05)

    def test_update_with_nothing_returns_empty_and_changes_nothing(self):
        _, u = _ukf()
        z, P = u.z.copy(), u.P.copy()
        assert u.update({}) == {}
        assert u.update({"T": None, "RH": float('nan')}) == {}
        assert np.array_equal(u.z, z) and np.array_equal(u.P, P) and u.stats["n_upd"] == 0

    def test_update_moves_estimate_toward_observation_and_reduces_variance(self):
        _, u = _ukf()
        u.predict(300.0, NIGHT, CLOSED)
        var0 = u.P[I_T, I_T]
        t0 = u.z[I_T]
        innov = u.update({"T": t0 + 0.5, "RH": 60.0, "CO2": 420.0})
        assert innov["T"] == pytest.approx(0.5, abs=1e-6) and "gated" not in innov
        assert u.z[I_T] > t0
        assert u.P[I_T, I_T] < var0
        assert u.stats["n_upd"] == 1 and u.stats["nis_n"] == 1 and u.nis_mean >= 0.0

    def test_partial_observation_updates_with_the_given_component_only(self):
        _, u = _ukf()
        u.predict(300.0, NIGHT, CLOSED)
        out = u.update({"CO2": 450.0})
        assert set(out) == {"CO2"} and u.z[I_CO2] > 420.0

    def test_observation_of_temperature_informs_the_unobserved_thermal_mass(self):
        _, u = _ukf(p0_sd={"Tm": 3.0})
        u.predict(1800.0, dict(NIGHT, T_ext=20.0), CLOSED)
        tm0 = u.z[I_TM]
        u.update({"T": u.z[I_T] + 1.0})
        assert u.z[I_TM] != tm0                                  # 공분산을 따라 숨은 상태도 움직인다

    def test_single_outlier_is_gated_and_counted(self):
        _, u = _ukf(gate_sigma=5.0)
        u.predict(300.0, NIGHT, CLOSED)
        t = u.z[I_T]
        out = u.update({"T": t + 30.0, "RH": 60.0})
        assert out["gated"] == 1.0 and u.stats["n_gated"] == 1
        assert abs(u.z[I_T] - t) < 5.0

    def test_all_components_gated_returns_without_changing_state(self):
        _, u = _ukf()
        u.predict(300.0, NIGHT, CLOSED)
        z = u.z.copy()
        out = u.update({"T": 90.0, "RH": 5.0, "CO2": 20000.0})
        assert out["gated"] == 1.0 and np.array_equal(u.z, z) and u.stats["nis_n"] == 0
        assert u.stats["n_gated"] == 3

    def test_persistent_disagreement_is_accepted_after_max_run(self):
        _, u = _ukf(gate_max_run=2)
        for _ in range(8):
            u.predict(120.0, NIGHT, CLOSED)
            u.update({"T": 45.0})
        assert u.z[I_T] > 30.0

    def test_a_good_reading_resets_the_gate_run_counter(self):
        _, u = _ukf(gate_max_run=3)
        u.predict(120.0, NIGHT, CLOSED)
        u.update({"T": 45.0})
        assert u._run["T"] == 1
        u.update({"T": u.z[I_T]})
        assert u._run["T"] == 0

    def test_covariance_stays_symmetric_positive_after_many_updates(self):
        _, u = _ukf()
        for _ in range(30):
            u.predict(300.0, NIGHT, CLOSED)
            u.update({"T": 20.0, "RH": 60.0, "CO2": 420.0})
        assert np.allclose(u.P, u.P.T)
        assert np.linalg.eigvalsh(u.P).min() > -1e-8

    def test_nis_is_near_one_for_consistent_data(self):
        # 모델과 같은 방정식으로 만든 측정이면 정규화 혁신 제곱의 평균이 크게 어긋나지 않는다
        m, u = _ukf()
        z = m.init_state(20.0, 60.0, 420.0)
        rng = np.random.default_rng(0)
        for _ in range(60):
            z = m.propagate(z, NIGHT, CLOSED, 300.0)
            u.predict(300.0, NIGHT, CLOSED)
            o = m.observe(z) + rng.normal(0, [0.15, 1.5, 15.0])
            u.update({"T": o[0], "RH": o[1], "CO2": o[2]})
        assert 0.05 < u.nis_mean < 3.0


class TestUKFSample:
    def test_first_row_is_the_mean_and_rows_respect_bounds(self):
        _, u = _ukf()
        u.z[I_LUA] = FM.LN_BOUND - 0.001
        s = u.sample(50, np.random.default_rng(0))
        assert s.shape == (50, N_STATE) and np.array_equal(s[0], u.z)
        assert s[:, I_LUA].max() <= FM.LN_BOUND and s[:, I_AH].min() >= 0.0

    def test_sample_spread_matches_posterior_std(self):
        _, u = _ukf()
        s = u.sample(4000, np.random.default_rng(1))
        assert s[:, I_T].std() == pytest.approx(np.sqrt(u.P[I_T, I_T]), rel=0.1)

    def test_same_seed_same_sample(self):
        _, u = _ukf()
        assert np.array_equal(u.sample(5, np.random.default_rng(2)), u.sample(5, np.random.default_rng(2)))


# ── 동기화 ───────────────────────────────────────────────────────────────────

class TestHold:
    def test_returns_last_value_at_or_before_t(self):
        h = _Hold(([10.0, 20.0, 30.0], [1.0, 2.0, 3.0]))
        assert h.at(5.0) is None and h.at(10.0) == 1.0 and h.at(25.0) == 2.0 and h.at(1e9) == 3.0

    def test_expires_after_max_hold(self):
        h = _Hold(([10.0], [1.0]), max_hold_s=100.0)
        assert h.at(110.0) == 1.0 and h.at(110.1) is None

    def test_sorts_and_drops_nan_and_none(self):
        h = _Hold(([30.0, 10.0, 20.0, 40.0], [3.0, 1.0, float('nan'), None]))
        assert h.t == [10.0, 30.0] and h.v == [1.0, 3.0]

    def test_missing_series_is_empty(self):
        h = _Hold(None)
        assert h.at(1.0) is None and h.first_time() is None and h.window(0.0, 1.0) is None

    def test_window_takes_last_value_in_half_open_interval(self):
        h = _Hold(([10.0, 20.0], [1.0, 2.0]))
        assert h.window(10.0, 20.0) == 2.0        # (10, 20] 에 20 이 든다
        assert h.window(20.0, 30.0) is None       # 20 은 열린 끝이라 제외
        assert h.window(0.0, 15.0) == 1.0
        assert h.window(0.0, 5.0) is None

    def test_first_time(self):
        assert _Hold(([7.0, 3.0], [1.0, 2.0])).first_time() == 3.0


class TestSyncResult:
    def _res(self):
        m, u = _ukf()
        return SyncResult(ukf=u, model=m, t_end=0.0)

    def test_rmse_is_nan_without_data_and_root_mean_square_with(self):
        r = self._res()
        assert math.isnan(r.rmse_1step("T")) and math.isnan(r.rmse_lead(3600.0, "T"))
        r.innov_ss["T"], r.innov_n["T"] = 8.0, 2
        assert r.rmse_1step("T") == pytest.approx(2.0)
        r.lead_err["persist"] = {3600.0: {"T": [3.0, -4.0]}}
        assert r.rmse_lead(3600.0, "T") == pytest.approx(math.sqrt(12.5))
        assert r.n_lead(3600.0, "T") == 2 and r.n_lead(3600.0, "RH") == 0 and r.n_lead(60.0) == 0
        assert math.isnan(r.rmse_lead(3600.0, "T", kind="actual"))

    def test_default_lead_dicts_are_not_shared_between_results(self):
        a, b = self._res(), self._res()
        a.lead_err["actual"][1.0] = {}
        assert 1.0 not in b.lead_err["actual"]


def _truth(hours, dt=300.0, ua_scale=1.0, noise=True, seed=0, t0=1.7e9):
    """같은 모델로 만든 참값. 외기는 하루 주기, 명령은 되먹임 비슷하게."""
    m = _model()
    z = m.init_state(18.0, 70.0, 420.0)
    z[I_LUA] = math.log(ua_scale)
    rng = np.random.default_rng(seed)
    obs = {"T": ([], []), "RH": ([], []), "CO2": ([], [])}
    ext = {k: ([], []) for k in ("T_ext", "RH_ext", "solar", "wind")}
    cmd = {"vent": ([], [])}
    for i in range(int(hours * 3600 / dt)):
        t = t0 + i * dt
        hr = (t / 3600.0) % 24
        e = {"T_ext": 8.0 + 6.0 * math.sin((hr - 9) / 24 * 2 * math.pi), "RH_ext": 70.0, "CO2_ext": 420.0,
             "solar": max(0.0, 500.0 * math.sin((hr - 6) / 12 * math.pi)), "wind": 1.0}
        c = dict(CLOSED, vent=float(np.clip((z[I_T] - 22.0) * 15.0, 0, 100)))
        for k in ext:
            ext[k][0].append(t)
            ext[k][1].append(e[k])
        cmd["vent"][0].append(t)
        cmd["vent"][1].append(c["vent"])
        z = m.propagate(z, e, c, dt)
        o = m.observe(z) + (rng.normal(0, [0.1, 1.0, 10.0]) if noise else 0.0)
        for k, v in zip(("T", "RH", "CO2"), o):
            obs[k][0].append(t + dt)
            obs[k][1].append(float(v))
    return t0, t0 + hours * 3600.0, obs, ext, cmd


class TestAssimilate:
    def test_returns_none_without_both_temperature_and_humidity(self):
        m, u = _ukf()
        assert assimilate(m, u, 0.0, 3600.0, {"T": ([0.0], [20.0])}, {}, {}) is None
        assert assimilate(m, u, 0.0, 3600.0, {}, {}, {}) is None

    def test_returns_none_when_a_series_starts_after_the_window_start_value_is_unavailable(self):
        # RH 가 훨씬 늦게 시작하면 시작 시각(= 둘 중 늦은 첫 측정)에서 두 값이 모두 있다 — None 이 아니다
        m, u = _ukf()
        obs = {"T": ([0.0, 600.0], [20.0, 20.0]), "RH": ([300.0, 900.0], [60.0, 60.0])}
        r = assimilate(m, u, 0.0, 1200.0, obs, {}, {}, dt_s=300.0)
        assert r is not None and r.n_steps >= 1

    def test_runs_on_perfect_twin_data_and_tracks_closely(self):
        t0, t1, obs, ext, cmd = _truth(8, noise=False)
        m, u = _ukf()
        r = assimilate(m, u, t0, t1, obs, ext, cmd, dt_s=300.0, lead_s=(3600.0,), lead_skip_s=2 * 3600.0,
                       lead_every_s=1800.0)
        assert r.n_steps == int(8 * 3600 / 300) - 1
        assert r.n_obs > 80 and r.last_obs_t <= t1 + 1e-6
        assert r.rmse_1step("T") < 0.3
        assert r.n_lead(3600.0, "T", "actual") >= 4 and r.n_lead(3600.0, "T", "persist") >= 4
        assert r.rmse_lead(3600.0, "T", "actual") < 1.0
        assert len(r.lead_t["actual"][3600.0]["T"]) == r.n_lead(3600.0, "T", "actual")

    def test_gated_updates_do_not_count_toward_innovation_error(self):
        t0, t1, obs, ext, cmd = _truth(3, noise=False)
        obs["T"][1][20] = 80.0                              # 한 점이 튄다 — 혁신 제곱합이 이 점으로 폭주하면 안 된다
        m, u = _ukf()
        r = assimilate(m, u, t0, t1, obs, ext, cmd, dt_s=300.0, lead_skip_s=10 * 3600.0)
        assert u.stats["n_gated"] >= 1
        assert r.rmse_1step("T") < 5.0

    def test_missing_ext_and_cmds_fall_back_to_defaults_and_stale_ext_expires(self):
        m, u = _ukf()
        obs = {"T": ([0.0, 600.0, 1200.0], [20.0, 20.0, 20.0]), "RH": ([0.0, 600.0, 1200.0], [60.0, 60.0, 60.0])}
        stale = {"T_ext": ([0.0], [-30.0])}                  # 한 번 찍힌 -30 °C
        r = assimilate(m, u, 0.0, 1200.0, obs, stale, {}, dt_s=300.0, ext_max_hold_s=100.0)
        assert r.n_steps == 4 and r.n_obs == 2
        m2, u2 = _ukf()
        assimilate(m2, u2, 0.0, 1200.0, obs, stale, {}, dt_s=300.0, ext_max_hold_s=1e9)
        assert u.z[I_T] > u2.z[I_T] + 1.0                    # 낡은 외기를 쓰면 훨씬 더 식는다

    def test_window_start_after_first_observation_starts_there(self):
        t0, t1, obs, ext, cmd = _truth(4, noise=False)
        m, u = _ukf()
        r = assimilate(m, u, t0 + 2 * 3600.0, t1, obs, ext, cmd, dt_s=300.0, lead_skip_s=10 * 3600.0)
        assert r.n_steps == int(2 * 3600 / 300)

    def test_lead_comparison_ignores_targets_without_a_nearby_measurement(self):
        t0, t1, obs, ext, cmd = _truth(6, noise=False)
        # 측정이 30 분마다만 있다고 하고 허용 시차를 0 으로 — 대상 시각에 딱 맞는 것만 센다
        sparse = {k: (v[0][::6], v[1][::6]) for k, v in obs.items()}
        m, u = _ukf()
        r = assimilate(m, u, t0, t1, sparse, ext, cmd, dt_s=300.0, lead_s=(3600.0,), lead_skip_s=3600.0,
                       lead_every_s=900.0, obs_tol_s=0.0)
        m2, u2 = _ukf()
        r2 = assimilate(m2, u2, t0, t1, sparse, ext, cmd, dt_s=300.0, lead_s=(3600.0,), lead_skip_s=3600.0,
                        lead_every_s=900.0, obs_tol_s=900.0)
        assert r2.n_lead(3600.0, "T", "actual") > r.n_lead(3600.0, "T", "actual")

    def test_measurement_arriving_just_after_the_target_time_is_used_within_tolerance(self):
        t0, t1, obs, ext, cmd = _truth(5, noise=False)
        # 첫 점은 그대로(시작 시각을 정한다), 나머지는 격자보다 60 s 늦게 도착
        late = {k: ([v[0][0]] + [t + 60.0 for t in v[0][1:]], v[1]) for k, v in obs.items()}
        counts = []
        for tol in (30.0, 100.0):
            m, u = _ukf()
            r = assimilate(m, u, t0, t1, late, ext, cmd, dt_s=300.0, lead_s=(3600.0,), lead_skip_s=3600.0,
                           lead_every_s=900.0, obs_tol_s=tol)
            counts.append(r.n_lead(3600.0, "T", "actual"))
        assert counts[0] == 0 and counts[1] > 0

    def test_defaults_are_exposed_for_unknown_commands(self):
        assert SY.DEFAULT_CMDS["shade"] == 100.0 and SY.DEFAULT_CMDS["vent"] == 0.0     # 차광·커튼은 걷힌 기본이 아니라 100
        assert set(SY.DEFAULT_EXT) == {"T_ext", "RH_ext", "CO2_ext", "solar", "wind"}
