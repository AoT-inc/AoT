# coding=utf-8
"""Input driver review 2026-12 — network/payload drivers.

Each xfail(strict=True) is a verified defect left for a decision: fixing it would
change values, timestamps or freshness that conditionals and environment control
read, so the fix is not single-answer. The payloads are built from the shapes the
drivers themselves read (field names in the parse code) and from the formats the
code comments quote; no broker, cloud API or database is contacted.
"""
import contextlib
import datetime
import json
import logging
from types import SimpleNamespace

import pytest

from aot.inputs import chirpstack_MQTT_jmespath as CSM
from aot.inputs import ecowitt_soil_moisture as EWS
from aot.inputs import ecowitt_temp_and_humidity as EWT
from aot.inputs import kma_weather_forecast as KF
from aot.inputs import kma_weather_stn_L as KS
from aot.inputs import ttn_data_storage_ttn_v3 as TTN3
from aot.inputs import ttn_data_storage_ttn_v3_jmespath as TTN3J


def _bare(cls, **attrs):
    m = object.__new__(cls)          # __init__ reads the Input row / opens connections
    m.logger = logging.getLogger('review2612.' + cls.__module__)
    for k, v in attrs.items():
        setattr(m, k, v)
    return m


# ─────────────────────────────────────────────────────────────────────────────
# KMA station (kma_sfctm2): the observation is written twice
# ─────────────────────────────────────────────────────────────────────────────
def _kma_line(tm='202612200900'):
    # kma_sfctm2 whitespace columns: 0 TM, 2 WD, 3 WS, 9 PS, 11 TA, 13 HM; >= 46 columns.
    cols = ['0'] * 46
    cols[0], cols[2], cols[3], cols[9], cols[11], cols[13] = tm, '270', '3.1', '1021.4', '-2.5', '61.0'
    return ' '.join(cols)


class TestKmaStationDoubleWrite:
    def _run(self, monkeypatch):
        writes = []
        monkeypatch.setattr(KS, 'add_measurements_influxdb',
                            lambda uid, d, use_same_timestamp=True: writes.append(use_same_timestamp))
        monkeypatch.setattr(KS.requests, 'get', lambda *a, **k: SimpleNamespace(
            text='# header\n' + _kma_line() + '\n', raise_for_status=lambda: None))
        import aot.utils.influx as influx
        monkeypatch.setattr(influx, 'read_influxdb_list', lambda *a, **k: [])
        m = _bare(KS.InputModule, api_key='k', stn='108', last_tm_processed=None,
                  input_dev=SimpleNamespace(unique_id='kma-stn'), unique_id='kma-stn')
        monkeypatch.setattr(m, 'is_enabled', lambda ch: True, raising=False)
        returned = m.get_measurement()
        # controller_input.py:221-228 writes whatever get_measurement returned, with
        # use_same_timestamp=True unless INPUT_INFORMATION declares otherwise.
        declared = KS.INPUT_INFORMATION.get('measurements_use_same_timestamp', True)
        if returned:
            writes.append(declared)
        return writes, returned

    def test_values_and_observation_time_are_parsed(self, monkeypatch):
        _, returned = self._run(monkeypatch)
        assert returned[0]['value'] == -2.5 and returned[1]['value'] == 61.0
        assert returned[2]['value'] == pytest.approx(102140.0)      # hPa -> Pa
        # TM 09:00 KST == 00:00 UTC
        assert returned[0]['timestamp_utc'] == datetime.datetime(2026, 12, 20, 0, 0)

    @pytest.mark.xfail(strict=True, reason=(
        'kma_weather_stn_L.py:248-249 writes the reading itself at the observation time '
        'and then returns it; the flag is not declared, so controller_input.py:221-228 '
        'writes it again at save time — two points per observation, the second one '
        'looking up to an hour fresher than the observation'))
    def test_one_observation_is_written_once(self, monkeypatch):
        writes, _ = self._run(monkeypatch)
        assert len(writes) == 1


