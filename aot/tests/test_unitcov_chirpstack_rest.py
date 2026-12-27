# coding=utf-8
"""ChirpStack REST 경로 — `aot/inputs/chirpstack_jmespath.py` 와 `aot/functions/_lorawan_common.py`.

업링크 시각 해석이 틀리면 이벤트가 '지금' 으로 찍히고 커서가 앞으로 뛰어 그 사이 이벤트를 놓친다. 하향 프레임
(FPort 14)의 바이트가 틀리면 노드가 엉뚱한 주기로 잔다. 네트워크는 쓰지 않는다 — `requests.get` 자리에
ChirpStack v4 응답 모양을 돌려주는 가짜를 둔다.
"""
import datetime
import logging
from types import SimpleNamespace

import jmespath
import pytest

from aot.functions import _lorawan_common as LC
from aot.inputs import chirpstack_jmespath as CJ


# ─────────────────────────────────────────────────────────────────────────────
# _lorawan_common
# ─────────────────────────────────────────────────────────────────────────────
class TestNormalisers:
    @pytest.mark.parametrize('raw,expected', [
        ('http://cs.local:8090/api', 'cs.local:8090'), ('cs.local', 'cs.local'),
        ('  https://1.2.3.4/  ', '1.2.3.4'), (None, ''), ('', ''),
    ])
    def test_server(self, raw, expected):
        assert LC.normalize_server(raw) == expected

    @pytest.mark.parametrize('raw,expected', [('Bearer abc ', 'abc'), ('bearer  xyz', 'xyz'),
                                              ('tok', 'tok'), (None, '')])
    def test_token(self, raw, expected):
        assert LC.normalize_token(raw) == expected

    @pytest.mark.parametrize('raw,expected', [('AC:1F:09:FF:FE:01:02:03', 'ac1f09fffe010203'),
                                              (' ac1f-09ff ', 'ac1f09ff'), (None, '')])
    def test_deveui(self, raw, expected):
        assert LC.normalize_deveui(raw) == expected


class TestModeDownlink:
    @pytest.mark.parametrize('mode,period,hb', [
        (1, 30, 30), (3, '15', 15), (2, 0, 30), (2, -5, 30), (2, 'x', 30), (2, None, 30),
        (1, 255, 255), (1, 1000, 255), (1, 1, 1),
    ])
    def test_frame_layout_and_heartbeat_clamp(self, mode, period, hb):
        port, payload, desc = LC.build_mode_downlink(mode, period)
        assert port == LC.FPORT_CFG == 14
        assert payload == bytes([0xD0, mode, hb])
        assert desc == f'mode={mode}, hb={hb}'

    def test_mode_byte_is_masked(self):
        _port, payload, _ = LC.build_mode_downlink(0x103, 10)
        assert payload[1] == 0x03


class TestLatestMetric:
    def test_newest_non_zero_value_wins(self):
        metric = {'timestamps': ['t0', 't1', 't2'],
                  'datasets': [{'data': [3.1, 3.2, 0]}]}
        assert LC.ChirpStackClient._latest_metric_val(metric) == 3.2

    def test_zero_is_kept_when_asked(self):
        metric = {'timestamps': ['t0', 't1'], 'datasets': [{'data': [5, 0]}]}
        assert LC.ChirpStackClient._latest_metric_val(metric, skip_zero=False) == 0.0

    def test_none_and_garbage_are_skipped_and_shorter_datasets_tolerated(self):
        metric = {'timestamps': ['t0', 't1', 't2'],
                  'datasets': [{'data': [1.0]}, {'data': [None, 'bad', None]}]}
        assert LC.ChirpStackClient._latest_metric_val(metric) == 1.0

    @pytest.mark.parametrize('metric', [{}, {'timestamps': []}, {'datasets': [{'data': [1]}]},
                                        {'timestamps': ['a'], 'datasets': [{'data': [None]}]}])
    def test_empty_metric_is_none(self, metric):
        assert LC.ChirpStackClient._latest_metric_val(metric) is None


class _Resp:
    def __init__(self, status, body=None):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError('HTTP %d' % self.status_code)


