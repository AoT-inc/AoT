# coding=utf-8
"""환경 제어의 실외값도 대지 기상대 기준(2026-11-18 W3, 결정 D1·D3).

`facility_integration.site_station_outdoor` — 시설 실외 센서가 실측으로 못 채운 종류를 대지에 **지정한 실측**
기상대로 채운다. DB 없이 경계를 패치한다.
"""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from aot.space import facility_integration as fi

MODEL = 'OPEN_METEO_WEATHER'


def _dm(uid, dev, meas):
    return SimpleNamespace(unique_id=uid, device_id=dev, measurement=meas, name='', unit='')


STATION_DMS = [_dm('sT', 'st', 'temperature'), _dm('sRH', 'st', 'humidity'),
               _dm('sW', 'st', 'speed'), _dm('sR', 'st', 'rain')]


def _q(rows):
    q = MagicMock()
    q.filter.return_value.all.return_value = rows
    q.filter_by.return_value.first.return_value = SimpleNamespace(name='현장 기상대', shape_uuid='fac-shape')
    return q


@pytest.fixture
def env():
    def run(sensors_outdoor, stations=(('st', 'ecowitt_weather'),)):
        from aot.databases import models
        from aot.space import device_membership, weather_source
        fac = MagicMock()
        fac.query.filter_by.return_value.first.return_value = SimpleNamespace(shape_uuid='fac-shape')
        srcs = [{'device_id': d, 'driver': drv, 'scope': 'bound', 'origin': 'observed'} for d, drv in stations]
        with patch.object(models, 'GeoFacility', fac), \
             patch.object(device_membership, 'weather_place_for', return_value='site-1'), \
             patch.object(weather_source, 'site_sources', return_value=srcs) as ss, \
             patch.object(weather_source, '_driver_sets', return_value=(frozenset({MODEL}), frozenset())), \
             patch.object(fi, 'Input', MagicMock(query=_q([]))), \
             patch.object(fi, 'DeviceMeasurements', MagicMock(query=_q(STATION_DMS))):
            out = fi.site_station_outdoor('fac-1', sensors_outdoor)
        return out, ss
    return run


def _types(out):
    return sorted(e['measurement_type'] for e in out)


def test_no_outdoor_fitting_fills_every_axis_from_bound_station(env):
    out, ss = env([])
    assert ss.call_args.kwargs.get('purpose') == 'control'       # 추론·근처는 제어에 쓰지 않는다
    assert _types(out) == ['humidity', 'rain', 'temperature', 'wind_speed']
    assert all(e['auto'] and e['source'] == 'site_station' and e['sensor_role'] == 'outdoor' for e in out)


def test_observed_fitting_wins_and_model_only_types_are_filled(env):
    sensors = [{'input_uuid': 'my', 'input_device': 'sensecap_weather', 'measurement_type': 'temperature'},
               {'input_uuid': 'om', 'input_device': MODEL, 'measurement_type': 'humidity'}]
    out, _ = env(sensors)
    assert _types(out) == ['humidity', 'rain', 'wind_speed']      # 실측 온도는 그대로, 모델 습도는 채운다


def test_station_already_attached_is_not_added_twice(env):
    out, _ = env([{'input_uuid': 'st', 'input_device': 'ecowitt_weather', 'measurement_type': 'light'}])
    assert out == []


def test_no_bound_station_changes_nothing(env):
    out, _ = env([], stations=())
    assert out == []


def test_read_outdoor_prefers_auto_station_over_model_fitting():
    """채운 기상대 값과 사용자가 고른 모델 값이 함께 있으면 실측이 먼저다(D3)."""
    from aot.space import facility_sensors as fs
    sensors = [{'input_uuid': 'om', 'measurement_type': 'temperature', 'measurement_id': 'oT'},
               {'input_uuid': 'st', 'measurement_type': 'temperature', 'measurement_id': 'sT',
                'auto': True, 'source': 'site_station', 'sensor_priority': 'primary'}]
    vals = {'om': {'T': 19.5}, 'st': {'T': 22.9}}
    with patch.object(fs, '_read_one_sensor', side_effect=lambda dev, *a, **k: dict(vals[dev])), \
         patch.object(fs, '_freshness_by_device', return_value={}), \
         patch('aot.utils.inputs.model_origin_device_ids', return_value={'om'}):
        od = fs.read_outdoor_sensors(sensors, max_age=600)
    assert od['T_ext'] == 22.9
