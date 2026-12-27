# coding=utf-8
"""장치 페이로드 해석 — RAK3172 밸브 노드 하트비트(FPort 225)와 Ecowitt 클라우드 API v3.

바이트 하나가 어긋나면 배터리 전압·LoRa 클래스·밸브 상태가 엉뚱하게 기록되고, 모드 관리자가 그 값으로
하향 명령을 낸다. 단위 환산이 빠지면 화씨가 섭씨 채널에 들어간다. 브로커·클라우드에는 붙지 않는다.
"""
import base64
import datetime
import json
import logging
from types import SimpleNamespace

import pytest

from aot.inputs import chirpstack_rak3172_valve_hb as HB
from aot.inputs import ecowitt_weather as EW


# ─────────────────────────────────────────────────────────────────────────────
# RAK3172 하트비트 프레임
# ─────────────────────────────────────────────────────────────────────────────
class TestDecodeBase:
    def test_five_byte_frame(self):
        # flags 0x0032: boot_done + class_id 3(C), 3.712 V
        d = HB.decode_hb_base(bytes([0xA5, 0x00, 0x32, 0x0E, 0x80]))
        assert d == {'initial': False, 'boot_done': True, 'node_class': 3, 'battery_V': 3.712}

    def test_class_zero_is_unknown(self):
        d = HB.decode_hb_base(bytes([0xA5, 0x00, 0x01, 0x0E, 0x80]))
        assert d['node_class'] is None and d['initial'] is True

    def test_missing_ina219_battery_sentinel(self):
        d = HB.decode_hb_base(bytes([0xA5, 0x00, 0x10, 0xFF, 0xFF, 0x00, 0x64]))
        assert d['battery_V'] is None
        assert d['current_mA'] == 100 and 'power_mW' not in d

    def test_seven_byte_frame_signed_current_and_power(self):
        d = HB.decode_hb_base(bytes([0xA5, 0x00, 0x20, 0x0F, 0xA0, 0xFF, 0x9C]))   # 4.000 V, -100 mA
        assert d['node_class'] == 2
        assert d['current_mA'] == -100 and d['power_mW'] == -400.0

    def test_current_sentinel_is_dropped(self):
        d = HB.decode_hb_base(bytes([0xA5, 0x00, 0x10, 0x0F, 0xA0, 0x7F, 0xFF]))
        assert 'current_mA' not in d and 'power_mW' not in d

    @pytest.mark.parametrize('frame', [b'', bytes([0xA5, 0, 0, 0]), bytes([0xA6, 0, 0, 0, 0])])
    def test_short_or_wrong_signature(self, frame):
        assert HB.decode_hb_base(frame) is None


def _ext(up=3_725, flags=0x02, err=7, wiw=1, wir=2, wg=3, exp=2, act=2, hb=30, valves=0b100110):
    return bytes([0xA6, up & 0xFF, (up >> 8) & 0xFF, (up >> 16) & 0xFF, (up >> 24) & 0xFF, flags, err,
                  wiw >> 8, wiw & 0xFF, wir >> 8, wir & 0xFF, wg >> 8, wg & 0xFF, exp, act, hb, valves])


class TestDecodeExt:
    def test_full_frame(self):
        d = HB.decode_hb_ext(_ext())
        assert d == {'uptime_sec': 3725, 'initial': False, 'boot_done': True, 'last_error': 7,
                     'warn_i2c_write': 1, 'warn_i2c_read': 2, 'warn_gpio': 3,
                     'node_class': 3, 'node_class_actual': 3, 'class_mismatch': 0,
                     'node_hb_min': 30, 'valve_states': 0b100110,
                     'gps_present': False, 'gps_power_on': False}

    def test_uptime_is_little_endian_32bit(self):
        assert HB.decode_hb_ext(_ext(up=0xDEADBEEF))['uptime_sec'] == 0xDEADBEEF

    def test_mismatch_and_unknown_class_codes(self):
        d = HB.decode_hb_ext(_ext(exp=1, act=0))
        assert (d['node_class'], d['node_class_actual'], d['class_mismatch']) == (2, 1, 1)
        d = HB.decode_hb_ext(_ext(exp=5, act=5))
        assert d['node_class'] is None and d['class_mismatch'] == 0

    def test_gps_bits_are_split_from_valve_states(self):
        d = HB.decode_hb_ext(_ext(valves=0b11_010101))
        assert d['valve_states'] == 0b010101
        assert d['gps_present'] is True and d['gps_power_on'] is True

    def test_zero_heartbeat_period_is_unknown(self):
        assert HB.decode_hb_ext(_ext(hb=0))['node_hb_min'] is None

    @pytest.mark.parametrize('frame', [_ext()[:16], bytes([0xA5]) + _ext()[1:]])
    def test_short_or_wrong_signature(self, frame):
        assert HB.decode_hb_ext(frame) is None


