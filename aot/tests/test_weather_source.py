# coding=utf-8
"""지금 기상 출처 순서(`aot.space.weather_source`) — 기상대가 있으면 기상대가 먼저(2026-11-18, D1~D4).

DB·Influx 없이 경계(지정·추론 조회, 드라이버 표식, 좌표)를 모두 패치한다.
"""
from unittest.mock import MagicMock, patch

import pytest

from aot.space import weather_source as ws

MODEL = 'OPEN_METEO_WEATHER'
FUTURE = 'OPEN_METEO_HOURLY_FORECAST'
OBS = 'ecowitt_weather'
SVC = 'OPENWEATHERMAP_CALL_WEATHER'
DRIVERS = {'st1': OBS, 'st2': OBS, 'om': MODEL, 'fc': FUTURE, 'far': OBS, 'near': OBS, 'near_om': MODEL,
           'owm': SVC, 'near_owm': SVC}


@pytest.fixture(autouse=True)
def _env():
    ws.clear_cache()
    with patch.object(ws, '_driver_sets', return_value=(frozenset({MODEL, FUTURE}), frozenset({FUTURE}))), \
         patch.object(ws, '_service_drivers', return_value=frozenset({SVC})), \
         patch('aot.utils.inputs.input_driver_of', side_effect=DRIVERS.get):
        yield
    ws.clear_cache()


def _site(bound=None, inferred=None):
    """bound: 지정 순서 목록. inferred: 지정이 없을 때 추론 목록."""
    from aot.space import device_membership as dm
    if bound:
        wd = (sorted(bound), 'bound')
    elif inferred:
        wd = (list(inferred), 'inferred')
    else:
        wd = ([], 'none')
    return patch.multiple(dm, weather_device_ids=MagicMock(return_value=wd),
                          bound_weather_device_ids=MagicMock(return_value=list(bound or [])))


def _ids(srcs):
    return [s['device_id'] for s in srcs]


def test_origin_of_driver():
    assert ws.origin_of_driver(OBS) == ws.OBSERVED
    assert ws.origin_of_driver(MODEL) == ws.MODEL
    assert ws.origin_of_driver(FUTURE) == ws.FORECAST
    assert ws.origin_of_driver(SVC) == ws.SERVICE
    assert ws.origin_of_driver(None) == ws.OBSERVED          # 모르면 실측


def test_bound_model_ranks_after_observed_station_d4():
    # 지정 순서는 모델이 먼저여도 실측 기상대가 앞선다.
    with _site(bound=['om', 'st1']):
        out = ws.site_sources('site', 'display')
    assert _ids(out) == ['st1', 'om']
    assert [s['origin'] for s in out] == ['observed', 'model']
    assert {s['scope'] for s in out} == {'bound'}


def test_bound_order_kept_within_same_origin():
    with _site(bound=['st2', 'st1']):
        assert _ids(ws.site_sources('site')) == ['st2', 'st1']


def test_forecast_time_driver_is_never_current():
    with _site(bound=['fc', 'st1']):
        assert _ids(ws.site_sources('site')) == ['st1']


def test_inferred_station_is_display_only_d1():
    with _site(inferred=['st1']):
        disp = ws.site_sources('site', 'display')
        ctrl = ws.site_sources('site', 'control')
    assert _ids(disp) == ['st1'] and disp[0]['scope'] == 'in_site'
    assert ctrl == []


def test_control_uses_bound_observed_only():
    with _site(bound=['om', 'st1']):
        assert _ids(ws.current_weather_sources('site', 35.0, 127.0, purpose='control')) == ['st1']


def _inputs(*specs):
    rows = {}
    for uid, active in specs:
        r = MagicMock()
        r.unique_id, r.device, r.is_activated = uid, DRIVERS[uid], active
        rows[uid] = r
    return rows


COORDS = {'near': (35.05, 127.0), 'far': (35.6, 127.0), 'near_om': (35.01, 127.0), 'st1': (35.0, 127.0),
          'near_owm': (35.02, 127.0)}


def _nearby_env(rows):
    from aot.utils import device_tz
    return patch.multiple(ws, weather_inputs=MagicMock(return_value=rows)), \
        patch.object(device_tz, 'resolve_location_coords', side_effect=lambda i: COORDS.get(i, (None, None)))


def test_nearby_observed_within_radius_only_d2():
    a, b = _nearby_env(_inputs(('near', True), ('far', True), ('near_om', True)))
    with a, b, _site():
        out = ws.current_weather_sources('site', 35.0, 127.0)
    assert _ids(out) == ['near']                       # far ≈ 66 km, near_om 은 모델
    assert out[0]['scope'] == 'nearby' and 5.0 < out[0]['distance_km'] < 6.0


