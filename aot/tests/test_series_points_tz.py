"""_series_points 의 다운샘플 간격은 서버 시스템 시간대와 무관해야 한다.

end_dt 는 naive UTC 다. .timestamp() 를 그대로 쓰면 KST 서버에서 9시간 과거로
읽혀 group_sec 가 음수가 되고, Influx 가 거부해 그래프가 통째로 비었다.
"""
import os
import time
from datetime import datetime, timedelta, timezone

import pytest

from aot.aot_flask import routes_general as rg


@pytest.mark.parametrize('tzname', ['Asia/Seoul', 'UTC', 'America/Los_Angeles'])
def test_group_seconds_never_negative(monkeypatch, tzname):
    old = os.environ.get('TZ')
    monkeypatch.setenv('TZ', tzname)
    time.tzset()
    try:
        now = datetime(2026, 12, 19, 8, 0, 0, tzinfo=timezone.utc)
        first = now - timedelta(hours=8)
        monkeypatch.setattr(rg, '_query_count_and_first_point',
                            lambda *a, **k: (1900, first))
        seen = {}

        def fake_query(*a, **k):
            seen.update(k)
            return [1]
        monkeypatch.setattr(rg, 'query_string', fake_query)
        monkeypatch.setattr(rg, 'influx_to_list', lambda d: [[1, 2]])
        end_dt = now.replace(tzinfo=None)  # naive UTC
        out = rg._series_points('C', 'dev', 'temperature', 0, 'influxdb',
                                None, None, '2026-12-19T08:00:00Z', end_dt)
        assert out == [[1, 2]]
        assert seen['group_sec'] == int(8 * 3600 / 700)
    finally:
        if old is None:
            monkeypatch.delenv('TZ', raising=False)
        else:
            monkeypatch.setenv('TZ', old)
        time.tzset()
