# coding=utf-8
"""습공기·단위 변환 계산 시험 (psypy, psychro, geo.units).

기준값 출처:
 - ASHRAE Handbook Fundamentals 2009, Ch.1 Table 3 (포화 수증기압: 0 degC 0.6112 kPa,
   20 degC 2.339 kPa, 100 degC 101.418 kPa) 와 습공기 선도 (20 degC / 50 %RH / 101.325 kPa:
   W=0.00726, h=38.5 kJ/kg, v=0.840 m3/kg, WBT=13.8 degC).
 - FAO-56 psychrometric constant 0.0666 kPa/degC (해면).
"""
import importlib
import itertools
import math

import pytest

from aot.aot_flask.geo import units
from aot.utils import psychro as pc

ps = importlib.import_module('aot.utils.psypy')
P0 = 101325.0


def _pf(name):
    # 모듈 수준 이중 밑줄 함수 (클래스 밖이라 이름 변형 없음)
    return getattr(ps, name)


# ---------------------------------------------------------------- psypy
def test_psypy_saturation_pressure_matches_ashrae_table():
    assert _pf('__Pws')(273.15) == pytest.approx(611.2, rel=2e-3)
    assert _pf('__Pws')(293.15) == pytest.approx(2339.2, rel=2e-3)
    assert _pf('__Pws')(373.15) == pytest.approx(101418.0, rel=2e-3)


def test_psypy_returns_none_when_dry_bulb_outside_valid_range():
    assert _pf('__Pws')(273.0) is None
    assert _pf('__Pws')(474.0) is None
    assert _pf('__W_DBT_RH_P')(200.0, 0.5, P0) is None
    assert _pf('__H_DBT_W')(200.0, 0.01) is None
    assert _pf('__RH_DBT_W_P')(500.0, 0.01, P0) is None
    assert _pf('__V_DBT_W_P')(200.0, 0.01, P0) is None
    assert _pf('__W_DBT_H')(200.0, 50.0) is None
    assert _pf('__W_DBT_V_P')(200.0, 0.8, P0) is None
    assert _pf('__W_DBT_WBT_P')(200.0, 270.0, P0) is None
    assert _pf('__WBT_DBT_W_P')(200.0, 0.01, P0) is None


def test_psypy_dry_bulb_range_edges_are_inclusive():
    assert _pf('__valid_DBT')(ps.Min_DBT) is True
    assert _pf('__valid_DBT')(ps.Max_DBT) is True
    assert _pf('__valid_DBT')(ps.Min_DBT - 1e-9) is False


def test_psypy_dew_point_of_saturated_air_equals_dry_bulb():
    pws = _pf('__Pws')(293.15)
    assert _pf('__DPT_Pw')(pws) == pytest.approx(293.15, abs=0.1)


def test_psypy_state_reproduces_ashrae_chart_point_20c_50rh():
    dbt, h, rh, v, w, wbt = ps.state('DBT', 293.15, 'RH', 0.5, P0)
    assert dbt == 293.15 and rh == 0.5
    assert w == pytest.approx(0.00726, abs=5e-5)
    assert h == pytest.approx(38.5, abs=0.3)
    assert v == pytest.approx(0.840, abs=0.002)
    assert wbt - 273.15 == pytest.approx(13.8, abs=0.2)


def test_psypy_wet_bulb_never_exceeds_dry_bulb_and_equals_it_when_saturated():
    sat = ps.state('DBT', 293.15, 'RH', 1.0, P0)
    assert sat[5] == pytest.approx(293.15, abs=0.01)
    dry = ps.state('DBT', 293.15, 'RH', 0.1, P0)
    assert dry[5] < 293.15


def test_psypy_humidity_ratio_grows_with_relative_humidity():
    ws = [ps.state('DBT', 298.15, 'RH', r, P0)[4] for r in (0.2, 0.4, 0.6, 0.8)]
    assert ws == sorted(ws)


_PROPS = ['DBT', 'WBT', 'RH', 'W', 'V', 'H']
_IDX = {'DBT': 0, 'H': 1, 'RH': 2, 'V': 3, 'W': 4, 'WBT': 5}