def test_nearby_skips_inactive_and_site_devices():
    a, b = _nearby_env(_inputs(('near', False), ('st1', True)))
    with a, b, _site(bound=['st1']):
        out = ws.current_weather_sources('site', 35.0, 127.0)
    assert _ids(out) == ['st1'] and out[0]['scope'] == 'bound'


def test_full_order_observed_site_then_nearby_then_model():
    a, b = _nearby_env(_inputs(('near', True)))
    with a, b, _site(bound=['om', 'st1']):
        out = ws.current_weather_sources('site', 35.0, 127.0)
    assert _ids(out) == ['st1', 'near', 'om']


# ── 인터넷 기상 서비스(2026-11-21) — 설치된 기상대가 아니다 ───────────────────────

def test_bound_service_ranks_after_installed_station_before_model():
    with _site(bound=['om', 'owm', 'st1']):
        out = ws.site_sources('site', 'display')
    assert [(s['device_id'], s['origin']) for s in out] == [
        ('st1', 'observed'), ('owm', 'service'), ('om', 'model')]


def test_control_never_uses_service():
    with _site(bound=['owm']):
        assert ws.site_sources('site', 'control') == []
    with _site(bound=['owm', 'st1']):
        assert _ids(ws.site_sources('site', 'control')) == ['st1']


def test_nearby_skips_service():
    a, b = _nearby_env(_inputs(('near_owm', True), ('near', True)))
    with a, b, _site():
        assert _ids(ws.current_weather_sources('site', 35.0, 127.0)) == ['near']


def test_service_drivers_are_declared():
    from aot.inputs import kma_weather_500, kma_weather_stn_L, openweathermap_onecall, openweathermap_weather
    for mod in (openweathermap_weather, openweathermap_onecall, kma_weather_500):
        assert mod.INPUT_INFORMATION.get('data_source') == 'service', mod.__name__
    # 기상청 지상 관측소는 실제로 설치된 관측 장비다 — 서비스가 아니다(거리는 근처 판정이 본다).
    assert kma_weather_stn_L.INPUT_INFORMATION.get('data_source') is None


def test_no_coords_no_nearby():
    assert ws.nearby_sources(None, 127.0) == []
    assert ws.nearby_sources(35.0, 127.0, near_km=0) == []


def test_space_module_does_not_import_tools_layer():
    import subprocess
    import sys
    code = ("import sys, aot.space.weather_source\n"
            "bad=[m for m in sys.modules if m.startswith(('aot.aot_flask','aot.ai','aot.tools'))]\n"
            "print(bad); sys.exit(1 if bad else 0)")
    assert subprocess.run([sys.executable, '-c', code], capture_output=True).returncode == 0


def test_tool_layer_reexports_same_sets():
    from aot.tools import aot_data_tool_service as svc
    assert svc._WEATHER_INPUT_DEVICES is ws.WEATHER_INPUT_DEVICES
    assert svc._WEATHER_MEASUREMENTS is ws.WEATHER_MEASUREMENTS


# ── 구획 적산·일지의 실외 출처(W4) ─────────────────────────────────────────────

def test_plot_outdoor_sources_mark_origin_and_drop_future_inputs():
    from aot.space import plot_sources
    found = {'om': [(None, None)], 'owm': [(None, None)], 'st1': [(None, None)], 'fc': [(None, None)]}
    with patch.object(plot_sources, '_merge', side_effect=lambda spans: spans):
        out = plot_sources._outdoor_sources(found)
    assert [(s['device_id'], s['origin']) for s in out] == [
        ('st1', 'observed'), ('owm', 'service'), ('om', 'model')]


def test_choose_outdoor_prefers_observed_with_data():
    from aot.space.plot_sources import choose_outdoor
    st = {'origin': 'observed', 'samples': 10}
    om = {'origin': 'model', 'samples': 24}
    dead = {'origin': 'observed', 'samples': 0}
    legacy = {'samples': 5}
    has = lambda c: c['samples'] > 0                       # noqa: E731
    assert choose_outdoor([om, st], has) == [st]
    assert choose_outdoor([om, dead], has) == [om]          # 기상대 값이 없으면 모델
    assert choose_outdoor([dead], has) == [dead]            # 다 없으면 빈 후보를 남긴다(결측의 증거)
    assert choose_outdoor([legacy, om], has) == [legacy]    # 표식 없는 예전 출처는 실측으로 본다