class TestClientState:
    def test_constructor_normalises_and_defaults_port(self):
        c = LC.ChirpStackClient('http://cs.local:8080/x', 'Bearer t', rest_port='bad')
        assert c.base_url == 'http://cs.local:8090' and c.ok()
        assert c._headers == {'Authorization': 'Bearer t'}
        assert LC.ChirpStackClient('h', '').ok() is False
        assert LC.ChirpStackClient('h', '')._headers == {}

    def test_fetch_device_state_from_metrics_link_metrics_and_device(self):
        c = LC.ChirpStackClient('cs', 'tok', 8090)
        seen = []

        def fake_get(path, params=None, timeout=5):
            seen.append((path, params))
            if path.endswith('/metrics'):
                return _Resp(200, {'metrics': {
                    'battery_V': {'timestamps': [1, 2], 'datasets': [{'data': [3.6, 3.55]}]},
                    'node_class': {'timestamps': [1], 'datasets': [{'data': [3.0]}]},
                    'node_hb_min': {'timestamps': [1], 'datasets': [{'data': [30]}]},
                    'valves': {'timestamps': [1, 2], 'datasets': [{'data': [5, 0]}]},
                }})
            if path.endswith('/link-metrics'):
                return _Resp(200, {'gwRssi': {'timestamps': [1], 'datasets': [{'data': [-97]}]},
                                   'gwSnr': {'timestamps': [1], 'datasets': [{'data': [7.5]}]}})
            return _Resp(200, {'lastSeenAt': '2026-12-20T01:02:03Z'})

        c._get = fake_get
        st = c.fetch_device_state('AC1F09FFFE010203', max_age=7200)
        assert st == {'battery_V': 3.55, 'rssi': -97.0, 'snr': 7.5, 'node_class': 3,
                      'node_class_actual': None, 'node_hb_min': 30, 'valves': 0,
                      'last_seen_at': '2026-12-20T01:02:03Z'}
        assert seen[0][0] == '/api/devices/ac1f09fffe010203/metrics'
        assert seen[0][1]['aggregation'] == 'HOUR'

    def test_short_window_uses_minute_aggregation_and_errors_leave_none(self):
        c = LC.ChirpStackClient('cs', 'tok')
        aggs = []

        def fake_get(path, params=None, timeout=5):
            aggs.append((params or {}).get('aggregation'))
            raise ConnectionError('down')

        c._get = fake_get
        st = c.fetch_device_state('01', max_age=600)
        assert all(v is None for v in st.values())
        assert aggs[0] == 'MINUTE'

    def test_without_credentials_nothing_is_fetched(self):
        c = LC.ChirpStackClient('cs', '')
        c._get = lambda *a, **k: pytest.fail('must not call')
        assert c.fetch_device_state('01')['battery_V'] is None


# ─────────────────────────────────────────────────────────────────────────────
# chirpstack_jmespath
# ─────────────────────────────────────────────────────────────────────────────
def _input(**kw):
    m = object.__new__(CJ.InputModule)       # __init__ 은 Input 행·채널 DB 를 읽는다
    m.logger = logging.getLogger('unitcov.cs')
    m.timestamp_format = '%Y-%m-%dT%H:%M:%S.%f%z'
    m.latest_datetime = None
    m.period = 60
    m.api_base_url = 'http://cs.local:8080'
    m.api_token = 'tok'
    m.application_id = ''
    m.device_euis = []
    m.page_limit = 50
    m.event_kind = 'up'
    m.fallback_raw_url_template = ''
    m._cs_api = None
    m.jmespath = jmespath
    m.unique_id = 'input-1'
    m.log_level_debug = False
    m.running = False
    for k, v in kw.items():
        setattr(m, k, v)
    return m


class TestCoerceInt:
    @pytest.mark.parametrize('value,expected', [(None, 7), (5, 5), ('50', 50), ('50.9', 50),
                                                ('', 7), ('  ', 7), ('abc', 7), ([1], 7)])
    def test_values(self, value, expected):
        assert _input()._coerce_int(value, 7) == expected


class TestParseTime:
    @pytest.mark.parametrize('raw,expected', [
        ('2026-12-20T03:04:05.123456789Z', datetime.datetime(2026, 12, 20, 3, 4, 5, 123456)),
        ('2026-12-20T12:04:05.5+09:00', datetime.datetime(2026, 12, 20, 3, 4, 5, 500000)),
        ('2026-12-19T22:04:05.000001-05:00', datetime.datetime(2026, 12, 20, 3, 4, 5, 1)),
        ('2026-12-20T03:04:05.25', datetime.datetime(2026, 12, 20, 3, 4, 5, 250000)),
    ])
    def test_rfc3339_with_fraction_to_naive_utc(self, raw, expected):
        assert _input()._parse_cs_time(raw) == expected

    @pytest.mark.parametrize('raw', [None, '', 'yesterday', '2026-13-40T00:00:00.0Z'])
    def test_unparseable_is_none(self, raw):
        assert _input()._parse_cs_time(raw) is None

    @pytest.mark.parametrize('raw', ['2026-12-20T03:04:05Z', '2026-12-20T12:04:05+09:00',
                                     '2026-12-19T22:04:05-05:00', '2026-12-20T03:04:05'])
    def test_whole_second_timestamps_are_parsed(self, raw):
        assert _input()._parse_cs_time(raw) == datetime.datetime(2026, 12, 20, 3, 4, 5)


class TestIsoAfter:
    def test_uses_latest_cursor(self):
        m = _input(latest_datetime=datetime.datetime(2026, 12, 20, 3, 4, 5))
        assert m._iso_after() == '2026-12-20T03:04:05Z'

    def test_first_run_goes_back_one_period(self, monkeypatch):
        fixed = datetime.datetime(2026, 12, 20, 3, 0, 0, tzinfo=datetime.timezone.utc)
        monkeypatch.setattr(CJ, 'utc_now', lambda: fixed)
        assert _input(period=120)._iso_after() == '2026-12-20T02:58:00Z'