def _uplink(payload, fport=225, eui='AC1F09FFFE0A0B0C', rx=None, time='2026-12-20T03:04:05.123456789Z'):
    msg = {'deviceInfo': {'devEui': eui}, 'fPort': fport, 'time': time,
           'data': base64.b64encode(payload).decode(), 'rxInfo': rx or []}
    return SimpleNamespace(payload=json.dumps(msg).encode())


class TestOnMessage:
    def _module(self, monkeypatch, allowed=('ac1f09fffe0a0b0c',)):
        written = []
        monkeypatch.setattr(HB, 'run_input_actions', lambda uid, msg, meas, dbg: ('', meas))
        monkeypatch.setattr(HB, 'add_measurements_influxdb',
                            lambda uid, meas, use_same_timestamp=None: written.append(meas))
        m = object.__new__(HB.InputModule)          # __init__ 은 Input 행을 읽고 MQTT 를 연다
        m.logger = logging.getLogger('unitcov.hb')
        m._allowed_euis = list(allowed)
        m.decode_base_frame = True
        m.decode_ext_frame = True
        m._comm_last_ts = None
        m._comm_hb_period_min = None
        m.unique_id = 'input-hb'
        m.input_dev = SimpleNamespace(log_level_debug=False)
        m.running = False
        return m, written

    def test_ext_frame_becomes_channels_with_best_gateway_signal(self, monkeypatch):
        m, written = self._module(monkeypatch)
        rx = [{'rssi': -110, 'snr': -3.0}, {'rssi': -92, 'snr': 6.5}, 'junk']
        m._on_message(None, None, _uplink(_ext(exp=1, act=0), rx=rx))
        (meas,) = written
        assert {ch: v['value'] for ch, v in meas.items()} == {
            1: 2.0, 2: 1.0, 3: 30.0, 4: 3725.0, 5: float(0b100110), 6: -92.0, 7: 6.5, 8: 1.0}
        ts = datetime.datetime(2026, 12, 20, 3, 4, 5, 123456)
        assert all(v['timestamp_utc'] == ts for v in meas.values())
        assert meas[1]['measurement'] == HB.measurements_dict[1]['measurement']
        assert m._comm_hb_period_min == 30.0 and m._comm_last_ts is not None

    def test_base_frame_channels(self, monkeypatch):
        m, written = self._module(monkeypatch)
        m._on_message(None, None, _uplink(bytes([0xA5, 0x00, 0x20, 0x0F, 0xA0, 0xFF, 0x9C])))
        assert {ch: v['value'] for ch, v in written[0].items()} == {
            0: 4.0, 1: 2.0, 9: -100.0, 10: -400.0}

    @pytest.mark.parametrize('kwargs', [
        dict(fport=10), dict(eui='0000000000000001'), dict(payload=bytes([0x01, 0x02])),
    ])
    def test_ignored_uplinks_write_nothing_and_do_not_count_as_alive(self, monkeypatch, kwargs):
        m, written = self._module(monkeypatch)
        payload = kwargs.pop('payload', _ext())
        m._on_message(None, None, _uplink(payload, **kwargs))
        assert written == [] and m._comm_last_ts is None

    def test_disabled_ext_decoding(self, monkeypatch):
        m, written = self._module(monkeypatch)
        m.decode_ext_frame = False
        m._on_message(None, None, _uplink(_ext()))
        assert written == []

    def test_malformed_json_and_empty_data(self, monkeypatch):
        m, written = self._module(monkeypatch)
        m._on_message(None, None, SimpleNamespace(payload=b'{not json'))
        msg = json.loads(_uplink(_ext()).payload)
        msg['data'] = ''
        m._on_message(None, None, SimpleNamespace(payload=json.dumps(msg).encode()))
        assert written == []

    def test_empty_allow_list_accepts_any_device(self, monkeypatch):
        m, written = self._module(monkeypatch, allowed=())
        m._on_message(None, None, _uplink(_ext(), eui='11:22:33:44:55:66:77:88'))
        assert len(written) == 1

    def test_comm_fault_when_broker_link_is_down(self):
        m = object.__new__(HB.InputModule)
        m._comm_connected = False
        assert m.comm_is_fault() is True and m.comm_is_pending() is False and m.comm_capable()