@pytest.mark.parametrize('p1,p2', [
    ('DBT', 'WBT'), ('DBT', 'RH'), ('DBT', 'W'), ('DBT', 'V'), ('DBT', 'H'),
    ('WBT', 'RH'), ('WBT', 'W'), ('WBT', 'V'),
    ('RH', 'W'), ('RH', 'V'), ('RH', 'H'),
    ('W', 'V'), ('W', 'H'), ('V', 'H'),
])
def test_psypy_state_round_trips_any_property_pair_to_same_state(p1, p2):
    """한 상태의 두 성질만 알려줘도 같은 상태(DBT)가 복원돼야 한다."""
    ref = ps.state('DBT', 293.15, 'RH', 0.5, P0)
    got = ps.state(p1, ref[_IDX[p1]], p2, ref[_IDX[p2]], P0)
    assert got[0] == pytest.approx(ref[0], abs=0.05)
    assert got[4] == pytest.approx(ref[4], abs=2e-4)


def test_psypy_state_accepts_properties_in_either_order():
    a = ps.state('DBT', 293.15, 'RH', 0.5, P0)
    b = ps.state('RH', 0.5, 'DBT', 293.15, P0)
    assert a == b


def test_psypy_state_rejects_duplicate_or_unknown_property(capsys):
    assert ps.state('DBT', 1, 'DBT', 2, P0) is None
    assert 'independent' in capsys.readouterr().out
    assert ps.state('XYZ', 1, 'DBT', 2, P0) is None
    assert 'Valid property' in capsys.readouterr().out


def test_psypy_enthalpy_of_dry_air_is_sensible_heat_only():
    # 1.006 kJ/(kg K) * 20 K = 20.12 kJ/kg (ASHRAE eq.32 with W=0)
    assert _pf('__H_DBT_W')(293.15, 0.0) == pytest.approx(20.12, abs=1e-6)


# ---------------------------------------------------------------- psychro
def test_svp_matches_ashrae_within_magnus_accuracy():
    assert pc.svp(0.0) == pytest.approx(0.6112, rel=2e-3)
    assert pc.svp(20.0) == pytest.approx(2.339, rel=2e-3)
    assert pc.svp(100.0) == pytest.approx(101.418, rel=1.5e-2)  # Magnus 는 고온에서 약간 벗어난다


def test_svp_pa_is_thousand_times_kpa():
    assert pc.svp_pa(25.0) == pytest.approx(pc.svp(25.0) * 1000.0)


def test_svp_slope_matches_finite_difference():
    h = 1e-4
    num = (pc.svp(25 + h) - pc.svp(25 - h)) / (2 * h)
    assert pc.svp_slope(25.0) == pytest.approx(num, rel=1e-6)


def test_latent_heat_at_zero_and_20_celsius():
    assert pc.latent_heat(0.0) == pytest.approx(2501.0)
    # 실측 2453.6 kJ/kg (20 degC) — 선형식은 0.04 % 안쪽
    assert pc.latent_heat(20.0) == pytest.approx(2453.6, rel=2e-3)


def test_psychrometric_constant_matches_fao56_at_sea_level():
    assert pc.psychrometric_constant() == pytest.approx(0.0666, rel=1e-2)


def test_psychrometric_constant_drops_with_altitude():
    p1000 = pc.pressure_from_elevation(1000.0)
    assert pc.psychrometric_constant(p1000) < pc.psychrometric_constant()


def test_temperature_from_svp_inverts_svp():
    for t in (-10.0, 0.0, 15.0, 35.0):
        assert pc.temperature_from_svp(pc.svp(t)) == pytest.approx(t, abs=1e-9)


def test_temperature_from_svp_edge_cases():
    assert pc.temperature_from_svp(0.0) is None
    assert pc.temperature_from_svp(-1.0) is None
    assert pc.temperature_from_svp(None) is None
    assert pc.temperature_from_svp(1e9) == math.inf  # Magnus 점근선 밖


def test_pressure_from_elevation_standard_atmosphere():
    assert pc.pressure_from_elevation(None) == pc.P_STD_KPA
    assert pc.pressure_from_elevation(0) == pytest.approx(101.325)
    # 표준 대기 1000 m = 89.875 kPa (ISA)
    assert pc.pressure_from_elevation(1000) == pytest.approx(89.875, abs=0.01)
    assert pc.pressure_from_elevation(3000) < pc.pressure_from_elevation(1000)


def test_vapor_pressure_and_relative_humidity_are_clamped():
    assert pc.vapor_pressure(20, 150) == pytest.approx(pc.svp(20))
    assert pc.vapor_pressure(20, -5) == 0.0
    assert pc.relative_humidity(20, 100.0) == 100.0
    assert pc.relative_humidity(20, -1.0) == 0.0
    assert pc.relative_humidity(20, pc.svp(20) / 2) == pytest.approx(50.0)