class TestListDevices:
    def test_configured_euis_win(self, monkeypatch):
        monkeypatch.setattr(CJ.requests, 'get', lambda *a, **k: pytest.fail('no REST'))
        assert _input(device_euis=['a', 'b'])._list_devices() == ['a', 'b']

    def test_nothing_configured(self):
        assert _input()._list_devices() == []

    @pytest.mark.parametrize('body', [
        {'result': [{'devEui': 'a'}, {'dev_eui': 'b'}, {'name': 'x'}]},
        [{'devEui': 'a'}, {'dev_eui_hex': 'b'}],
    ])
    def test_application_listing_shapes(self, monkeypatch, body):
        monkeypatch.setattr(CJ.requests, 'get', lambda *a, **k: _Resp(200, body))
        assert _input(application_id='app')._list_devices() == ['a', 'b']

    def test_listing_error_is_empty(self, monkeypatch):
        monkeypatch.setattr(CJ.requests, 'get', lambda *a, **k: _Resp(500, {}))
        assert _input(application_id='app')._list_devices() == []


class TestFetchEvents:
    def test_falls_back_through_templates_and_to_port_8090(self, monkeypatch):
        urls = []

        def fake_get(url, headers=None, timeout=None):
            urls.append(url)
            if ':8090/api/events?' in url:
                return _Resp(200, {'events': [{'time': 't'}]})
            return _Resp(404)

        monkeypatch.setattr(CJ.requests, 'get', fake_get)
        m = _input(latest_datetime=datetime.datetime(2026, 12, 20, 3, 4, 5))
        assert m._fetch_events_requests('dev1') == [{'time': 't'}]
        assert urls[0] == ('http://cs.local:8080/api/devices/dev1/events?limit=50&kind=up'
                           '&after=2026-12-20T03:04:05Z')
        assert all(':8080' in u for u in urls[:3]) and ':8090' in urls[-1]

    def test_non_list_payload_is_empty_list(self, monkeypatch):
        monkeypatch.setattr(CJ.requests, 'get', lambda *a, **k: _Resp(200, {'result': {'x': 1}}))
        assert _input(latest_datetime=datetime.datetime(2026, 1, 1))._fetch_events_requests('d') == []

    def test_all_failing_returns_empty(self, monkeypatch):
        monkeypatch.setattr(CJ.requests, 'get', lambda *a, **k: _Resp(404))
        assert _input(latest_datetime=datetime.datetime(2026, 1, 1))._fetch_events_requests('d') == []


class TestGetNewData:
    UPLINKS = [
        {'time': '2026-12-20T03:10:00.000000000Z', 'deviceInfo': {'devEui': 'd1'},
         'object': {'temperature': 21.5, 'humidity': '64', 'status': 'ok'}},
        {'time': '2026-12-20T03:00:00.000000000Z', 'deviceInfo': {'devEui': 'd1'},
         'object': {'temperature': 20.0}},
    ]

    def _module(self, monkeypatch, events):
        written = []
        monkeypatch.setattr(CJ, 'run_input_actions', lambda uid, msg, meas, dbg: ('', meas))
        monkeypatch.setattr(CJ, 'add_measurements_influxdb',
                            lambda uid, meas, use_same_timestamp=None: written.append((uid, meas)))
        chans = {0: SimpleNamespace(measurement='temperature', unit='C', conversion_id=''),
                 1: SimpleNamespace(measurement='humidity', unit='percent', conversion_id=''),
                 2: SimpleNamespace(measurement='other', unit='none', conversion_id='')}
        m = _input(device_euis=['d1'], channels_measurement=chans,
                   channels_conversion={0: None, 1: None, 2: None},
                   options_channels={'jmespath_expression': {
                       0: 'object.temperature', 1: 'object.humidity', 2: 'object.status'}})
        m._fetch_events_requests = lambda dev: [dict(e) for e in events]
        return m, written

    def test_events_are_written_oldest_first_with_their_own_timestamps(self, monkeypatch):
        m, written = self._module(monkeypatch, self.UPLINKS)
        m.get_new_data(60)
        assert [w[1][0]['value'] for w in written] == [20.0, 21.5]
        first, second = written[0][1], written[1][1]
        assert first[0]['timestamp_utc'] == datetime.datetime(2026, 12, 20, 3, 0)
        assert set(first) == {0}                       # 습도·상태 없음 → 채널을 만들지 않는다
        assert second[1] == {'measurement': 'humidity', 'unit': 'percent',
                             'timestamp_utc': datetime.datetime(2026, 12, 20, 3, 10), 'value': 64.0}
        assert 2 not in second or 'value' not in second[2]   # 'ok' 는 숫자가 아니다
        assert m.latest_datetime == datetime.datetime(2026, 12, 20, 3, 10)

    def test_bad_expression_skips_that_channel_only(self, monkeypatch):
        m, written = self._module(monkeypatch, self.UPLINKS[:1])
        m.options_channels['jmespath_expression'][1] = 'object.[['
        m.get_new_data(60)
        assert set(k for k, v in written[0][1].items() if 'value' in v) == {0}

    def test_no_devices_writes_nothing(self, monkeypatch):
        m, written = self._module(monkeypatch, self.UPLINKS)
        m.device_euis = []
        m.get_new_data(60)
        assert written == []
