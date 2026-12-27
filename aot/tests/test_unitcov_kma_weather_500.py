# coding=utf-8
"""`aot/inputs/kma_weather_500.py` — 기상청 지상관측(sfc_nc_var) CSV 해석과 실패 구간 재시도.

-999 결측 표식을 값으로 읽으면 기온 -999 °C 가 기록되고, 실패한 구간을 다시 묻지 않으면 그 시간의 이력이
조용히 빈다. 네트워크·Influx 쓰기는 가짜로 바꾼다.
"""
import logging
from types import SimpleNamespace

import pytest

from aot.inputs import kma_weather_500 as K


def _mod():
    m = object.__new__(K.InputModule)              # __init__ 은 Input 행·API 키를 읽는다
    m.logger = logging.getLogger('unitcov.kma500')
    m._backfill_retry_windows = []
    m.input_dev = SimpleNamespace(unique_id='kma-1', options={'stn': '108'}, timezone='Asia/Seoul')
    return m


class TestToFloat:
    @pytest.mark.parametrize('raw,expected', [
        ('12.3', 12.3), (' -4.0 ', -4.0), ('1,013.2', 1013.2), (0, 0.0),
        ('-899.9', -899.9), ('-900', None), ('-999.0', None), ('', None), ('NaN', None),
        (None, None), ('x', None)])
    def test_values_and_missing_sentinel(self, raw, expected):
        assert K._to_float_or_none(raw) == expected


CSV = """#START7777
# YYMMDDHHMI, TA, HM, WD_10M, WS_10M, PA, RN_OX, RN_15M, VS, SD_TOT
202612201000, 3.2, 55.0, 270.0, 2.1, 1021.4, 0.0, 0.0, 20000, 0.0
202612201005, -999.0, 56.0, -999, 2.4, 1021.3, 0.0, 0.0, 19000, 0.0
202612201010, 0.0, 0.0, 10.0, 1.0, 0.0, 0.0, 0.0, 100, 0.0
202612201015, -999, -999, -999, -999, -999, -999, -999, -999, -999
2026122010, 1, 2, 3, 4, 5, 6, 7, 8, 9
202612201020, 1, 2, 3
#7777END
"""


class TestParseRows:
    def test_rows_missing_values_and_bogus_lines(self):
        rows = _mod()._parse_rows(CSV)
        assert [r['pub_timestamp'] for r in rows] == ['202612201000', '202612201005']
        assert rows[0] == {'pub_timestamp': '202612201000', 'ta': 3.2, 'hm': 55.0, 'wd_10m': 270.0,
                           'ws_10m': 2.1, 'pa': 1021.4, 'rn_ox': 0.0, 'rn_15m': 0.0, 'vs': 20000.0,
                           'sd_tot': 0.0}
        assert rows[1]['ta'] is None and rows[1]['wd_10m'] is None and rows[1]['hm'] == 56.0

    def test_empty_body(self):
        assert _mod()._parse_rows('') == []
        assert _mod()._parse_rows('#only comments\n') == []


class TestBackfillRetries:
    def test_failed_window_is_queued_once(self):
        m = _mod()
        m._queue_failed_window('202612200000', '202612200100')
        m._queue_failed_window('202612200000', '202612200100')
        assert m._backfill_retry_windows == [{'tm1': '202612200000', 'tm2': '202612200100', 'rounds': 0}]

    def test_recovered_rows_are_written_and_failures_requeued_then_abandoned(self, monkeypatch):
        m = _mod()
        written = []
        outcome = {'w1': ([{'pub_timestamp': '202612200000'}], True), 'w2': ([], False)}
        m._fetch_window = lambda tm1, tm2: outcome[tm1]
        m._write_backfill_rows = lambda rows, tz: written.append(rows)
        m._queue_failed_window('w1', 'x')
        m._queue_failed_window('w2', 'x')
        m.drain_backfill_retries()
        assert written == [[{'pub_timestamp': '202612200000'}]]
        assert [w['tm1'] for w in m._backfill_retry_windows] == ['w2']
        for _ in range(K.BACKFILL_RETRY_ROUNDS * 2):
            m.drain_backfill_retries()
        assert m._backfill_retry_windows == []                       # 정해진 횟수 뒤 포기

    def test_empty_success_is_not_retried(self):
        m = _mod()
        m._fetch_window = lambda tm1, tm2: ([], True)
        m._write_backfill_rows = lambda rows, tz: pytest.fail('nothing to write')
        m._queue_failed_window('w', 'x')
        m.drain_backfill_retries()
        assert m._backfill_retry_windows == []

    def test_retries_per_cycle_are_bounded(self):
        m = _mod()
        calls = []
        m._fetch_window = lambda tm1, tm2: (calls.append(tm1), ([], False))[1]
        m._write_backfill_rows = lambda rows, tz: None
        for i in range(K.BACKFILL_RETRIES_PER_CYCLE + 3):
            m._queue_failed_window('w%d' % i, 'x')
        m.drain_backfill_retries()
        assert len(calls) == K.BACKFILL_RETRIES_PER_CYCLE


class TestGetOpt:
    def test_custom_option_then_device_options_then_default(self):
        inst = SimpleNamespace(get_custom_option=lambda k: {'a': 1}.get(k),
                               input_dev=SimpleNamespace(options={'b': 2}))
        assert K._get_opt(inst, 'a') == 1
        assert K._get_opt(inst, 'b') == 2
        assert K._get_opt(inst, 'c', 'd') == 'd'

    def test_broken_option_reader(self):
        def boom(k):
            raise KeyError(k)
        inst = SimpleNamespace(get_custom_option=boom, input_dev=SimpleNamespace(options=None))
        assert K._get_opt(inst, 'a', 5) == 5