class TestHbParseTime:
    @pytest.mark.parametrize('raw,expected', [
        ('2026-12-20T03:04:05.123456789Z', datetime.datetime(2026, 12, 20, 3, 4, 5, 123456)),
        ('2026-12-20T12:04:05.5+09:00', datetime.datetime(2026, 12, 20, 3, 4, 5, 500000)),
        ('2026-12-19T22:04:05.25-05:00', datetime.datetime(2026, 12, 20, 3, 4, 5, 250000)),
    ])
    def test_fractional_rfc3339(self, raw, expected):
        assert HB.InputModule._parse_time(raw) == expected

    @pytest.mark.parametrize('raw', ['2026-12-20T03:04:05Z', '2026-12-20T12:04:05+09:00',
                                     '2026-12-19T22:04:05-05:00'])
    def test_whole_second_time_is_parsed(self, raw):
        assert HB.InputModule._parse_time(raw) == datetime.datetime(2026, 12, 20, 3, 4, 5)


# ─────────────────────────────────────────────────────────────────────────────
# Ecowitt 클라우드 API v3 (real_time, 기본 단위 ℉·inHg·mph·in/hr)
# ─────────────────────────────────────────────────────────────────────────────
ECOWITT_V3 = {
    'outdoor': {'temperature': {'time': '1766200000', 'unit': '℉', 'value': '50.0'},
                'humidity': {'time': '1766200000', 'unit': '%', 'value': '64'},
                'dew_point': {'time': '1766200000', 'unit': '℉', 'value': '32.0'}},
    'indoor': {'temperature': {'unit': '℉', 'value': '68.0'},
               'humidity': {'unit': '%', 'value': '41'}},
    'pressure': {'relative': {'unit': 'inHg', 'value': '30.10'},
                 'absolute': {'unit': 'inHg', 'value': '29.53'}},
    'wind': {'wind_speed': {'unit': 'mph', 'value': '2.2369362920544'},
             'wind_direction': {'unit': 'º', 'value': '270'}},
    'solar_and_uvi': {'solar': {'unit': 'W/m²', 'value': '512.3'}, 'uvi': {'value': '3'}},
    'rainfall': {'rain_rate': {'unit': 'in/hr', 'value': '0.10'}},
    'battery': {'sensor_array': {'unit': '', 'value': '0'}},
}


def _ew():
    m = object.__new__(EW.InputModule)
    return m


class TestEcowitt:
    def test_real_time_payload_is_converted_to_channel_units(self):
        out = _ew()._extract_measurements(ECOWITT_V3)
        assert out[1] == pytest.approx(10.0)
        assert out[2] == 64.0
        assert out[3] == pytest.approx(0.0)
        assert out[4] == pytest.approx(20.0)
        assert out[6] == pytest.approx(29.53 * 33.8639)
        assert out[7] == 270.0
        assert out[8] == pytest.approx(1.0)
        assert out[9] == 512.3 and out[10] == 3.0
        assert out[11] == pytest.approx(2.54)
        assert out[12] == 0.0
        assert 13 not in out                       # 실내 센서 배터리 없음

    def test_missing_groups_and_bad_values_are_skipped(self):
        data = {'outdoor': {'temperature': {'value': 'N/A'}, 'humidity': 55},
                'wind': {'wind_speed': {'value': None}}}
        out = _ew()._extract_measurements(data)
        assert out == {2: 55}

    def test_empty_payload(self):
        assert _ew()._extract_measurements({}) == {}

    @pytest.mark.parametrize('group,sensor,idx', [
        ('outdoor', 'dew_point', 3), ('indoor', 'humidity', 5), ('pressure', 'absolute', 6),
        ('pressure', 'relative', None), ('rainfall', 'rain_rate', 11), ('rainfall', 'daily', None),
        ('battery', 'indoor_sensor', 13), ('lightning', 'count', None)])
    def test_match_idx(self, group, sensor, idx):
        assert _ew().match_idx(group, sensor) == idx

    def test_convert_unit_identity_unknown_pair_and_none(self):
        m = _ew()
        assert m.convert_unit(5.0, 'C', 'C') == 5.0
        assert m.convert_unit(None, 'F', 'C') is None
        assert m.convert_unit(5.0, 'furlong', 'C') == 5.0