# ─────────────────────────────────────────────────────────────────────────────
# KMA short-term forecast: the computed store time never reaches InfluxDB
# ─────────────────────────────────────────────────────────────────────────────
class TestKmaForecastStoreTime:
    def test_store_time_is_target_for_long_offsets(self):
        m = _bare(KF.InputModule, forecast_offset=6)
        pub = datetime.datetime(2026, 12, 20, 5, 0)
        target, store = m._calculate_target_and_store_times(pub, datetime.datetime(2026, 12, 20, 5, 20))
        assert target == store == datetime.datetime(2026, 12, 20, 11, 0)

    @pytest.mark.xfail(strict=True, reason=(
        'kma_weather_forecast.py:506-516 computes store_dt (the target hour for offsets > 3) '
        'and value_set puts it in timestamp_utc, but INPUT_INFORMATION does not declare '
        'measurements_use_same_timestamp False, so influx.py:207-209 drops it and the '
        'forecast is stored at write time'))
    def test_store_time_survives_to_storage(self):
        assert KF.INPUT_INFORMATION.get('measurements_use_same_timestamp', True) is False

    @pytest.mark.xfail(strict=True, reason=(
        'kma_weather_forecast.py:524-527 seeds every category with 0.0; a category absent '
        'at the target hour is stored as 0.0 (0 % humidity, 0 C) instead of no value'))
    def test_missing_category_is_not_stored_as_zero(self):
        m = _bare(KF.InputModule)
        target = datetime.datetime(2026, 12, 20, 11, 0)
        items = [{'fcstDate': '20261220', 'fcstTime': '1100', 'category': 'TMP', 'fcstValue': '-3'}]
        assert m._extract_and_set_measurements(items, target, target)
        assert m.return_dict['REH'].get('value') is None


# ─────────────────────────────────────────────────────────────────────────────
# Ecowitt cloud API v3: several sensor channels collapse into one measurement
# ─────────────────────────────────────────────────────────────────────────────
class TestEcowittChannelCollapse:
    def _run(self, mod, monkeypatch, data, channels):
        opts = {'application_key': 'a', 'api_key': 'b', 'mac': 'm', 'channels': channels}
        m = _bare(mod.InputModule)
        monkeypatch.setattr(m, 'get_custom_option', lambda k, d=None: opts.get(k, d), raising=False)
        monkeypatch.setattr(m, 'pre_fetch_data', lambda: data, raising=False)
        monkeypatch.setattr(m, 'is_enabled', lambda ch: True, raising=False)
        return m.get_measurement()

    TH = {'temp_and_humidity_ch1': {'temperature': {'value': '70.0'}, 'humidity': {'value': '40'}},
          'temp_and_humidity_ch2': {'temperature': {'value': '81.5'}, 'humidity': {'value': '90'}}}

    def test_single_channel_is_stored(self, monkeypatch):
        r = self._run(EWT, monkeypatch, self.TH, ['1'])
        assert r[1]['value'] == 70.0 and r[2]['value'] == 40.0

    @pytest.mark.xfail(strict=True, reason=(
        'ecowitt_temp_and_humidity.py:178-181 keys readings by (measurement, channel) but '
        'value_set(idx, val) drops the channel; with two sensors (or the default "all"), '
        'the last sensor overwrites the others under one measurement'))
    def test_two_sensor_channels_are_not_merged(self, monkeypatch):
        r = self._run(EWT, monkeypatch, self.TH, ['1', '2'])
        assert r[1]['value'] == 70.0

    @pytest.mark.xfail(strict=True, reason=(
        'ecowitt_soil_moisture.py:168-171 has the same collapse: soil_ch1 and soil_ch2 '
        'are written to the one Soil Moisture measurement, the last one wins'))
    def test_two_soil_channels_are_not_merged(self, monkeypatch):
        data = {'soil_ch1': {'soilmoisture': {'value': '12'}, 'ad': {'value': '300'}},
                'soil_ch2': {'soilmoisture': {'value': '55'}, 'ad': {'value': '120'}}}
        r = self._run(EWS, monkeypatch, data, ['1', '2'])
        assert r[1]['value'] == 12.0


# ─────────────────────────────────────────────────────────────────────────────
# TTN v3 Storage Integration: received_at with a short or no fraction
# ─────────────────────────────────────────────────────────────────────────────
class _FakeSession:
    def query(self, *a):
        return self

    def filter(self, *a):
        return self

    def first(self):
        return SimpleNamespace(datetime=None)

    def commit(self):
        pass


