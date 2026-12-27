# coding=utf-8
"""`aot/utils/runtime.py` — 출력 작동 기록(`duration_time`)을 일지·물 수지가 쓰는 모양으로 펴기.

작동 초를 현지 날짜로 접는 규칙과 '못 읽음(None)' 과 '안 켰음([])' 의 구분이 핵심이다. 앞은 일지의 날짜를,
뒤는 물 수지가 다른 밸브의 전달량을 계산하는 전제를 지킨다. Influx 는 가짜 응답으로 대신한다.
"""
import datetime

import pytest
import pytz

from aot.utils import runtime as RT

SEOUL = pytz.timezone('Asia/Seoul')
UTC = datetime.timezone.utc


class _Row:
    def __init__(self, t, v):
        self._t = t
        self.values = {'_value': v}

    def get_time(self):
        return self._t


class _Table:
    def __init__(self, rows):
        self.records = rows


def _hour_label(local_wall):
    """현지 벽시계 시각에 시작한 한 시간 창의 오른쪽 경계(UTC) — Influx 창 라벨 규약."""
    start = SEOUL.localize(datetime.datetime.strptime(local_wall, '%Y-%m-%d %H:%M'))
    return (start + datetime.timedelta(hours=1)).astimezone(UTC)


class TestChannelIndex:
    @pytest.mark.parametrize('ch,expected', [(3, 3), ('2', 2), (0, 0)])
    def test_numeric_channels(self, ch, expected):
        assert RT._resolve_channel_index('dev', ch) == expected


class TestSecondsByDay:
    def test_hourly_sums_fold_into_local_days(self, monkeypatch):
        rows = [_Row(_hour_label('2026-12-19 23:00'), 60.0),
                _Row(_hour_label('2026-12-20 00:00'), 30.0),      # UTC 로는 19일 15시
                _Row(_hour_label('2026-12-20 08:00'), 90.0),
                _Row(_hour_label('2026-12-20 09:00'), None)]
        seen = {}

        def fake_query(unit, dev, **kw):
            seen.update(unit=unit, dev=dev, **kw)
            return [_Table(rows)]

        monkeypatch.setattr(RT, 'query_string', fake_query)
        out = RT.get_operational_seconds_by_day('dev', 's0', 'e0', channel_id='1', tz=SEOUL)
        assert out == {datetime.date(2026, 12, 19): 60.0, datetime.date(2026, 12, 20): 120.0}
        assert (seen['unit'], seen['measure'], seen['channel'], seen['group_fn'], seen['group_sec']) == \
            ('s', 'duration_time', 1, 'sum', 3600)

    def test_without_tz_folds_in_utc(self, monkeypatch):
        rows = [_Row(_hour_label('2026-12-20 00:00'), 30.0)]
        monkeypatch.setattr(RT, 'query_string', lambda *a, **k: [_Table(rows)])
        assert RT.get_operational_seconds_by_day('dev', 's', 'e') == {datetime.date(2026, 12, 19): 30.0}

    def test_query_error_is_empty(self, monkeypatch):
        def boom(*a, **k):
            raise RuntimeError('influx down')
        monkeypatch.setattr(RT, 'query_string', boom)
        assert RT.get_operational_seconds_by_day('dev', 's', 'e', tz=SEOUL) == {}


class TestIntervals:
    def test_events_become_sorted_on_off_intervals(self, monkeypatch):
        rows = [(1000.0, 60.0), (100.0, -30.0), (500.0, 0.0), (700.0, None)]
        monkeypatch.setattr(RT, 'read_influxdb_list', lambda *a, **k: rows)
        assert RT.get_operational_intervals('dev', 's', 'e') == [(100.0, 130.0), (1000.0, 1060.0)]

    def test_unreadable_is_none_not_empty(self, monkeypatch):
        monkeypatch.setattr(RT, 'read_influxdb_list', lambda *a, **k: None)
        assert RT.get_operational_intervals('dev', 's', 'e') is None

    def test_no_runs_is_empty_list(self, monkeypatch):
        monkeypatch.setattr(RT, 'read_influxdb_list', lambda *a, **k: [])
        assert RT.get_operational_intervals('dev', 's', 'e') == []
