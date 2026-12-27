# coding=utf-8
"""`aot/inputs/openweathermap_onecall.py` — One Call 응답 → 채널 값.

예보 시점 선택(current·hourN·dayN)과 단위(hPa → kPa)를 실제 응답 모양으로 시험한다. HTTP 는 가짜로 바꾸고,
채널 켜짐 여부(DB 를 읽는 `is_enabled`)는 시험이 정한다.
"""
import copy
import logging

import pytest

from aot.inputs import openweathermap_onecall as OW
from aot.inputs.sensorutils import calculate_dewpoint

RESPONSE = {
    'lat': 37.5, 'lon': 127.0, 'timezone': 'Asia/Seoul', 'timezone_offset': 32400,
    'current': {'dt': 1766200000, 'temp': 3.2, 'pressure': 1021, 'humidity': 55,
                'wind_speed': 1.8, 'wind_deg': 300},
    'hourly': [{'dt': 1766200000 + 3600 * i, 'temp': 3.0 + i, 'pressure': 1020 + i,
                'humidity': 50 + i, 'wind_speed': 1.0 + i, 'wind_deg': 10 * i} for i in range(48)],
    'daily': [{'dt': 1766200000 + 86400 * i,
               'temp': {'day': 5.0 + i, 'min': -2.0 + i, 'max': 8.0 + i},
               'pressure': 1015 + i, 'humidity': 60 + i, 'wind_speed': 2.0 + i, 'wind_deg': 180}
              for i in range(8)],
}


class _Resp:
    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body


def _module(monkeypatch, weather_time, body=RESPONSE, disabled=()):
    m = object.__new__(OW.InputModule)          # __init__ 은 Input 행·사용자 옵션을 읽는다
    m.logger = logging.getLogger('unitcov.owm')
    m.api_key, m.latitude, m.longitude = 'k', 37.5, 127.0
    m.weather_time = weather_time
    m.weather_time_dict = {}
    m.api_url = None
    m.channels_measurement = {ch: None for ch in OW.measurements_dict}
    m.is_enabled = lambda ch: ch not in disabled
    urls = []
    monkeypatch.setattr(OW.requests, 'get', lambda url: urls.append(url) or _Resp(copy.deepcopy(body)))
    m.initialize()
    return m, urls


def _values(rd):
    return {ch: v.get('value') for ch, v in rd.items() if 'value' in v}


class TestInitialize:
    @pytest.mark.parametrize('wt,time_key,amount,excluded', [
        ('current', 'current', None, 'minutely,hourly,daily,alerts'),
        ('hour3', 'hour', 3, 'current,minutely,daily,alerts'),
        ('day2', 'day', 2, 'current,minutely,hourly,alerts'),
    ])
    def test_url_and_time_selection(self, monkeypatch, wt, time_key, amount, excluded):
        m, _ = _module(monkeypatch, wt)
        assert m.weather_time_dict.get('time') == time_key
        assert m.weather_time_dict.get('amount') == amount
        assert m.api_url.endswith('&exclude=' + excluded)
        assert 'lat=37.5&lon=127.0&units=metric&appid=k' in m.api_url

    def test_missing_key_leaves_no_url_and_measurement_is_skipped(self, monkeypatch):
        m, urls = _module(monkeypatch, 'current')
        m.api_key = None
        m.api_url = None
        m.initialize()
        assert m.api_url is None
        assert m.get_measurement() is None and urls == []


class TestGetMeasurement:
    def test_current_conditions(self, monkeypatch):
        m, urls = _module(monkeypatch, 'current')
        vals = _values(m.get_measurement())
        assert len(urls) == 1
        assert vals == {0: 3.2, 3: 55.0, 4: pytest.approx(102.1), 5: pytest.approx(calculate_dewpoint(3.2, 55)),
                        6: 1.8, 7: 300.0, 8: 0.0}

    def test_hourly_offset_uses_amount_minus_one(self, monkeypatch):
        m, _ = _module(monkeypatch, 'hour3')
        vals = _values(m.get_measurement())
        assert vals[0] == 5.0 and vals[3] == 52.0 and vals[4] == pytest.approx(102.2)
        assert vals[8] == 3.0

    def test_daily_offset_sets_min_max_and_hours_ahead(self, monkeypatch):
        m, _ = _module(monkeypatch, 'day2')
        vals = _values(m.get_measurement())
        assert vals[0] == 7.0 and vals[1] == 0.0 and vals[2] == 10.0
        assert vals[8] == 48.0
        assert vals[4] == pytest.approx(101.7)

    def test_disabled_channels_are_not_set_and_dew_point_needs_both_inputs(self, monkeypatch):
        m, _ = _module(monkeypatch, 'current', disabled={3, 8})
        vals = _values(m.get_measurement())
        assert 3 not in vals and 5 not in vals and 8 not in vals
        assert vals[0] == 3.2

    @pytest.mark.parametrize('wt,body', [
        ('current', {'cod': 401, 'message': 'Invalid API key'}),
        ('hour3', {'current': {}}),
        ('day2', {'hourly': []}),
        ('hour99', RESPONSE),                     # 48 시간 밖
        ('day9', RESPONSE),                       # 8 일 밖
    ])
    def test_error_responses_store_nothing(self, monkeypatch, wt, body):
        m, _ = _module(monkeypatch, wt, body=body)
        assert m.get_measurement() is None

    def test_null_pressure_skips_only_pressure(self, monkeypatch):
        body = copy.deepcopy(RESPONSE)
        body['current']['pressure'] = None
        m, _ = _module(monkeypatch, 'current', body=body)
        vals = _values(m.get_measurement())
        assert 4 not in vals and vals[0] == 3.2