def _ttn_module(mod, monkeypatch, received_at):
    written = []
    monkeypatch.setattr(mod, 'add_measurements_influxdb',
                        lambda uid, meas, use_same_timestamp=True: written.append(meas))
    monkeypatch.setattr(mod, 'run_input_actions', lambda uid, msg, meas, dbg: (msg, meas))
    monkeypatch.setattr(mod, 'session_scope', lambda *a, **k: contextlib.nullcontext(_FakeSession()))
    line = json.dumps({'result': {'received_at': received_at,
                                  'uplink_message': {'decoded_payload': {'t': 21.5}}}})
    monkeypatch.setattr(mod.requests, 'get', lambda *a, **k: SimpleNamespace(
        status_code=200, reason='OK', content=(line + '\n').encode()))
    m = _bare(mod.InputModule, application_id='app', device_id='dev', app_api_key='k',
              running=True, latest_datetime=None, unique_id='ttn', log_level_debug=False,
              timestamp_format='%Y-%m-%dT%H:%M:%S.%f',
              channels_measurement={0: SimpleNamespace(measurement='temperature', unit='C')},
              channels_conversion={0: None})
    if mod is TTN3J:
        import jmespath
        m.options_channels = {'jmespath_expression': {0: 't'}}
        m.jmespath = jmespath
    else:
        m.options_channels = {'variable_name': {0: 't'}}
    monkeypatch.setattr(m, 'is_enabled', lambda ch: True, raising=False)
    return m, written


class TestTtnV3ReceivedAt:
    @pytest.mark.parametrize('mod', [TTN3, TTN3J])
    def test_nanosecond_timestamp_unchanged(self, mod, monkeypatch):
        m, written = _ttn_module(mod, monkeypatch, '2026-12-20T03:04:05.123456789Z')
        m.get_new_data(60)
        (meas,) = written
        assert meas[0]['value'] == 21.5
        assert meas[0]['timestamp_utc'] == datetime.datetime(2026, 12, 20, 3, 4, 5, 123000)

    @pytest.mark.parametrize('mod', [TTN3, TTN3J])
    @pytest.mark.parametrize('received_at, expected', [
        ('2026-12-20T03:04:05Z', datetime.datetime(2026, 12, 20, 3, 4, 5)),
        ('2026-12-20T03:04:05.5Z', datetime.datetime(2026, 12, 20, 3, 4, 5, 500000)),
        ('2026-12-20T03:04:05.123Z', datetime.datetime(2026, 12, 20, 3, 4, 5, 123000)),
    ])
    # Fixed: with 0-4 fraction digits both fixed-length slices failed and the uplink was dropped.
    def test_short_fraction_is_kept_not_dropped(self, mod, monkeypatch, received_at, expected):
        # RFC3339Nano trims trailing zeros, so a whole second has no fraction at all.
        m, written = _ttn_module(mod, monkeypatch, received_at)
        m.get_new_data(60)
        (meas,) = written
        assert meas[0]['timestamp_utc'] == expected


# ─────────────────────────────────────────────────────────────────────────────
# ChirpStack MQTT: whole-second "time" replaced by now (#881 fixed the REST twin)
# ─────────────────────────────────────────────────────────────────────────────
class TestChirpstackMqttTime:
    @pytest.mark.parametrize('iso, expected', [
        ('2026-12-20T03:04:05.123456789Z', datetime.datetime(2026, 12, 20, 3, 4, 5, 123456)),
        ('2026-12-20T12:04:05.5+09:00', datetime.datetime(2026, 12, 20, 3, 4, 5, 500000)),
    ])
    def test_fractional_times_unchanged(self, iso, expected):
        assert _bare(CSM.InputModule)._parse_time(iso) == expected

    @pytest.mark.parametrize('iso, expected', [
        ('2026-12-20T03:04:05Z', datetime.datetime(2026, 12, 20, 3, 4, 5)),
        ('2026-12-20T12:04:05+09:00', datetime.datetime(2026, 12, 20, 3, 4, 5)),
    ])
    # Fixed: a whole-second RFC3339 time used to fail strptime and fall back to now.
    def test_whole_second_time_is_the_uplink_time(self, iso, expected):
        assert _bare(CSM.InputModule)._parse_time(iso) == expected