def test_humidity_ratio_matches_ashrae_chart_and_inverts():
    e = pc.vapor_pressure(20, 50)
    w = pc.humidity_ratio(e)
    assert w == pytest.approx(0.00726, abs=5e-5)
    assert pc.vapor_pressure_from_ratio(w) == pytest.approx(e, rel=1e-9)
    assert pc.vapor_pressure_from_ratio(-1.0) == 0.0
    # 증기압이 기압을 넘어도 발산하지 않는다
    assert math.isfinite(pc.humidity_ratio(500.0))


def test_enthalpy_round_trips_through_temperature_from_enthalpy():
    w = 0.008
    h = pc.enthalpy(22.0, w)
    assert pc.temperature_from_enthalpy(h, w) == pytest.approx(22.0)
    assert pc.enthalpy(20.0, 0.00726) == pytest.approx(38.5, abs=0.2)


def test_dewpoint_of_20c_50rh_air_is_about_9_3c():
    # ASHRAE 선도: 20 degC / 50 % 의 이슬점 9.3 degC
    assert pc.dewpoint(pc.vapor_pressure(20, 50)) == pytest.approx(9.3, abs=0.2)
    assert pc.dewpoint(0.0) is None


def test_vpd_functions_zero_when_saturated_or_oversaturated():
    assert pc.vpd(20, pc.svp(20)) == 0.0
    assert pc.vpd(20, pc.svp(20) + 1) == 0.0
    assert pc.vpd(20, 0.0) == pytest.approx(pc.svp(20))
    assert pc.vpd_from_rh(25, 100) == 0.0
    assert pc.vpd_from_rh(25, 120) == 0.0
    assert pc.vpd_from_rh(25, 50) == pytest.approx(0.5 * pc.svp(25))


def test_leaf_vpd_uses_air_vapour_pressure_not_leaf_saturation():
    # docstring: 25 degC / 70 % / 잎 -1.5 degC -> 바른 값 0.68 kPa
    assert pc.leaf_vpd(23.5, 25.0, 70.0) == pytest.approx(0.68, abs=0.01)
    assert pc.leaf_vpd(10.0, 25.0, 100.0) == 0.0  # 결로


def test_air_target_from_leaf_equals_leaf_vpd_shift():
    t_air, t_leaf, rh = 25.0, 23.5, 70.0
    leaf = pc.leaf_vpd(t_leaf, t_air, rh)
    air = pc.vpd_from_rh(t_air, rh)
    assert pc.air_target_from_leaf(leaf, t_air, t_leaf) == pytest.approx(air)
    # 잎이 충분히 따뜻하면 음수가 될 수 있다 (호출자가 자른다)
    assert pc.air_target_from_leaf(0.0, 20.0, 30.0) < 0


def test_adiabatic_saturation_temperature_matches_wet_bulb_chart():
    # 30 degC / 40 %: 습구 약 20.1 degC (ASHRAE 선도)
    w = pc.humidity_ratio(pc.vapor_pressure(30, 40))
    assert pc.adiabatic_saturation_temperature(30, w) == pytest.approx(20.1, abs=0.3)


def test_adiabatic_saturation_temperature_returns_dry_bulb_for_saturated_air():
    w = pc.w_sat(20.0)
    assert pc.adiabatic_saturation_temperature(20.0, w) == pytest.approx(20.0, abs=1e-6)


def test_adiabatic_saturation_below_dry_bulb_for_unsaturated_air():
    w = pc.humidity_ratio(pc.vapor_pressure(25, 30))
    ts = pc.adiabatic_saturation_temperature(25, w)
    assert pc.dewpoint(pc.vapor_pressure_from_ratio(w)) < ts < 25


def test_adiabatic_saturation_for_zero_humidity_uses_fallback_lower_bound():
    ts = pc.adiabatic_saturation_temperature(30.0, 0.0)
    assert 0 < ts < 30


def test_dry_air_density_and_mass_flow():
    # 건공기 20 degC 해면 = 1.204 kg/m3 (ISA)
    assert pc.dry_air_density(20.0, 0.0) == pytest.approx(1.204, abs=0.002)
    assert pc.dry_air_mass_flow(2.0, 20.0, 0.0) == pytest.approx(2 * 1.204, abs=0.005)
    assert pc.dry_air_mass_flow(-1.0, 20.0, 0.0) == 0.0


def test_evaporate_spray_limited_conserves_mass_and_cools():
    r = pc.evaporate(30.0, 40.0, m_da=1.0, m_w=0.001)
    assert r.limited_by == 'spray'
    assert r.E == pytest.approx(0.001)
    assert r.w_out - r.w_in == pytest.approx(r.E / 1.0)  # 질량 보존
    assert r.T_out < 30.0
    assert r.unevaporated == 0.0
    assert r.Q_latent > 0


def test_evaporate_air_limited_cannot_exceed_saturation():
    r = pc.evaporate(30.0, 40.0, m_da=1.0, m_w=1.0)  # 물이 과다
    assert r.limited_by == 'air'
    assert r.w_out <= pc.w_sat(r.T_as) + 1e-12
    assert r.RH_out <= 100.0
    assert r.unevaporated == pytest.approx(1.0 - r.E)
    # 완전 포화(eps=1) 이면 출구는 단열포화 온도
    assert r.T_out == pytest.approx(r.T_as, abs=0.3)


def test_evaporate_energy_balance_holds():
    r = pc.evaporate(32.0, 35.0, m_da=2.0, m_w=0.002, T_water=20.0)
    h_in = pc.enthalpy(32.0, r.w_in)
    h_out = pc.enthalpy(r.T_out, r.w_out)
    assert 2.0 * h_out == pytest.approx(2.0 * h_in + r.E * pc.CP_W * 20.0, rel=1e-9)


def test_evaporate_zero_airflow_or_zero_spray_does_nothing():
    a = pc.evaporate(30.0, 40.0, m_da=0.0, m_w=0.001)
    assert a.E == 0.0 and a.limited_by == 'none' and a.T_out == 30.0
    assert a.unevaporated == 0.001 and a.Q_latent == 0.0
    b = pc.evaporate(30.0, 40.0, m_da=1.0, m_w=0.0)
    assert b.E == 0.0 and b.unevaporated == 0.0
    c = pc.evaporate(30.0, 40.0, m_da=1.0, m_w=-1.0)
    assert c.unevaporated == 0.0


def test_evaporate_saturated_inlet_air_is_air_limited_with_zero_evaporation():
    r = pc.evaporate(25.0, 100.0, m_da=1.0, m_w=0.001)
    assert r.E == pytest.approx(0.0, abs=1e-9)
    assert r.limited_by == 'air'


def test_evaporate_efficiencies_are_clamped_to_unit_interval():
    full = pc.evaporate(30.0, 40.0, 1.0, 0.001, eta=5.0, eps=5.0)
    assert full.E == pytest.approx(0.001)
    none = pc.evaporate(30.0, 40.0, 1.0, 0.001, eta=-1.0, eps=1.0)
    assert none.E == 0.0 and none.unevaporated == pytest.approx(0.001)


def test_evaporate_unevaporated_sensible_correction_follows_water_temperature():
    """못 날린 물이 T_as 로 식으면 열을 공기에 주고, 더 차가우면 공기에서 뺏는다."""
    kw = dict(m_da=1.0, m_w=0.01, eta=0.5)
    base_w = pc.evaporate(30.0, 40.0, T_water=30.0, **kw)
    warm = pc.evaporate(30.0, 40.0, T_water=30.0, include_unevaporated_sensible=True, **kw)
    assert warm.unevaporated > 0
    assert warm.T_out > base_w.T_out
    base_c = pc.evaporate(30.0, 40.0, T_water=10.0, **kw)
    cold = pc.evaporate(30.0, 40.0, T_water=10.0, include_unevaporated_sensible=True, **kw)
    assert cold.T_out < base_c.T_out


# ---------------------------------------------------------------- units
@pytest.mark.parametrize('unit,metres', [('mm', 0.001), ('cm', 0.01), ('m', 1.0),
                                         ('in', 0.0254), ('ft', 0.3048)])
def test_to_meters_uses_exact_factors(unit, metres):
    assert units.to_meters(1, unit) == pytest.approx(metres)
    assert units.from_meters(metres, unit) == pytest.approx(1.0)


def test_units_convert_default_to_metres_and_accept_strings():
    assert units.to_meters('2.5') == 2.5
    assert units.from_meters('2.5') == 2.5


def test_units_round_trip_for_every_supported_unit():
    for u in units.SUPPORTED_UNITS:
        assert units.from_meters(units.to_meters(123.456, u), u) == pytest.approx(123.456)


def test_units_reject_unsupported_unit():
    with pytest.raises(ValueError):
        units.to_meters(1, 'yd')
    with pytest.raises(ValueError):
        units.from_meters(1, 'km')


def test_units_reject_non_numeric_value():
    with pytest.raises(ValueError):
        units.to_meters('abc', 'm')


def test_unit_label_falls_back_to_input_for_unknown_unit():
    assert units.unit_label('ft') == 'ft'
    assert units.unit_label('furlong') == 'furlong'
    assert units.unit_label() == 'm'
